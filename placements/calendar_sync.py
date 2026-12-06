"""Create/update Google Calendar events.

Event ids are derived from company+kind, so a later post that reschedules the
same test updates the existing event instead of creating a duplicate.
Auth: an OAuth refresh token for your own Google account (see google_auth.py).
Scope used: calendar.events only."""

import hashlib
import time
import re
from datetime import timedelta

import requests

import config
from events import Event, company_key

API = "https://www.googleapis.com/calendar/v3"
_token = {"v": None, "exp": 0.0}


def configured() -> bool:
    return all(config.env(k) for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"))


def _access_token(force: bool = False) -> str:
    # Google access tokens last ~1h and this runs in a long-lived daemon, so cache with expiry.
    if _token["v"] and not force and time.time() < _token["exp"] - 60:
        return _token["v"]
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": config.env("GOOGLE_CLIENT_ID"),
        "client_secret": config.env("GOOGLE_CLIENT_SECRET"),
        "refresh_token": config.env("GOOGLE_REFRESH_TOKEN"),
        "grant_type": "refresh_token"}, timeout=20)
    r.raise_for_status()
    data = r.json()
    _token["v"] = data["access_token"]
    _token["exp"] = time.time() + int(data.get("expires_in", 3600))
    return _token["v"]


def _call(method: str, url: str, **kw):
    """Calendar API request; on 401 refresh the token once and retry."""
    for attempt in (0, 1):
        h = {"Authorization": f"Bearer {_access_token(force=attempt == 1)}"}
        r = requests.request(method, url, headers=h, timeout=20, **kw)
        if r.status_code != 401:
            return r
    return r


def event_id(ev: Event) -> str:
    # Calendar ids must be base32hex (a-v, 0-9), 5-1024 chars; sha1 hex qualifies.
    return hashlib.sha1(f"placements:{company_key(ev.company)}:{ev.kind}".encode()).hexdigest()


def _body(ev: Event, link: str, tentative: bool) -> dict:
    end = ev.end or (ev.start + (timedelta(minutes=15) if ev.kind == "deadline" else timedelta(hours=1)))
    prefix = {"test": "📝 ", "interview": "🎤 ", "deadline": "⏰ ", "talk": "🎙️ "}.get(ev.kind, "")
    reminders = [180, 60] if ev.kind == "deadline" else [60, 15]
    desc = [f"{ev.company} — {ev.kind}", link]
    if ev.venue:
        desc.insert(1, f"Venue: {ev.venue}")
    if ev.note:
        desc.append(f"Note: {ev.note}")
    desc.append("Added by placements bot.")
    attendees = [{"email": a.strip()} for a in config.env("CAL_ATTENDEES").split(",") if a.strip()]
    return {
        **({"attendees": attendees} if attendees else {}),
        "id": event_id(ev),
        "summary": ("[maybe] " if tentative else "") + prefix + ev.title,
        "description": "\n".join(desc),
        "location": ev.venue or "",
        "start": {"dateTime": ev.start.isoformat(), "timeZone": "Asia/Kolkata"},
        "end": {"dateTime": end.isoformat(), "timeZone": "Asia/Kolkata"},
        "status": "tentative" if tentative else "confirmed",
        "reminders": {"useDefault": False,
                      "overrides": [{"method": "popup", "minutes": m} for m in reminders]},
    }


def upsert(ev: Event, link: str, tentative: bool = False, dry_run: bool = False) -> str:
    """Returns 'created' | 'updated' | 'unchanged' | 'dry-run'. Raises on API errors."""
    body = _body(ev, link, tentative)
    if dry_run or not configured():
        return "dry-run"
    cal = requests.utils.quote(config.env("GCAL_CALENDAR_ID", "primary"), safe="")
    url = f"{API}/calendars/{cal}/events"
    cur = _call("GET", f"{url}/{body['id']}")
    if cur.status_code == 200:
        old = cur.json()
        same = (old.get("status") != "cancelled"
                and old.get("start", {}).get("dateTime", "")[:16] == ev.start.isoformat()[:16]
                and old.get("summary") == body["summary"] and old.get("location", "") == body["location"])
        if same:
            return "unchanged"
        r = _call("PATCH", f"{url}/{body['id']}", params={"sendUpdates": "all"}, json=body)
        r.raise_for_status()
        return "updated"
    if cur.status_code not in (404, 410):
        cur.raise_for_status()
    r = _call("POST", url, params={"sendUpdates": "all"}, json=body)
    r.raise_for_status()
    return "created"
