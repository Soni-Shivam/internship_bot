#!/usr/bin/env python3
"""Scan the last N blog posts (dry run: sends nothing, writes no calendar/state)
and summarise where you are shortlisted and which tests/events are upcoming.

    python scan_history.py 50            # report only
    python scan_history.py 50 --apply    # also put upcoming events on your calendar
"""
import re
import sys
from datetime import datetime, timedelta

import config

config.check_env()

import feedparser  # noqa: E402

import events as ev_mod  # noqa: E402
import matcher  # noqa: E402
import shortlist  # noqa: E402
import placement_watcher as pw  # noqa: E402
from common import HTTP_TIMEOUT, load_session  # noqa: E402


def fetch(n: int) -> list:
    s = load_session()
    base = config.env("PLACEMENT_BLOG_URL").rstrip("/")
    posts, page = [], 1
    while len(posts) < n:
        r = s.get(f"{base}/?feed=rss2&paged={page}", timeout=HTTP_TIMEOUT)
        if r.status_code != 200:
            break
        entries = feedparser.parse(r.content).entries
        if not entries:
            break
        for e in entries:
            body = e["content"][0]["value"] if e.get("content") else e.get("summary", "")
            posts.append({"title": e.title.strip(), "link": e.link, "published": e.get("published", ""),
                          "raw_content": body})
        page += 1
    return posts[:n]


def apply_calendar(upcoming, lists, applied) -> None:
    """Backfill the calendar for upcoming events, newest post first so a
    rescheduled test is written once with its latest time (one invite, not two)."""
    import calendar_sync
    state = pw.load_json(pw.STATE_FILE, {})
    on_list = {}
    for _, title, h in lists:
        if h.confirmed:
            k = ev_mod.company_key(title)
            on_list[k] = "waitlisted" if h.section == "waitlisted" and on_list.get(k) != "shortlisted" else "shortlisted"
    rooms = {}
    for _, title, h in lists:
        m = re.search(r"(?:\||\s)([A-Z]{1,3}\s?\d{2,3})\s*$", h.line)
        if h.confirmed and m and h.source != "post":
            rooms[ev_mod.company_key(title)] = f"{m.group(1)} (per {h.source})"
    done = set()
    now = datetime.now(config.IST)
    for e, mine, link in upcoming:
        eid = calendar_sync.event_id(e)
        if eid in done or e.needs_review:
            continue
        if e.start < now and e.kind not in ("test", "interview", "talk"):
            continue  # only re-sync recently started tests, never create past deadlines
        if not e.venue:
            e.venue = rooms.get(ev_mod.company_key(e.company), "")
        status = on_list.get(ev_mod.company_key(e.company))
        if status == "shortlisted":
            tentative = False
        elif status == "waitlisted" or (mine and e.kind in ("test", "talk")):
            tentative = True
        else:
            continue
        done.add(eid)
        pw.record_event(state, e, link, tentative)
        print(f"calendar {calendar_sync.upsert(e, link, tentative=tentative)}: {e.title} {e.start:%a %d %b %H:%M}"
              f"{' [maybe]' if tentative else ''}")
    _save_seed(state, on_list)


def _save_seed(state, on_list):
    state.setdefault("my_companies", {}).update(on_list)
    pw.save_json(pw.STATE_FILE, state)


def main(n: int, apply: bool = False) -> None:
    posts = fetch(n)
    applied = pw.load_applied()
    roll, name = config.my_roll(), config.my_name()
    now = datetime.now(config.IST)
    lists, all_events, unread = [], [], []
    for p in posts:
        lines = shortlist.html_to_lines(p["raw_content"])
        scans = [matcher.scan(lines, roll, name, "post")]
        for url in shortlist.linked_urls(p["raw_content"]):
            d = shortlist.load_doc(url)
            if d.error:
                unread.append((p["title"], d.error))
            else:
                scans.append(matcher.scan(d.lines, roll, name, d.name))
        for h in (h for s in scans for h in s.hits):
            lists.append((p["published"][:22], p["title"], h))
        if pw.EVENT_TITLE_RE.search(p["title"]) or re.search(r"\bDeadline\b", " ".join(lines), re.I):
            for e in ev_mod.extract(p["title"], lines, p["published"]):
                if e.kind == "deadline" and re.search(r"\bJAF\b", p["title"], re.I):
                    continue  # JAF-signing deadlines aren't calendar material
                all_events.append((e, bool(pw.applied_for(e.company, applied)), p["link"]))
    # Newest post wins per event (a later post reschedules an earlier one), decided BEFORE
    # dropping events that already started, so an old "postponed to X" can't resurface.
    import calendar_sync
    latest = {}
    for item in all_events:  # feed order is newest first
        latest.setdefault(calendar_sync.event_id(item[0]), item)
    upcoming = [i for i in latest.values() if i[0].start >= now - timedelta(hours=24)]
    print(f"Scanned {len(posts)} posts ({posts[-1]['published'][:16]} … {posts[0]['published'][:16]})\n")
    print("== YOUR SHORTLISTS / LIST HITS ==")
    for pub, title, h in sorted(lists, key=lambda x: x[:2]):
        print(f"- {h.section.upper():11} {'(name only!) ' if not h.confirmed else ''}{title}  [{pub}]\n    {h.line}  <{h.source}>")
    if not lists:
        print("none")
    print("\n== UPCOMING (not yet started) ==")
    for e, mine, link in sorted(upcoming, key=lambda x: x[0].start):
        if e.start < now:
            continue
        print(f"- {e.start:%a %d %b %H:%M} {e.kind:9} {e.company}{' ⭐applied' if mine else ''}"
              f"{' @ ' + e.venue if e.venue else ''}  {link}")
    if not upcoming:
        print("none")
    if apply:
        print("\n== CALENDAR ==")
        apply_calendar(upcoming, lists, applied)
    if unread:
        print("\n== FILES THAT COULD NOT BE READ ==")
        for t, err in unread:
            print(f"- {t}: {err}")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 50, "--apply" in sys.argv)
