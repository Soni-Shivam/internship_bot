"""Configuration for the placements bot.

Values come from placements/.env. They are loaded with override so that a
neighbouring v2/.env (the internship bot, which common.py auto-loads) can never
leak its Telegram token or chat id into this bot."""

import os
import sys
from datetime import timedelta, timezone
from pathlib import Path

from dotenv import dotenv_values

HERE = Path(__file__).parent
V2 = HERE.parent / "v2"
STATE_DIR = HERE / "state"
IST = timezone(timedelta(hours=5, minutes=30))

# Load before importing anything from v2 (common.py calls load_dotenv itself).
_vals = {k: v for k, v in dotenv_values(HERE / ".env").items() if v is not None}
os.environ.update(_vals)
if "PLACEMENT_BLOG_URL" in _vals:
    os.environ["BLOG_URL"] = _vals["PLACEMENT_BLOG_URL"]  # watcher.fetch_posts reads BLOG_URL

sys.path.insert(0, str(V2))

REQUIRED = ["SSO_LOGIN_URL", "SSO_USERNAME", "SSO_PASSWORD", "SSO_TOTP_SECRET",
            "PLACEMENT_BLOG_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
            "MY_ROLL", "MY_NAME"]


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def flag(key: str, default: bool = False) -> bool:
    return env(key, "true" if default else "false").lower() in ("1", "true", "yes", "on")


def check_env() -> None:
    missing = [k for k in REQUIRED if not env(k)]
    if missing:
        sys.exit(f"Missing env vars {missing}. Copy placements/.env.example to placements/.env.")


def my_roll() -> str:
    return env("MY_ROLL").upper()


def my_name() -> str:
    return env("MY_NAME")


# Only fetch shortlist/venue files from these hosts (suffix match). Blog posts
# are semi-trusted input; this stops a stray link from making the server fetch
# arbitrary URLs.
def allowed_hosts() -> list:
    return [h.strip().lower() for h in env("ALLOWED_FILE_HOSTS", "bighome.iitb.ac.in,.iitb.ac.in").split(",") if h.strip()]
