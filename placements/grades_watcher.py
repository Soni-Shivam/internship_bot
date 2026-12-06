"""Watch the ASC portal's Performance Summary and Telegram the owner when a grade
appears or changes, or SPI/CPI rows change. One pass per run (cron).

  python grades_watcher.py          one pass
  python grades_watcher.py --dry    print diff, send nothing, save nothing

Grades go ONLY to GRADES_CHAT_ID (falls back to TELEGRAM_CHAT_ID), never to
subscribers: they are private."""

import json
import os
import pickle
import re
import sys
from datetime import datetime
from html import escape

import requests
from bs4 import BeautifulSoup

import config
from common import atomic_write_bytes, login, send_telegram  # noqa: E402  (config puts v2 on path)

HOME = "https://portal.iitb.ac.in/asc/Home"
SSO_HANDOFF = "https://portal.iitb.ac.in/asc/SSOLogin"
STATE = config.STATE_DIR / "grades.json"
SESSION = config.STATE_DIR / "asc_session.pkl"
TIMEOUT = (5, 30)
PENDING = "Not allotted"


def parse(html: str) -> dict:
    """{"spi": {"2025 Spring": "9.18/9.35", ...}, "grades": {"2026-27/Autumn|IE 301 Operations Analysis": "AA", ...}}"""
    soup = BeautifulSoup(html, "html.parser")
    tab = soup.find(id="tabs-0")
    if tab is None:
        raise ValueError("Performance Summary tab not found")
    spi = {}
    for tr in tab.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td", recursive=False)]
        if len(tds) == 8 and re.fullmatch(r"\d{4}", tds[0]):
            spi[f"{tds[0]} {tds[1]}"] = f"SPI {tds[2]} / CPI {tds[3]}"
    grades = {}
    for h3 in tab.find_all("h3"):
        m = re.search(r"Year/Semester:\s*(\S+)", h3.get_text())
        table = h3.find_next("table")
        if not m or table is None:
            continue
        for tr in table.find_all("tr"):
            tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td", recursive=False)]
            if len(tds) < 5 or tds[0] == "Course Code":
                continue
            code = tds[0].replace("(M)", "").strip()
            grades[f"{m.group(1)}|{code} {tds[1]}"] = tds[-2] or PENDING
    if not spi and not grades:
        raise ValueError("parsed nothing; page layout changed?")
    return {"spi": spi, "grades": grades}


def fetch(session: requests.Session) -> str:
    """Home page HTML, logging in through SSO if the saved ASC session expired."""
    r = session.get(HOME, timeout=TIMEOUT)
    if "/asc/Login" in r.url or 'id="tabs-0"' not in r.text:
        if not login(session):
            raise RuntimeError("SSO login failed")
        r = session.get(SSO_HANDOFF, timeout=TIMEOUT)  # SSO cookie -> ASC session, lands on Home
        if 'id="tabs-0"' not in r.text:
            r = session.get(HOME, timeout=TIMEOUT)
    if 'id="tabs-0"' not in r.text:
        raise RuntimeError(f"ASC home not reachable after login (at {r.url})")
    return r.text


def diff(old: dict, new: dict) -> list:
    lines = []
    for key, g in new["grades"].items():
        prev = old.get("grades", {}).get(key)
        if g == prev or (prev is None and g == PENDING):
            continue
        sem, course = key.split("|", 1)
        arrow = f"{prev} → {g}" if prev and prev != PENDING else g
        lines.append(f"🎓 <b>{escape(course)}</b> ({sem}): <b>{arrow}</b>")
    for key, v in new["spi"].items():
        if old.get("spi", {}).get(key) != v:
            lines.append(f"📊 {key}: {v}")
    return lines


def main() -> None:
    dry = "--dry" in sys.argv
    if config.env("GRADES_BOT_TOKEN"):  # send_telegram reads this; own process, so the placement bot is unaffected
        os.environ["TELEGRAM_BOT_TOKEN"] = config.env("GRADES_BOT_TOKEN")
    session = requests.Session()
    if SESSION.exists():
        try:
            session.cookies.update(pickle.loads(SESSION.read_bytes()))
        except Exception:
            pass
    chat = config.env("GRADES_CHAT_ID") or config.env("TELEGRAM_CHAT_ID")
    try:
        new = parse(fetch(session))
    except Exception as exc:
        print(f"{datetime.now():%F %T} grades: {exc}")
        sys.exit(1)
    atomic_write_bytes(SESSION, pickle.dumps(session.cookies))

    first = not STATE.exists()
    old = {} if first else json.loads(STATE.read_text())
    lines = diff(old, new)
    pending = sum(g == PENDING for g in new["grades"].values())
    if first:
        msg = f"👀 Watching ASC grades. {len(new['grades'])} courses tracked, {pending} still not allotted."
    elif lines:
        msg = "\n".join(lines) + f"\n\n{pending} grade(s) still not allotted."
    else:
        msg = None
    print(f"{datetime.now():%F %T} grades: {len(lines)} change(s), {pending} pending")
    if dry:
        print(msg or "(no message)")
        return
    if msg and not send_telegram(msg, chat_id=chat)[0]:
        sys.exit(1)  # don't save state, so the change is re-sent next run
    atomic_write_bytes(STATE, json.dumps(new, indent=1).encode())


if __name__ == "__main__":
    main()
