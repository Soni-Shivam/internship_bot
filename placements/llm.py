"""Optional LLM helper (Gemini or Claude). Used only to read free-form
announcements into structured events; shortlist matching never uses it.
Returns None whenever no key is configured or the call/parse fails, and the
caller falls back to the regex parser."""

import json
import re

import requests

import config

PROMPT = """You read announcements from a university placement blog (India, timezone IST).
Extract every scheduled event a student must attend or meet: tests, interviews, case-study/assignment
submission deadlines, pre-placement talks. Ignore pure information with no date.
Return ONLY a JSON array (possibly empty). Each item:
{"kind":"test|interview|deadline|talk|other","company":"...","title":"short title",
 "start":"YYYY-MM-DDTHH:MM","end":"YYYY-MM-DDTHH:MM or null","venue":"... or null",
 "audience":"all_applicants|shortlisted_only|unknown"}
Times are IST 24h. Use the announcement's own dates; never guess a missing date -- omit the event instead.
For a deadline, "start" is the deadline moment and "end" is null.
Post published: %(published)s
Title: %(title)s
Body:
%(body)s"""


def provider() -> str:
    p = config.env("LLM_PROVIDER").lower()
    if p in ("gemini", "anthropic"):
        return p
    if config.env("GEMINI_API_KEY"):
        return "gemini"
    if config.env("ANTHROPIC_API_KEY"):
        return "anthropic"
    return ""


def _call(prompt: str) -> str:
    p = provider()
    if p == "gemini":
        model = config.env("GEMINI_MODEL", "gemini-2.5-flash")
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": config.env("GEMINI_API_KEY")},
            json={"contents": [{"parts": [{"text": prompt}]}],
                  "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}},
            timeout=60)
        r.raise_for_status()
        return r.json()["candidates"][0]["content"]["parts"][0]["text"]
    if p == "anthropic":
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": config.env("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01"},
            json={"model": config.env("ANTHROPIC_MODEL", "claude-haiku-5-5"), "max_tokens": 1500,
                  "temperature": 0, "messages": [{"role": "user", "content": prompt}]},
            timeout=60)
        r.raise_for_status()
        return r.json()["content"][0]["text"]
    raise RuntimeError("no LLM configured")


def extract_events(title: str, body: str, published: str):
    """List of raw dicts from the model, or None if unavailable/failed."""
    if not provider():
        return None
    try:
        out = _call(PROMPT % {"title": title, "body": body[:6000], "published": published or "unknown"})
        out = re.sub(r"^```(?:json)?|```$", "", out.strip(), flags=re.M).strip()
        data = json.loads(out)
        return data if isinstance(data, list) else None
    except Exception as exc:
        print(f"LLM extraction failed ({provider()}): {exc}")
        return None
