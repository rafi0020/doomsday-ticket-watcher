"""
Avengers: Doomsday ticket watcher for Star Cineplex -> Telegram.

Loads the public movie page in a headless browser every minute, looks at every
date in the page's date strip, and messages you on Telegram the moment booking
opens and whenever a show on ANY date becomes bookable (new shows, or shows
that sold out and came back), with direct seat-selection links.

Anyone who opens the bot and presses Start (or sends /start) is subscribed and
gets the same alerts. /stop unsubscribes.

Built to run on GitHub Actions (see .github/workflows/watch.yml), but works
anywhere with Python.

Environment variables:
  TELEGRAM_BOT_TOKEN   from @BotFather
  TELEGRAM_CHAT_ID     your chat id (several allowed, comma-separated; always notified)
  SUBSCRIBERS_FILE     where subscribers are remembered (default: subscribers.json next to this script)
  RUN_MINUTES          stop after this many minutes (0 = run forever)
  WATCH_UNTIL          last day to watch, YYYY-MM-DD (default 2027-01-31)
  WATCH_DATES          only these date buttons, comma-separated, e.g. "20 Dec,21 Dec" (default: all)
  WATCH_BRANCHES       only cinemas whose name contains one of these, e.g. "SKS Tower,Sony Square"
  STATUS_EVERY_MINUTES send a status message with the current availability this often (0 = off)
  STATUS_TO_ALL        1 = status goes to every subscriber, default = only TELEGRAM_CHAT_ID
  WATCH_AFTER          only shows starting at or after this time, 24h, e.g. "19:00"

Usage:
  python doomsday_watch.py            # watch
  python doomsday_watch.py --once     # one check, print what it sees
  python doomsday_watch.py --test     # send a test Telegram message
"""

import argparse
import html
import json
import os
import random
import re
import sys
import time
from datetime import date, datetime

import requests
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------- settings
MOVIE_URL = "https://starcineplex.com/movies/avengers-doomsday"
MOVIE_NAME = "Avengers: Doomsday"
DATE_RE = re.compile(r"(?<!\d)(\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec))\b")
ONLY_DATE = None                   # None = watch every date; "20 Dec" = just that one (drill)
STOP_AFTER = date.fromisoformat(os.getenv("WATCH_UNTIL") or "2027-01-31")

def _csv(name):
    return [x.strip() for x in (os.getenv(name) or "").split(",") if x.strip()]


WATCH_DATES = _csv("WATCH_DATES")
WATCH_BRANCHES = [b.lower() for b in _csv("WATCH_BRANCHES")]
WATCH_AFTER = (os.getenv("WATCH_AFTER") or "").strip()   # "HH:MM", empty = any time

STATUS_EVERY_MINUTES = float(os.getenv("STATUS_EVERY_MINUTES") or 0)
STATUS_TO_ALL = (os.getenv("STATUS_TO_ALL") or "").strip() in ("1", "true", "yes")

CHECK_EVERY_SECONDS = (50, 70)     # random wait between checks
MAX_SEAT_LINKS = 40                # direct seat links to collect per alert
LINK_BUDGET_SECONDS = 80           # stop collecting links after this long so alerts stay fast
TELEGRAM_CHUNK = 3500              # Telegram caps messages at 4096 characters

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
SUBSCRIBERS_FILE = os.getenv("SUBSCRIBERS_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "subscribers.json")
RUN_MINUTES = float(os.getenv("RUN_MINUTES", "0") or 0)

# ---------------------------------------------------------------- states
CLOSED = "closed"   # "Bookings open closer to release"
OPEN = "open"       # booking open, but no bookable show on any date
DAY1 = "onsale"     # at least one show bookable (name kept from the first-day version)
WAITING = "waiting" # booking open, but nothing matches the WATCH_* filters yet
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


def date_buttons(page):
    """Locator for the quick date strip buttons (text runs together: "Sat19 Dec")."""
    return page.locator("button", has_text=DATE_RE)


def date_label(btn):
    m = DATE_RE.search(btn.inner_text())
    return m.group(1) if m else None


def date_button(page, label):
    return page.locator("button", has_text=re.compile(rf"(?<!\d){re.escape(label)}\b")).first


def minutes_of_day(t):
    """'7:45 PM' -> 1185. Shows after midnight (12:30 AM) count as the end of the day."""
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*([AP])M", t, re.I)
    if not m:
        return None
    h, mi, ap = int(m.group(1)) % 12, int(m.group(2)), m.group(3).upper()
    h += 12 if ap == "P" else 0
    if h < 6:
        h += 24
    return h * 60 + mi


def wanted(s):
    """Apply the WATCH_BRANCHES / WATCH_AFTER filters (dates are filtered while scanning)."""
    if WATCH_BRANCHES and not any(b in s["branch"].lower() for b in WATCH_BRANCHES):
        return False
    if WATCH_AFTER:
        hh, mm = WATCH_AFTER.split(":")
        t = minutes_of_day(s["time"])
        if t is None or t < int(hh) * 60 + int(mm):
            return False
    return True


def filter_text():
    parts = []
    if WATCH_DATES:
        parts.append("on " + ", ".join(WATCH_DATES))
    if WATCH_BRANCHES:
        parts.append("at " + ", ".join(_csv("WATCH_BRANCHES")))
    if WATCH_AFTER:
        parts.append(f"from {WATCH_AFTER}")
    return " ".join(parts)


SNAPSHOT = []   # every show matching the filters on the last check, bookable or not


def check(page):
    """Return (state, details, shows); every show dict carries its date label."""
    try:
        load_movie_page(page)
    except Exception as e:
        dump_debug(page)
        return UNKNOWN, f"page didn't load properly: {str(e).splitlines()[0]}", []

    text = page.inner_text("body")
    if "bookings open closer to release" in text.lower():
        return CLOSED, "Bookings open closer to release", []

    n = date_buttons(page).count()
    if n == 0:
        shows = showtimes(page)
        if not shows and "pick a showtime" not in text.lower():
            return UNKNOWN, "no 'bookings closed' message and no showtimes found", []
        for s in shows:
            s["date"] = "this page"
        bookable = [s for s in shows if s["bookable"]]
        if bookable:
            return DAY1, f"{len(bookable)} bookable show(s)", bookable
        return OPEN, "Booking is open, but no date buttons or bookable shows found.", []

    labels = [date_label(date_buttons(page).nth(i)) for i in range(n)]
    found = []
    snap = []
    for label in labels:
        if not label or (ONLY_DATE and label != ONLY_DATE):
            continue
        if WATCH_DATES and label not in WATCH_DATES:
            continue
        date_button(page, label).click()
        page.wait_for_timeout(2_000)
        for s in showtimes(page):
            if not wanted(s):
                continue
            s["date"] = label
            snap.append(s)
            if s["bookable"]:
                found.append(s)
    SNAPSHOT[:] = snap
    if not found and (WATCH_DATES or WATCH_BRANCHES or WATCH_AFTER):
        return WAITING, f"No bookable shows yet {filter_text()}.", []
    if found:
        days = sorted({s["date"] for s in found}, key=labels.index)
        return DAY1, f"{len(found)} bookable show(s) on {', '.join(days)}", found
    return OPEN, f"Booking is open, but no bookable shows on {', '.join(l for l in labels if l)}.", []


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


def link_order(shows):
    """Round-robin across dates so every date gets links, not just the earliest."""
    by_date = {}
    for s in shows:
        by_date.setdefault(s["date"], []).append(s)
    out, queues = [], list(by_date.values())
    while queues:
        for q in queues:
            out.append(q.pop(0))
        queues = [q for q in queues if q]
    return out


URL_CACHE = {}   # show_key -> seat URL; a show's URL doesn't change, so look it up once


def seat_links(page, shows):
    """Click bookable shows to get direct seat-selection URLs (fills s['url'] in place)."""
    started = time.time()
    for s in shows:
        if show_key(s) in URL_CACHE:
            s["url"] = URL_CACHE[show_key(s)]
    shows_todo = [s for s in shows if not s.get("url")]
    for n, s in enumerate(link_order(shows_todo)):
        if n >= MAX_SEAT_LINKS or time.time() - started > LINK_BUDGET_SECONDS:
            log(f"seat links: stopped after {n} of {len(shows_todo)} shows (the rest are listed without a link)")
            break
        try:
            load_movie_page(page)
            date_button(page, s["date"]).click()
            page.wait_for_timeout(2_000)
            btn = page.locator("button", has_text=re.compile(r"^\s*" + TIME_RE.pattern, re.I)).nth(s["index"])
            btn.click(timeout=4_000)  # sold out in the meantime -> disabled -> skip fast
            page.wait_for_url(re.compile(r"/shows/.+/seats"), timeout=10_000)
            s["url"] = page.url
            URL_CACHE[show_key(s)] = s["url"]
        except Exception as e:
            log(f"no seat link for {s['date']} {s['branch']} {s['time']} (probably just sold out): {str(e).splitlines()[0]}")
    return shows


ANNOUNCED_FILE = os.getenv("ANNOUNCED_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "announced.json")


def load_announced():
    """Shows already alerted, so a restart doesn't re-send everything."""
    try:
        with open(ANNOUNCED_FILE) as f:
            return {tuple(k) for k in json.load(f)}
    except Exception:
        return set()


def save_announced(keys):
    try:
        tmp = ANNOUNCED_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(sorted(keys), f)
        os.replace(tmp, ANNOUNCED_FILE)
    except Exception as e:
        log(f"could not save {ANNOUNCED_FILE}: {e}")


def show_key(s):
    return (s["date"], s["branch"], s["hall"], s["time"])


def show_lines(shows):
    """HTML lines grouped by date, as a list of ready-to-send chunks."""
    lines, last_date = [], None
    for s in shows:
        if s["date"] != last_date:
            lines.append(f"\n<b>{html.escape(s['date'])}</b>")
            last_date = s["date"]
        label = html.escape(f"{s['branch']} ({s['hall']}) {s['time']} {s['extra']}".strip())
        lines.append(f'• <a href="{s["url"]}">{label}</a>' if s.get("url") else f"• {label}")
    chunks, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > TELEGRAM_CHUNK:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur:
        chunks.append(cur)
    return chunks


# ---------------------------------------------------------------- telegram
def _api(method, **data):
    return requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
                         data=data, timeout=15)


def owner_ids():
    """Chat ids from TELEGRAM_CHAT_ID (comma-separated). Always notified."""
    return [c.strip() for c in TELEGRAM_CHAT_ID.replace(";", ",").split(",") if c.strip()]


def load_subs():
    try:
        with open(SUBSCRIBERS_FILE) as f:
            d = json.load(f)
        return {"offset": int(d.get("offset", 0)), "chats": [str(c) for c in d.get("chats", [])]}
    except FileNotFoundError:
        return {"offset": 0, "chats": []}
    except Exception as e:
        log(f"could not read {SUBSCRIBERS_FILE}: {e}")
        return {"offset": 0, "chats": []}


def save_subs(d):
    tmp = SUBSCRIBERS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, SUBSCRIBERS_FILE)


def recipients():
    return list(dict.fromkeys(owner_ids() + load_subs()["chats"]))


def _tail(chat_id):
    return "..." + str(chat_id)[-3:]


def send_to(chat_id, text):
    """One chat. Returns True on success. A chat that blocked the bot is dropped."""
    for attempt in range(3):
        try:
            r = _api("sendMessage", chat_id=chat_id, text=text,
                     parse_mode="HTML", disable_web_page_preview="true")
            if r.ok:
                return True
            if r.status_code in (400, 403) and ("blocked" in r.text or "chat not found" in r.text
                                                or "deactivated" in r.text):
                log(f"chat {_tail(chat_id)} can't be reached ({r.status_code}); unsubscribing it")
                forget_chat(chat_id)
                return False
            log(f"telegram error {r.status_code} for chat {_tail(chat_id)}: {r.text[:200]}")
            if r.status_code == 429:
                try:
                    time.sleep(min(10, r.json().get("parameters", {}).get("retry_after", 3)))
                    continue
                except Exception:
                    pass
        except Exception as e:
            log(f"telegram failed for chat {_tail(chat_id)}: {e}")
        time.sleep(3)
    return False


def forget_chat(chat_id):
    d = load_subs()
    if str(chat_id) in d["chats"]:
        d["chats"].remove(str(chat_id))
        save_subs(d)


def refresh_subscribers():
    """Pick up people who pressed Start (or sent /stop) since the last check."""
    if not TELEGRAM_BOT_TOKEN:
        return
    d = load_subs()
    try:
        r = _api("getUpdates", offset=d["offset"], timeout=0, allowed_updates='["message"]')
        if not r.ok:
            log(f"getUpdates error {r.status_code}: {r.text[:200]}")
            return
        updates = r.json().get("result", [])
    except Exception as e:
        log(f"getUpdates failed: {e}")
        return
    if not updates:
        return
    welcome, goodbye = [], []
    for u in updates:
        d["offset"] = max(d["offset"], u["update_id"] + 1)
        m = u.get("message") or {}
        chat = m.get("chat") or {}
        if chat.get("type") != "private":
            continue
        cid = str(chat["id"])
        cmd = (m.get("text") or "").strip().split()[:1]
        cmd = cmd[0].split("@")[0].lower() if cmd else ""
        if cmd == "/start" and cid not in d["chats"]:
            d["chats"].append(cid)
            welcome.append(cid)
        elif cmd == "/stop" and cid in d["chats"]:
            d["chats"].remove(cid)
            goodbye.append(cid)
    save_subs(d)   # confirm the updates first so a crash can't replay them
    for cid in welcome:
        log(f"new subscriber {_tail(cid)} ({len(d['chats'])} total)")
        send_to(cid, f"✅ You're subscribed to <b>{MOVIE_NAME}</b> ticket alerts. "
                     f"I'll message you when shows become bookable.\nSend /stop to unsubscribe.")
    for cid in goodbye:
        log(f"unsubscribed {_tail(cid)} ({len(d['chats'])} total)")
        send_to(cid, "You're unsubscribed. Send /start to subscribe again.")


def telegram(text, owner_only=False, quiet=False):
    """Send to the owner chat(s) and every subscriber. True if at least one got it."""
    log(("TELEGRAM (status)" if quiet else "TELEGRAM:\n" + re.sub(r"<[^>]+>", "", text)))
    if not (TELEGRAM_BOT_TOKEN and (TELEGRAM_CHAT_ID or load_subs()["chats"])):
        log("Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)")
        return False
    targets = owner_ids() if owner_only else recipients()
    sent = 0
    for cid in targets:
        sent += bool(send_to(cid, text))
    log(f"sent to {sent}/{len(targets)} chat(s)")
    return sent > 0


def _short(branch):
    return branch.split(",")[0].strip()


def status_message(prev):
    """Current availability of every show matching the filters, plus what changed.
    Returns a list of Telegram-sized messages (the first one carries the summary)."""
    now = {show_key(s): s for s in SNAPSHOT}
    avail = sum(1 for s in SNAPSHOT if s["bookable"])
    head = [f"📊 <b>{MOVIE_NAME}: {avail} of {len(SNAPSHOT)} shows available</b> · {datetime.now():%H:%M}"]
    if prev is not None:
        new = [k for k, s in now.items() if s["bookable"] and not prev.get(k)]
        gone = [k for k, ok in prev.items() if ok and not (k in now and now[k]["bookable"])]
        fmt = lambda k: html.escape(f"{k[0]} {_short(k[1])} {k[3]}")
        ch = [f"🆕 now available: {', '.join(fmt(k) for k in new)}"] if new else []
        ch += [f"⛔ no longer available: {', '.join(fmt(k) for k in gone)}"] if gone else []
        head.append("\n".join(ch) if ch else "No change since the last update.")
    if filter_text():
        head.append(f"<i>{html.escape(filter_text())}</i>")
    if not SNAPSHOT:
        head.append("No matching shows are listed yet.")

    blocks, dates = [], list(dict.fromkeys(s["date"] for s in SNAPSHOT))
    for d in dates:
        lines = [f"\n<b>{html.escape(d)}</b>"]
        branches = list(dict.fromkeys(s["branch"] for s in SNAPSHOT if s["date"] == d))
        for br in branches:
            ss = [s for s in SNAPSHOT if s["date"] == d and s["branch"] == br]
            up = []
            for s in ss:
                if s["bookable"]:
                    label = html.escape(f"{s['time']} {s['extra']}".replace(" from ", " "))
                    up.append(f'✅ <a href="{s["url"]}">{label}</a>' if s.get("url") else f"✅ {label}")
            down = [s["time"] for s in ss if not s["bookable"]]
            if down:
                up.append("❌ " + html.escape(", ".join(down)))
            lines.append(f"<b>{html.escape(_short(br))}</b>: " + " · ".join(up))
        blocks.append("\n".join(lines))

    chunks, cur = [], "\n".join(head)
    for blk in blocks:
        if len(cur) + len(blk) + 1 > TELEGRAM_CHUNK:
            chunks.append(cur)
            cur = blk.lstrip("\n")
        else:
            cur += "\n" + blk
    chunks.append(cur)
    return chunks


def alert(page, state, details, shows):
    if state == DAY1:
        # Send the headline instantly, then follow up with direct seat links.
        per_date = {}
        for sh in shows:
            per_date[sh["date"]] = per_date.get(sh["date"], 0) + 1
        counts = "\n".join(f"• {html.escape(d)}: {n} show(s)" for d, n in per_date.items())
        telegram(f"🚨🎟 <b>{MOVIE_NAME}: TICKETS ON SALE!</b>\n\n"
                 f"{html.escape(details)}\n{counts}\n\nBuy now: {MOVIE_URL}")
        shows = seat_links(page, shows)
        for i, chunk in enumerate(show_lines(shows)):
            head = "🎟 <b>Bookable shows, tap to pick seats:</b>\n" if i == 0 else ""
            telegram(head + chunk)
    elif state == OPEN:
        telegram(f"🚨 <b>{MOVIE_NAME}: BOOKING IS OPEN!</b>\n\n"
                 f"{html.escape(details)}\n\nBuy now: {MOVIE_URL}")
    else:
        telegram(f"⚠️ <b>{MOVIE_NAME} watcher</b>: the page looks different and "
                 f"the bot can't read it. Check manually: {MOVIE_URL}\n\n{html.escape(details)}")


# ---------------------------------------------------------------- drill
def drill(slug, day):
    """Run the real check + alert flow once against a movie that's on sale now."""
    global MOVIE_URL, MOVIE_NAME, ONLY_DATE
    MOVIE_URL = f"https://starcineplex.com/movies/{slug}"
    MOVIE_NAME = "🧪 DRILL " + slug.replace("-", " ").title()
    ONLY_DATE = day  # None = every date on the page
    log(f"Drill: {MOVIE_URL} on {day or 'every date'}")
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
    ap.add_argument("--day", help="limit --drill to one date button, e.g. '3 Dec' (default: every date)")
    args = ap.parse_args()

    if args.drill:
        drill(args.drill, args.day)
        return

    if args.test:
        refresh_subscribers()
        ok = telegram(f"✅ Test from your {MOVIE_NAME} ticket watcher. Alerts will arrive here.")
        sys.exit(0 if ok else 1)

    if date.today() > STOP_AFTER:
        log(f"Past WATCH_UNTIL ({STOP_AFTER}); nothing to watch.")
        return

    deadline = time.time() + RUN_MINUTES * 60 if RUN_MINUTES else None
    announced = load_announced()   # bookable shows already alerted; a show that sells out and returns alerts again
    opened = False
    said_watching = False
    unknown_streak = 0
    last_status, prev_status = 0.0, None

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
            pass_started = time.time()
            refresh_subscribers()
            try:
                state, details, shows = check(page)
            except Exception as e:
                state, details, shows = UNKNOWN, f"error: {e}", []
            log(f"{state}: {details}")

            if args.once:
                if os.getenv("DEBUG") and state != UNKNOWN:
                    dump_debug(page)
                for s in shows:
                    log(f"  {s['date']}: {s['branch']} ({s['hall']}) {s['time']} {s['extra']}")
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
                if state == DAY1:
                    new = [s for s in shows if show_key(s) not in announced]
                    if new:
                        days = list(dict.fromkeys(s["date"] for s in new))
                        alert(page, state, f"{len(new)} new bookable show(s) on {', '.join(days)}", new)
                    announced = {show_key(s) for s in shows}
                    save_announced(announced)
                    opened = True
                else:
                    if announced:
                        announced = set()
                        save_announced(announced)
                    if state == OPEN and not opened:
                        alert(page, state, details, shows)
                        opened = True
                    elif state == CLOSED and not said_watching:
                        log("Watching. You'll get a Telegram message when booking opens.")
                        said_watching = True

            if STATUS_EVERY_MINUTES and state != UNKNOWN \
                    and time.time() - last_status >= STATUS_EVERY_MINUTES * 60 - 30:
                todo = [x for x in SNAPSHOT if x["bookable"]]
                if todo:
                    seat_links(page, todo)   # only looks up shows without a cached link
                for chunk in status_message(prev_status):
                    telegram(chunk, owner_only=not STATUS_TO_ALL, quiet=True)
                prev_status = {show_key(x): x["bookable"] for x in SNAPSHOT}
                last_status = pass_started
            elif state != UNKNOWN:
                prev_status = {show_key(x): x["bookable"] for x in SNAPSHOT}

            if deadline and time.time() > deadline:
                log("Run time limit reached; the next scheduled run takes over.")
                break
            if STATUS_EVERY_MINUTES:   # keep the whole cycle close to the status interval
                wait = max(5, STATUS_EVERY_MINUTES * 60 - (time.time() - pass_started))
                time.sleep(wait + random.uniform(0, 4))
            else:
                time.sleep(random.uniform(*CHECK_EVERY_SECONDS))
        browser.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
