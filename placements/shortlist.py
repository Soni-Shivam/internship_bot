"""Turn a blog post into searchable text: inline tables plus any linked
PDF / spreadsheet / CSV (IITB's Nextcloud "bighome" share links)."""

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

import config

MAX_BYTES = 15 * 1024 * 1024
TIMEOUT = (5, 40)
NEXTCLOUD_SHARE_RE = re.compile(r"^(https?://[^/]+/(?:index\.php/)?s/[A-Za-z0-9]+)/?$")


@dataclass
class Doc:
    url: str
    name: str
    lines: list
    error: str = ""


def html_to_lines(html: str) -> list:
    """Text lines in document order; every table row becomes one 'a | b' line
    (so a roll number and its name land on the same line)."""
    soup = BeautifulSoup(html or "", "html.parser")
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        tr.replace_with("\n" + " | ".join(c for c in cells if c) + "\n")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"]):
        tag.insert_before("\n")
        tag.insert_after("\n")
    text = soup.get_text("")
    return [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n") if ln.strip()]


def host_allowed(url: str) -> bool:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname.lower()
    return any(host == a or (a.startswith(".") and host.endswith(a)) for a in config.allowed_hosts())


def linked_urls(raw_html: str) -> list:
    soup = BeautifulSoup(raw_html or "", "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        u = a["href"].strip()
        if host_allowed(u) and u not in out:
            out.append(u)
    return out


def _download_url(url: str) -> str:
    m = NEXTCLOUD_SHARE_RE.match(url)
    return m.group(1) + "/download" if m else url


def _fetch(url: str):
    dl = _download_url(url)
    last = None
    for attempt in range(3):
        try:
            with requests.get(dl, timeout=TIMEOUT, stream=True, allow_redirects=True) as r:
                if not host_allowed(r.url):
                    return None, "", "redirected to a host that is not allowed"
                if r.status_code in (401, 403):
                    return None, "", f"needs login/password (HTTP {r.status_code})"
                r.raise_for_status()
                buf = bytearray()
                for chunk in r.iter_content(65536):
                    buf += chunk
                    if len(buf) > MAX_BYTES:
                        return None, "", "file larger than 15 MB"
                cd = r.headers.get("content-disposition", "")
                m = re.search(r'filename="?([^";]+)', cd)
                fname = requests.utils.unquote(m.group(1)) if m else urlparse(r.url).path.rsplit("/", 1)[-1]
                return bytes(buf), (fname or "file") + "|" + r.headers.get("content-type", ""), ""
        except requests.RequestException as exc:
            last = str(exc)
    return None, "", f"download failed: {last}"


def _pdf_lines(data: bytes) -> list:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    lines = []
    for page in reader.pages:
        lines += (page.extract_text() or "").splitlines()
    return lines


def _xlsx_lines(data: bytes) -> list:
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    lines = []
    for ws in wb.worksheets:
        lines.append(ws.title)  # sheet names often are "Main List"/"Waitlist"
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) for c in row if c is not None and str(c).strip()]
            if cells:
                lines.append(" | ".join(cells))
    return lines


def load_doc(url: str) -> Doc:
    data, meta, err = _fetch(url)
    if err:
        return Doc(url, "", [], err)
    fname, _, ctype = meta.partition("|")
    low = fname.lower()
    try:
        if data[:4] == b"%PDF":
            lines = _pdf_lines(data)
        elif data[:2] == b"PK" or low.endswith((".xlsx", ".xlsm")):
            lines = _xlsx_lines(data)
        elif low.endswith(".csv") or "csv" in ctype:
            text = data.decode("utf-8", "replace")
            lines = [" | ".join(r) for r in csv.reader(io.StringIO(text))]
        elif "html" in ctype:
            lines = html_to_lines(data.decode("utf-8", "replace"))
        else:
            return Doc(url, fname, [], f"unsupported file type ({ctype or 'unknown'})")
    except Exception as exc:  # corrupt / encrypted file
        return Doc(url, fname, [], f"could not parse {fname}: {exc}")
    if not any(ln.strip() for ln in lines):
        return Doc(url, fname, [], f"{fname} has no extractable text (scanned image?) — check it manually")
    return Doc(url, fname, lines)


def doc_cache_key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:16]
