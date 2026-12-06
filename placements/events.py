"""Pull schedulable events (tests, interviews, deadlines) out of a post.

Two independent extractors: a strict regex parser and the optional LLM. If
both produce a start time and they disagree, the event is flagged
`needs_review` and is never auto-added to the calendar."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import config
import llm

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
DATE_RE = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]{3,9})\.?,?\s+(\d{4})")
TIME_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([AaPp])\.?[Mm]\.?")
COMPANY_SPLIT = re.compile(r"\s*[|:–-]\s+")
SUFFIX_RE = re.compile(r"\b(pvt|private|ltd|limited|india|global|inc|llp|technologies|technology|the|company|corp)\b", re.I)


@dataclass
class Event:
    kind: str
    company: str
    title: str
    start: datetime
    end: Optional[datetime] = None
    venue: str = ""
    audience: str = "unknown"
    source: str = "regex"
    needs_review: bool = False
    note: str = ""


def company_key(title_or_company: str) -> str:
    first = COMPANY_SPLIT.split(title_or_company.strip(), maxsplit=1)[0]
    return re.sub(r"[^a-z0-9]", "", SUFFIX_RE.sub("", first.lower()))


def company_name(title: str) -> str:
    return COMPANY_SPLIT.split(title.strip(), maxsplit=1)[0].strip()


def _clock(m) -> tuple:
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    if not (1 <= h <= 12 and mi < 60):
        return None
    return (h % 12) + (12 if ap == "p" else 0), mi


def _date(text: str):
    m = DATE_RE.search(text)
    if not m:
        return None
    mon = MONTHS.get(m.group(2)[:3].lower())
    if not mon:
        return None
    try:
        return datetime(int(m.group(3)), mon, int(m.group(1)), tzinfo=config.IST)
    except ValueError:
        return None


def _kind(title: str) -> str:
    t = title.lower()
    if "interview" in t:
        return "interview"
    if "test" in t or "assessment" in t or "oa" in t.split():
        return "test"
    if "talk" in t or "ppt" in t or "presentation" in t:
        return "talk"
    return "other"


def regex_events(title: str, lines: list) -> list:
    flat = " ".join(lines)
    flat = re.sub(r"\s+", " ", flat)
    company = company_name(title)
    kind = _kind(title)
    out = []

    m = re.search(r"\bDeadline\s*:?\s*(.{0,90})", flat, re.I)
    if m:
        d = _date(m.group(1))
        t = TIME_RE.search(m.group(1))
        if d and t and _clock(t):
            h, mi = _clock(t)
            start = d.replace(hour=h, minute=mi)
            out.append(Event("deadline", company, f"{company} submission deadline", start,
                             None, source="regex"))

    if kind in ("test", "interview", "talk"):
        m = re.search(r"\bDate\s*:?\s*(.{0,90})", flat, re.I)
        tm = re.search(r"\bTim(?:e|ings?)\s*:?\s*(.{0,70})", flat, re.I)
        # Some posts put the date inside the Time line: "Time: 8 AM- 9 AM, 29 Nov 2026".
        d = (_date(m.group(1)) if m else None) or (_date(tm.group(1)) if tm else None)
        if d and tm:
            times = list(TIME_RE.finditer(tm.group(1)))
            if times and _clock(times[0]):
                h, mi = _clock(times[0])
                start = d.replace(hour=h, minute=mi)
                end = None
                if len(times) > 1 and _clock(times[1]):
                    h2, m2 = _clock(times[1])
                    end = d.replace(hour=h2, minute=m2)
                v = re.search(r"\bVenue\s*:?\s*([^:]{1,80}?)(?:\s+(?:Note|Instructions?)\b|$)", flat, re.I)
                venue = v.group(1).strip() if v else ""
                if re.search(r"announced|conveyed|updated|shared|soon|click|link|^\W*$", venue, re.I):
                    venue = ""  # placeholder text, not a place
                out.append(Event(kind, company, f"{company} {kind}", start, end, venue=venue, source="regex"))
    return out


def _parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s)).replace(tzinfo=config.IST)
    except ValueError:
        return None


def _llm_events(title: str, lines: list, published: str) -> Optional[list]:
    raw = llm.extract_events(title, "\n".join(lines), published)
    if raw is None:
        return None
    out = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        start = _parse_iso(it.get("start"))
        if not start:
            continue
        # A model slip can land years away; real placement events are within ~a year.
        if abs((start - datetime.now(config.IST)).days) > 400:
            continue
        kind = it.get("kind") if it.get("kind") in ("test", "interview", "deadline", "talk", "other") else "other"
        company = (it.get("company") or company_name(title)).strip()
        out.append(Event(kind, company, (it.get("title") or f"{company} {kind}").strip(), start,
                         _parse_iso(it.get("end")), (it.get("venue") or "") or "",
                         it.get("audience") if it.get("audience") in ("all_applicants", "shortlisted_only") else "unknown",
                         source="llm"))
    return out


def extract(title: str, lines: list, published: str = "") -> list:
    rx = regex_events(title, lines)
    ll = _llm_events(title, lines, published)
    if ll is None:
        return rx
    if not rx:
        return ll
    # Both ran: LLM supplies detail (venue, audience); regex is the time authority check.
    merged = []
    for e in ll:
        match = next((r for r in rx if r.kind == e.kind or r.start.date() == e.start.date()), None)
        if match and match.start != e.start:
            e.needs_review = True
            e.note = f"parser says {match.start:%a %d %b %H:%M}, LLM says {e.start:%a %d %b %H:%M}"
        merged.append(e)
    for r in rx:  # regex-only events the LLM missed
        if not any(m.kind == r.kind and m.start.date() == r.start.date() for m in merged):
            merged.append(r)
    return merged
