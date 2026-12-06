#!/usr/bin/env python3
"""Personal placements bot: watches the IITB placement blog and tells you, for
YOUR roll number / name, whether you are on each shortlist (inline tables or
linked PDF/xlsx files), and puts tests/interviews/deadlines on Google Calendar.

  python placement_watcher.py                 one pass (systemd timer / cron)
  python placement_watcher.py --daemon        loop every 60s
  python placement_watcher.py --replay F.html dry-run on a saved blog page:
                                              prints messages, sends nothing,
                                              writes nothing to calendar/state
"""

import fcntl
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import config

config.check_env() if not {"--replay", "--whoami"} & set(sys.argv) else None

import requests  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

import calendar_sync  # noqa: E402
import events as ev_mod  # noqa: E402
import matcher  # noqa: E402
import shortlist  # noqa: E402
from common import atomic_write_bytes, load_session, login, save_session, send_telegram  # noqa: E402
import common  # noqa: E402
import watcher as v2_watcher  # noqa: E402  (fetch_posts, post_id, post_age)

common.SESSION_FILE = config.STATE_DIR / "session.pkl"  # never share cookies with the internship bot

STALE_POST_CUTOFF = timedelta(hours=48)
LOGIN_COOLDOWN = timedelta(minutes=15)
MAX_DOC_ATTEMPTS = 4
SEEN_FILE = config.STATE_DIR / "seen.json"
STATE_FILE = config.STATE_DIR / "state.json"      # my_companies, doc attempts, last login
LOCK_FILE = config.STATE_DIR / "placements.lock"

LIST_TITLE_RE = re.compile(r"shortlist|waitlist|selected|final list|result", re.I)
EVENT_TITLE_RE = re.compile(r"test|assessment|interview|deadline|case study|talk|ppt|presentation|oa\b", re.I)


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


SUBS_FILE = config.STATE_DIR / "subscribers.json"   # chat_id -> {first_name, username}: anyone who sent /start
OFFSET_FILE = config.STATE_DIR / "tg_offset.json"


def poll_subscribers() -> None:
    """/start subscribes a chat to Parv's alerts, /stop unsubscribes. Called once per cycle."""
    off = load_json(OFFSET_FILE, 0)
    try:
        r = requests.get(f"https://api.telegram.org/bot{config.env('TELEGRAM_BOT_TOKEN')}/getUpdates",
                         params={"offset": off, "timeout": 0}, timeout=20)
        updates = r.json().get("result", [])
    except (requests.RequestException, ValueError) as exc:
        print(f"getUpdates failed: {exc}")
        return
    subs = load_json(SUBS_FILE, {})
    for u in updates:
        off = u["update_id"] + 1
        m = u.get("message") or {}
        cid, text = str(m.get("chat", {}).get("id", "")), (m.get("text") or "").strip()
        if text.startswith("/start") and cid:
            new = cid not in subs
            subs[cid] = {"first_name": m["chat"].get("first_name", ""), "username": m["chat"].get("username", "")}
            if new:
                send_telegram("✅ Subscribed to Parv Jain's placement alerts (shortlists, tests, interviews). Send /stop to leave.", chat_id=cid)
        elif text.startswith("/stop") and subs.pop(cid, None) is not None:
            send_telegram("🛑 Unsubscribed. Send /start to rejoin.", chat_id=cid)
    save_json(SUBS_FILE, subs)
    save_json(OFFSET_FILE, off)


def broadcast(text: str) -> bool:
    """Send to the main chat, TELEGRAM_EXTRA_CHAT_IDS and every /start subscriber. Success is the
    main chat's result (it decides whether a post is retried); the rest are best-effort."""
    ok, _ = send_telegram(text)
    subs = load_json(SUBS_FILE, {})
    extras = [c.strip() for c in config.env("TELEGRAM_EXTRA_CHAT_IDS").split(",") if c.strip()]
    for cid in dict.fromkeys(extras + list(subs)):
        extra_ok, dead = send_telegram(text, chat_id=cid)
        if dead and cid in subs:
            del subs[cid]
            save_json(SUBS_FILE, subs)  # blocked the bot / deleted chat: stop trying
        elif not extra_ok:
            print(f"Could not deliver to chat {cid}")
    return ok


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data):
    atomic_write_bytes(path, json.dumps(data, indent=2, ensure_ascii=False).encode())


def load_applied() -> list:
    return load_json(config.STATE_DIR / "applied.json", [])


def applied_for(title: str, applied: list) -> list:
    """Jobs you signed at the company a post is about (fuzzy: prefix either way)."""
    k = ev_mod.company_key(re.sub(r"\[.*?\]|\(.*?\)", "", title))
    if len(k) < 3:
        return []
    out = []
    for j in applied:
        a = ev_mod.company_key(re.sub(r"\[.*?\]|\(.*?\)", "", j["company"]))
        if a and (a == k or (min(len(a), len(k)) >= 4 and (a.startswith(k) or k.startswith(a)))):
            out.append(j)
    return out


def record_event(state: dict, e, link: str, tentative: bool = False) -> None:
    """Remember a calendared event so the daemon can ping you before it starts.
    A reschedule (new start time) resets which reminders were already sent."""
    eid = calendar_sync.event_id(e)
    old = state.setdefault("events", {}).get(eid)
    sent = old["sent"] if old and old["start"] == e.start.isoformat() else []
    state["events"][eid] = {"title": e.title, "kind": e.kind, "start": e.start.isoformat(),
                            "venue": e.venue, "link": link, "maybe": tentative, "sent": sent}


def send_reminders(state: dict, dry: bool = False) -> None:
    now = datetime.now(config.IST)
    for eid, ev in list(state.get("events", {}).items()):
        start = datetime.fromisoformat(ev["start"])
        left = (start - now).total_seconds() / 60
        if left < -120:
            del state["events"][eid]
            continue
        if left <= 0:
            continue
        mark = next((m for m in (15, 60) if left <= m), None)  # tightest window we're in
        if mark is None or mark in ev["sent"]:
            continue
        where = f"\n📍 {esc(ev['venue'])}" if ev.get("venue") else ""
        maybe = " (not confirmed you're on the list)" if ev.get("maybe") else ""
        msg = (f"⏰ <b>{esc(ev['title'])}</b> starts in ~{int(left)} min "
               f"({start:%H:%M}){maybe}{where}\n🔗 {esc(ev['link'])}")
        if broadcast(msg):
            ev["sent"] += [m for m in (15, 60) if m >= mark and m not in ev["sent"]]


def highlighter():
    roll = re.escape(config.my_roll())
    name = "|".join(re.escape(t) for t in config.my_name().split())
    extra = config.env("HIGHLIGHT_REGEX")
    pat = "|".join(p for p in (rf"\b{roll}\b", rf"\b(?:{name})\b" if name else "", extra) if p)
    rx = re.compile(pat, re.I)
    return lambda escaped: rx.sub(lambda m: f"<b><u>{m.group(0)}</u></b>", escaped)


# ---------------------------------------------------------------- processing

def analyse(post: dict, session_state: dict, final: bool):
    """Gather everything we know about a post. Returns None if the post should
    be retried later (a linked file could not be read yet)."""
    html = post.get("raw_content", "")
    lines = shortlist.html_to_lines(html)
    roll, name = config.my_roll(), config.my_name()

    scans = [("post", matcher.scan(lines, roll, name, "post table/text"))]
    docs, errors = [], []
    for url in shortlist.linked_urls(html):
        d = shortlist.load_doc(url)
        if d.error:
            errors.append((url, d.error))
            continue
        docs.append(d)
        scans.append((d.name, matcher.scan(d.lines, roll, name, d.name)))

    if errors and not final:
        return None
    return {"lines": lines, "scans": scans, "docs": docs, "errors": errors}


def decide_calendar(post, info, evs, state, dry, dry_future=False):
    """Add events only when the user is actually on that company's list."""
    key_hit = None
    results = []
    link = post["link"]
    hits = [h for _, s in info["scans"] for h in s.hits]
    confirmed = [h for h in hits if h.confirmed]
    company = ev_mod.company_key(post["title"])
    if confirmed:
        sec = "waitlisted" if all(h.section == "waitlisted" for h in confirmed) else "shortlisted"
        state.setdefault("my_companies", {})[company] = sec
    status = state.get("my_companies", {}).get(company)

    doc_hit = next((h for h in confirmed if h.source != "post table/text"), None)
    for e in evs:
        label = f"{e.title} — {e.start:%a %d %b %H:%M}"
        if e.kind == "deadline" and re.search(r"\bJAF\b", post["title"], re.I):
            continue  # JAF-signing deadlines are not something to calendar
        if e.start < datetime.now(config.IST) and not dry_future:
            results.append(f"▫️ Already past, not added: {label}")
            continue
        if doc_hit and (not e.venue or e.venue.lower() in ("click here", "here", "link")):
            # Venue PDFs list a room next to your name: use that instead of the link text.
            tail = re.sub(r"^.*?" + re.escape(config.my_name().split()[-1]) + r"\s*", "", doc_hit.line, flags=re.I).strip()
            e.venue = f"{tail} (per {doc_hit.source})" if tail else e.venue
        if e.needs_review:
            results.append(f"⚠️ NOT added, please verify: {label} ({e.note})")
            continue
        status = state.get("my_companies", {}).get(ev_mod.company_key(e.company)) or status
        if status == "shortlisted":
            tentative = False
        elif (status == "waitlisted" or config.flag("CAL_ADD_UNCONFIRMED")
              or (e.kind in ("test", "talk") and applied_for(e.company, load_applied()))):
            tentative = True  # applied there, so the test/talk is probably yours too
        else:
            results.append(f"▫️ Not added (you're not on a list for {e.company}): {label}")
            continue
        try:
            r = calendar_sync.upsert(e, link, tentative=tentative, dry_run=dry)
        except requests.RequestException as exc:
            print(f"Calendar error for {label}: {exc!r}")
            results.append(f"⚠️ Calendar error for {label}: {exc}")
            continue
        if not dry and r != "dry-run":
            record_event(state, e, link, tentative)
        if r == "dry-run" and not calendar_sync.configured() and not dry:
            results.append(f"▫️ Calendar not configured: {label}")
        else:
            results.append(f"📅 {'[maybe] ' if tentative else ''}{r}: {label}"
                           + (f" @ {e.venue}" if e.venue else ""))
    return results


def build_message(post, info, cal_lines, hl) -> str:
    title = esc(post["title"])
    scans, errors = info["scans"], info["errors"]
    hits = [h for _, s in scans for h in s.hits]
    entries = sum(s.entries for _, s in scans)
    is_list = entries > 0 or LIST_TITLE_RE.search(post["title"])
    files = ", ".join(esc(d.name) for d in info["docs"]) or "inline table"
    out = []
    mine = applied_for(post["title"], load_applied())
    star = ""
    if mine:
        star = "⭐ <b>You applied here:</b> " + "; ".join(
            f"JC{esc(j['code'])} {esc(j['title'])}" for j in mine[:3]) + "\n"

    confirmed = [h for h in hits if h.confirmed]
    if confirmed:
        best = sorted(confirmed, key=lambda h: h.section != "shortlisted")[0]
        word = {"shortlisted": "SHORTLISTED ✅", "waitlisted": "WAITLISTED 🟡"}.get(best.section, "ON THE LIST ✅")
        out.append(f"🎯🎯 <b>YOU ARE {word}</b>\n<b>{title}</b>")
        out.append(f"Matched on {best.how} in {esc(best.source)}:\n<code>{esc(best.line)}</code>")
    elif hits:
        out.append(f"🟡 <b>Possible match (name only, roll not found)</b>\n<b>{title}</b>")
        out.append(f"<code>{esc(hits[0].line)}</code>\nVerify manually.")
    elif is_list and entries:
        out.append(f"▫️ <b>{title}</b>\nNot on this list (read {entries} {'name' if entries == 1 else 'names'} from {files}).")
    elif is_list:
        out.append(f"⚠️ <b>{title}</b>\nCould not read any entries — check the post manually.")
    else:
        body = []
        used = 0
        for ln in info["lines"]:
            if used + len(ln) > 1800:
                body.append("…")
                break
            body.append(hl(esc(ln)))
            used += len(ln)
        out.append(f"🆕 <b>{hl(title)}</b>\n" + "\n".join(body))

    if star:
        out.insert(0, star.strip())
    for url, err in errors:
        out.append(f"⚠️ Could not read {esc(url)}: {esc(err)}")
    if cal_lines:
        out.append("\n".join(esc(c) for c in cal_lines))
    out.append(f"🔗 {esc(post['link'])}")
    return "\n\n".join(out)[:4096]


def process_post(post, state, dry, final=True):
    pid = v2_watcher.post_id(post)
    info = analyse(post, state, final)
    if info is None:
        return None
    evs = []
    if EVENT_TITLE_RE.search(post["title"]) or re.search(r"\bDeadline\b", " ".join(info["lines"]), re.I):
        evs = ev_mod.extract(post["title"], info["lines"], post.get("published", ""))
    cal = decide_calendar(post, info, evs, state, dry, dry_future=dry)
    return build_message(post, info, cal, highlighter())


# ---------------------------------------------------------------- fetching

def fetch_with_login(session, state):
    try:
        posts = v2_watcher.fetch_posts(session, quiet=True)
    except requests.RequestException as exc:
        print(f"Blog fetch failed: {exc}")
        return None
    if posts:
        save_session(session)
        return posts
    last = state.get("last_login")
    if last and datetime.now(timezone.utc) - datetime.fromisoformat(last) < LOGIN_COOLDOWN:
        print("No posts and login cooldown active; skipping.")
        return None
    state["last_login"] = datetime.now(timezone.utc).isoformat()
    if not login(session):
        send_telegram("⚠️ Placements bot: SSO login failed, check credentials/TOTP secret.")
        return None
    try:
        posts = v2_watcher.fetch_posts(session)
    except requests.RequestException as exc:
        print(f"Blog fetch after login failed: {exc}")
        return None
    save_session(session)
    return posts or None


def fetch_older_page(session) -> list:
    import feedparser
    try:
        r = session.get(config.env("PLACEMENT_BLOG_URL").rstrip("/") + "/?feed=rss2&paged=2", timeout=common.HTTP_TIMEOUT)
        out = []
        for e in feedparser.parse(r.content).entries:
            body = e["content"][0]["value"] if e.get("content") else e.get("summary", "")
            out.append({"title": e.title.strip(), "link": e.link, "guid": e.get("id", e.link),
                        "published": e.get("published", ""), "raw_content": body})
        return out
    except requests.RequestException:
        return []


def run_once(session) -> None:
    poll_subscribers()
    seen = load_json(SEEN_FILE, {})
    state = load_json(STATE_FILE, {})
    posts = fetch_with_login(session, state)
    now_iso = datetime.now(timezone.utc)
    if posts:
        state["last_ok"] = now_iso.isoformat()
    else:  # tell me if the bot has been blind for a while (throttled to once per 3h)
        last_ok = state.get("last_ok")
        blind = (now_iso - datetime.fromisoformat(last_ok)) if last_ok else None
        warned = state.get("last_blind_alert")
        if blind and blind > timedelta(minutes=30) and (
                not warned or now_iso - datetime.fromisoformat(warned) > timedelta(hours=3)):
            send_telegram(f"⚠️ Placements bot hasn't been able to read the blog for {int(blind.total_seconds() // 60)} min.")
            state["last_blind_alert"] = now_iso.isoformat()
    send_reminders(state)
    save_json(STATE_FILE, state)
    if not posts:
        return
    if all(v2_watcher.post_id(p) not in seen for p in posts):
        posts += fetch_older_page(session)  # burst of announcements: don't miss anything beyond the newest 10
    new = [p for p in posts if v2_watcher.post_id(p) not in seen]
    for p in reversed(new):  # oldest first, so the newest ends up last in the chat
        pid = v2_watcher.post_id(p)
        age = v2_watcher.post_age(p)
        if age is not None and age > STALE_POST_CUTOFF:
            seen[pid] = p["title"]
            continue
        attempts = state.setdefault("attempts", {}).get(pid, 0) + 1
        state["attempts"][pid] = attempts
        try:
            msg = process_post(p, state, dry=False, final=attempts >= MAX_DOC_ATTEMPTS)
        except Exception as exc:  # one bad post must not block the others
            print(f"Processing '{p['title']}' failed: {exc!r}")
            if attempts < MAX_DOC_ATTEMPTS:
                continue
            msg = f"🆕 <b>{esc(p['title'])}</b>\n⚠️ Bot could not analyse this post ({esc(repr(exc))}).\n🔗 {esc(p['link'])}"
        if msg is None:
            print(f"'{p['title']}': linked file not readable yet (attempt {attempts}); will retry.")
            continue
        if broadcast(msg):
            seen[pid] = p["title"]
            state["attempts"].pop(pid, None)
        save_json(SEEN_FILE, seen)
        save_json(STATE_FILE, state)
    save_json(SEEN_FILE, seen)
    save_json(STATE_FILE, state)
    print(f"Checked {len(posts)} posts, {len(new)} new.")


def acquire_lock():
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(LOCK_FILE, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return f


# ---------------------------------------------------------------- replay

def replay(path: str) -> None:
    html = open(path, encoding="utf-8").read()
    soup = BeautifulSoup(html, "html.parser")
    posts = []
    for a in soup.select("article"):
        t = a.select_one(".entry-title a")
        c = a.select_one(".entry-content")
        tm = a.select_one("time")
        if not (t and c):
            continue
        posts.append({"title": t.get_text(strip=True), "link": t["href"], "guid": t["href"],
                      "published": tm["datetime"] if tm else "", "raw_content": c.decode_contents()})
    state = {"my_companies": {}}
    for p in reversed(posts):
        msg = process_post(p, state, dry=True, final=True)
        print("=" * 70)
        print(re.sub(r"</?(b|u|code)>", "", msg.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")))
    print("=" * 70, f"\nreplayed {len(posts)} posts; companies where you're listed: {state['my_companies']}")


def whoami() -> None:
    """Print chat ids that have messaged the bot (send it /start first)."""
    r = requests.get(f"https://api.telegram.org/bot{config.env('TELEGRAM_BOT_TOKEN')}/getUpdates", timeout=20)
    seen = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name", "")
            for u in r.json().get("result", []) if "message" in u}
    print(seen or "No messages yet: open the bot in Telegram, send /start, run this again.")


def main():
    if "--whoami" in sys.argv:
        whoami()
        return
    if "--replay" in sys.argv:
        replay(sys.argv[sys.argv.index("--replay") + 1])
        return
    lock = acquire_lock()
    if not lock:
        print("Another instance is running; exiting.")
        return
    session = load_session()
    if "--daemon" in sys.argv:
        while True:
            try:
                run_once(session)
            except Exception as exc:
                print(f"cycle error (continuing): {exc!r}")
            time.sleep(60)
    else:
        run_once(session)


if __name__ == "__main__":
    main()
