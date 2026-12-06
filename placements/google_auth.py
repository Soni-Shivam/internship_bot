#!/usr/bin/env python3
"""One-time helper: get a Google Calendar refresh token for the bot.

1. Google Cloud console -> create a project -> enable "Google Calendar API".
2. OAuth consent screen: External, add yourself as a test user.
3. Credentials -> Create OAuth client ID -> "Desktop app". Put the client id /
   secret in placements/.env (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET).
4. Run this on a machine with a browser:  python google_auth.py
   Paste the printed GOOGLE_REFRESH_TOKEN into placements/.env on the server."""

import http.server
import threading
import urllib.parse
import webbrowser

import requests

import config

SCOPE = "https://www.googleapis.com/auth/calendar.events"
PORT = 8765


def main():
    cid, secret = config.env("GOOGLE_CLIENT_ID"), config.env("GOOGLE_CLIENT_SECRET")
    if not cid or not secret:
        raise SystemExit("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in placements/.env first.")
    redirect = f"http://127.0.0.1:{PORT}"
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got["code"] = (q.get("code") or [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab.")
            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *a):
            pass

    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent"})
    print("Opening browser; if nothing opens, visit:\n" + url)
    webbrowser.open(url)
    http.server.HTTPServer(("127.0.0.1", PORT), H).serve_forever()
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "code": got.get("code"), "client_id": cid, "client_secret": secret,
        "redirect_uri": redirect, "grant_type": "authorization_code"}, timeout=20)
    r.raise_for_status()
    print("\nGOOGLE_REFRESH_TOKEN=" + r.json()["refresh_token"])


if __name__ == "__main__":
    main()
