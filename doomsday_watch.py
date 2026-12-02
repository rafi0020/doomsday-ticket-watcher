"""
Avengers: Doomsday ticket watcher for Star Cineplex -> Telegram.

Loads the public movie page in a headless browser every minute and messages
you on Telegram the moment booking opens, and again when first-day (Dec 18)
shows are bookable, with direct seat-selection links.

Built to run on GitHub Actions (see .github/workflows/watch.yml), but works
anywhere with Python.

Environment variables:
  TELEGRAM_BOT_TOKEN   from @BotFather
  TELEGRAM_CHAT_ID     your chat id
  RUN_MINUTES          stop after this many minutes (0 = run forever)

Usage:
  python doomsday_watch.py            # watch
  python doomsday_watch.py --once     # one check, print what it sees
  python doomsday_watch.py --test     # send a test Telegram message
"""

import argparse
import html
import os
import random
import re
import sys
import time
from datetime import date, datetime, timedelta

import requests
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------- settings
MOVIE_URL = "https://starcineplex.com/movies/avengers-doomsday"
MOVIE_NAME = "Avengers: Doomsday"
FIRST_DAY = "18 Dec"               # matches the date button text on the movie page
STOP_AFTER = date(2026, 12, 19)    # nothing left to watch after this

CHECK_EVERY_SECONDS = (50, 70)     # random wait between checks
REMIND_EVERY_MINUTES = 10          # repeat the alert while shows are on sale...
MAX_REMINDERS = 3                  # ...this many times, in case you missed it
MAX_SEAT_LINKS = 10                # direct seat links to collect per alert

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
RUN_MINUTES = float(os.getenv("RUN_MINUTES", "0") or 0)

# ---------------------------------------------------------------- states
CLOSED = "closed"   # "Bookings open closer to release"
OPEN = "open"       # booking open, but no bookable first-day show seen
DAY1 = "day1"       # first-day show(s) bookable
UNKNOWN = "unknown" # page looked unfamiliar

TIME_RE = re.compile(r"\d{1,2}:\d{2}\s*[AP]M", re.I)
NOT_BOOKABLE = ("started", "booking closed", "sold out", "housefull", "house full")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- checking
def load_movie_page(page):
    page.goto(MOVIE_URL, wait_until="domcontentloaded", timeout=60_000)
    # The page renders client-side; wait for the showtimes section.
    page.get_by_text("Showtimes by branch").wait_for(timeout=30_000)
    page.wait_for_timeout(2_500)


FAILED_REQUESTS = []  # filled by listeners in main(); shown in debug output


def dump_debug(page):
    """Log what the page actually shows; with DEBUG=1 also save a screenshot + HTML."""
    try:
        body = page.inner_text("body")[:800].replace("\n", " | ")
        log(f"  debug: url={page.url} title={page.title()!r}")
        log(f"  debug: text={body!r}")
        for r in FAILED_REQUESTS[-10:]:
            log(f"  debug: request problem: {r}")
        if os.getenv("DEBUG"):
            os.makedirs("debug", exist_ok=True)
            page.screenshot(path="debug/page.png", full_page=True)
            with open("debug/page.html", "w", encoding="utf-8") as f:
                f.write(page.content())
    except Exception as e:
        log(f"  debug failed: {e}")


def first_day_button(page):
    # Button text runs together ("Tomorrow3 Dec", "Fri18 Dec"), so a leading \b
    # never matches; just make sure "3 Dec" isn't the tail of "13 Dec".
    return page.locator("button", has_text=re.compile(rf"(?<!\d){re.escape(FIRST_DAY)}\b"))


def check(page):
    """Return (state, details, shows) for the movie page."""
    try:
        load_movie_page(page)
    except Exception as e:
        dump_debug(page)
        return UNKNOWN, f"page didn't load properly: {str(e).splitlines()[0]}", []

    text = page.inner_text("body")
    if "bookings open closer to release" in text.lower():
        return CLOSED, "Bookings open closer to release", []

    day_btn = first_day_button(page)
    if day_btn.count() == 0:
        shows = showtimes(page)
        if not shows and "pick a showtime" not in text.lower():
            return UNKNOWN, "no 'bookings closed' message and no showtimes found", []
        return OPEN, (f"Booking is open, but {FIRST_DAY} isn't in the quick date list yet. "
                      f"Open the page and use 'Pick date'."), []

    day_btn.first.click()
    page.wait_for_timeout(2_500)
    shows = [s for s in showtimes(page) if s["bookable"]]
    if shows:
        return DAY1, f"{len(shows)} bookable show(s) on {FIRST_DAY}", shows
    return OPEN, f"Booking is open, but no bookable shows on {FIRST_DAY} yet.", []


def showtimes(page):
    """One dict per showtime button: branch, hall, time, extra, bookable."""
    rows = page.evaluate(
        """() => {
            const out = [];
            for (const b of document.querySelectorAll('button')) {
                const t = b.innerText.trim();
                if (!/^\\d{1,2}:\\d{2}\\s*[AP]M/i.test(t)) continue;
                // walk up to the branch card: its first line is the branch name
                let el = b.parentElement, branch = '', hall = '';
                for (let i = 0; i < 12 && el; i++, el = el.parentElement) {
                    const ls = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                    if (!hall && /^hall/i.test(ls[0] || '')) hall = ls[0];
                    if (ls.length && !/^(hall|\\d+ seats|\\d{1,2}:\\d{2}|format)/i.test(ls[0])) { branch = ls[0]; break; }
                }
                const lines = t.split('\\n').map(s => s.trim()).filter(Boolean);
                const extra = lines.filter(l => !/^FORMAT:|PROJECTION|GLASSES/i.test(l)).slice(1).join(' ');
                out.push({branch, hall, time: lines[0], extra});
            }
            return out;
        }"""
    )
    for i, r in enumerate(rows):
        r["index"] = i  # position among showtime buttons, used to open seat links
        r["bookable"] = not any(w in r["extra"].lower() for w in NOT_BOOKABLE)
    return rows


def seat_links(page, shows):
    """Click each bookable show to get its direct seat-selection URL."""
    for s in shows[:MAX_SEAT_LINKS]:
        try:
            load_movie_page(page)
            first_day_button(page).first.click()
            page.wait_for_timeout(2_000)
            btn = page.locator("button", has_text=re.compile(r"^\s*" + TIME_RE.pattern, re.I)).nth(s["index"])
            btn.click()
            page.wait_for_url(re.compile(r"/shows/.+/seats"), timeout=15_000)
            s["url"] = page.url
        except Exception as e:
            log(f"couldn't get seat link for {s['branch']} {s['time']}: {e}")
    return shows


def show_lines(shows):
    out = []
    for s in shows:
        label = html.escape(f"{s['branch']} ({s['hall']}) {s['time']} {s['extra']}".strip())
        out.append(f'• <a href="{s["url"]}">{label}</a>' if s.get("url") else f"• {label}")
    return "\n".join(out)


# ---------------------------------------------------------------- telegram
def telegram(text):
    log("TELEGRAM:\n" + re.sub(r"<[^>]+>", "", text))
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        log("Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)")
        return False
    for attempt in range(3):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                data={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                      "parse_mode": "HTML", "disable_web_page_preview": "true"},
                timeout=15,
            )
            if r.ok:
                return True
            log(f"telegram error {r.status_code}: {r.text}")
        except Exception as e:
            log(f"telegram failed: {e}")
        time.sleep(3)
    return False


def alert(page, state, details, shows):
    if state == DAY1:
        # Send the headline instantly, then follow up with direct seat links.
        telegram(f"🚨🎟 <b>{MOVIE_NAME}: {FIRST_DAY} TICKETS ON SALE!</b>\n\n"
                 f"{html.escape(details)}\n\nBuy now: {MOVIE_URL}")
        shows = seat_links(page, shows)
        telegram(f"🎟 <b>{FIRST_DAY} shows, tap to pick seats:</b>\n\n{show_lines(shows)}")
    elif state == OPEN:
        telegram(f"🚨 <b>{MOVIE_NAME}: BOOKING IS OPEN!</b>\n\n"
                 f"{html.escape(details)}\n\nBuy now: {MOVIE_URL}")
    else:
        telegram(f"⚠️ <b>{MOVIE_NAME} watcher</b>: the page looks different and "
                 f"the bot can't read it. Check manually: {MOVIE_URL}\n\n{html.escape(details)}")


# ---------------------------------------------------------------- drill
def drill(slug, day):
    """Run the real check + alert flow once against a movie that's on sale now."""
    global MOVIE_URL, MOVIE_NAME, FIRST_DAY
    MOVIE_URL = f"https://starcineplex.com/movies/{slug}"
    MOVIE_NAME = "🧪 DRILL " + slug.replace("-", " ").title()
    tomorrow = date.today() + timedelta(days=1)
    FIRST_DAY = day or f"{tomorrow.day} {tomorrow:%b}"
    log(f"Drill: {MOVIE_URL} on {FIRST_DAY}")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        state, details, shows = check(page)
        log(f"{state}: {details}")
        if state in (OPEN, DAY1):
            alert(page, state, details, shows)
            log("Drill done: check Telegram.")
        else:
            log("Drill found nothing bookable; try another movie or --day.")
        browser.close()


# ---------------------------------------------------------------- main loop
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run a single check and exit")
    ap.add_argument("--test", action="store_true", help="send a test Telegram message and exit")
    ap.add_argument("--drill", metavar="MOVIE_SLUG",
                    help="full alert rehearsal on a movie that's on sale now, e.g. spider-man-brand-new-day")
    ap.add_argument("--day", help="date button text for --drill, e.g. '3 Dec'")
    args = ap.parse_args()

    if args.drill:
        drill(args.drill, args.day)
        return

    if args.test:
        ok = telegram(f"✅ Test from your {MOVIE_NAME} ticket watcher. Alerts will arrive here.")
        sys.exit(0 if ok else 1)

    if date.today() > STOP_AFTER:
        log("Past the first-day date; nothing to watch.")
        return

    deadline = time.time() + RUN_MINUTES * 60 if RUN_MINUTES else None
    last = None
    last_alert_at = 0.0
    reminders = 0
    unknown_streak = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"))
        page.on("requestfailed", lambda r: FAILED_REQUESTS.append(
            f"FAILED {r.url[:120]} ({r.failure})"))
        page.on("response", lambda r: r.status >= 400 and FAILED_REQUESTS.append(
            f"HTTP {r.status} {r.url[:120]}"))
        while True:
            try:
                state, details, shows = check(page)
            except Exception as e:
                state, details, shows = UNKNOWN, f"error: {e}", []
            log(f"{state}: {details}")

            if args.once:
                if os.getenv("DEBUG") and state != UNKNOWN:
                    dump_debug(page)
                for s in shows:
                    log(f"  {s['branch']} ({s['hall']}) {s['time']} {s['extra']}")
                break

            if state == UNKNOWN:
                unknown_streak += 1
                if unknown_streak == 15:  # ~15 min of weirdness: worth a look
                    alert(page, state, details, shows)
                if unknown_streak >= 30:  # start fresh (the service restarts us)
                    log("Still can't read the page; exiting so the browser restarts.")
                    sys.exit(1)
            else:
                unknown_streak = 0
                now = time.time()
                if state != last:
                    if state in (OPEN, DAY1):
                        alert(page, state, details, shows)
                        last_alert_at, reminders = now, 0
                    elif last is None:
                        log("Watching. You'll get a Telegram message when booking opens.")
                    last = state
                elif (state == DAY1 and reminders < MAX_REMINDERS
                      and now - last_alert_at >= REMIND_EVERY_MINUTES * 60):
                    reminders += 1
                    telegram(f"⏰ Reminder {reminders}/{MAX_REMINDERS}: {MOVIE_NAME} "
                             f"{FIRST_DAY} tickets are on sale. {MOVIE_URL}")
                    last_alert_at = now

            if deadline and time.time() > deadline:
                log("Run time limit reached; the next scheduled run takes over.")
                break
            time.sleep(random.uniform(*CHECK_EVERY_SECONDS))
        browser.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
