"""Extract metadata from PDF reports and certificates and write JSON, Excel and Markdown files.

    pip install -r requirements-extract.txt

    python extract_metadata.py path/to/pdf_folder                 # every PDF in the folder
    python extract_metadata.py path/to/folder -r                 # ... including sub-folders
    python extract_metadata.py report.pdf other.pdf              # specific files
    python extract_metadata.py --urls urls.txt                   # URLs, one per line
    python extract_metadata.py pdf_folder --urls urls.txt -o results/metadata
    python extract_metadata.py --urls urls.txt --file-url report.pdf=https://example.com/report.pdf   # use the file for that URL

Writes <out>.json, <out>.xlsx, <out>.md and <out>.mongo.json (default <out> is "metadata").
With --mongo (or --mongo-uri) the same records are also upserted into MongoDB, one document per report, keyed on "url":

    {"url", "companyName", "country", "city", "authorOrIssuer", "authorOrIssuerRole", "reportTitle", "startDate", "endDate"}

    export MONGODB_URI="mongodb+srv://user:password@cluster.example.mongodb.net"
    python extract_metadata.py pdf_folder --urls urls.txt --mongo --mongo-db reports --mongo-collection report_metadata

A local PDF is stored with its file:// address as "url". A PDF that could not be read is not written to MongoDB. One row per PDF:
company name, country, city, author or issuer, title of report, reporting period, start date, end date, notes.
Start and end dates are filled only when the report states them (see the Notes sheet for the exact rule).
A PDF that cannot be read does not stop the run: it gets status "not read" and the reason in its notes.

All the metadata code lives in this one file, in these sections (search for the number):
  1. DOWNLOADING A PDF (safe: every address is checked, redirects re-checked, size capped)
  2. FINDING THE REPORT ON THE COMPANY'S OWN WEBSITE WHEN A LINK FAILS
  3. REPORTING PERIOD, START AND END DATE (with the table of period keywords)
  4. COMPANY NAME
  5. HEAD-OFFICE LOCATION (CITY AND COUNTRY)
  6. CERTIFICATES (holder, issuer, standard, validity dates)
  7. THE REPORT ITSELF: TITLE, SCOPE, TEXT OF EACH PAGE
  8. THE SHORT RECORD: company, country, city, author or issuer, title, period, start date, end date, notes
  9. THE PIPELINE: one PDF file or one URL in, full result out
  10. SPREADSHEET, JSON, MARKDOWN, MONGODB AND THE COMMAND LINE

"""
import argparse
import calendar
import hashlib
import ipaddress
import json
import logging
import os
import posixpath
import re
import socket
import sys
import tempfile
import time
from collections import Counter, deque
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pypdf import PdfReader


# ======================================================================================================================
# 1. DOWNLOADING A PDF (safe: every address is checked, redirects re-checked, size capped)
# ======================================================================================================================
# Safe URL download + metadata taken from the URL itself.
#
# The service fetches URLs supplied by callers, so every hop is checked against SSRF:
# http(s) only, ports 80/443 only, and the host must resolve to public IP addresses.
# Set ALLOWED_HOSTS=host1,host2 to restrict downloads to specific hosts (recommended in production).
# ALLOW_PRIVATE_HOSTS=1 disables the address checks (tests / local development only).

MAX_BYTES = int(os.getenv("MAX_PDF_MB", "100")) * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT = (10, 60)  # connect, read
USER_AGENT = "certificate-extractor/1.0"
TRACKING = re.compile(r"^(utm_.*|fbclid|gclid|msclkid|mc_cid|mc_eid|ref|ref_src)$", re.I)
LANGUAGES = {"en", "de", "fr", "it", "es", "pt", "nl", "sv", "da", "fi", "pl", "cs", "ja", "zh"}


class FetchError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def _private_ok() -> bool:
    return os.getenv("ALLOW_PRIVATE_HOSTS") == "1"


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchError("Only absolute http(s) URLs are accepted.", 400)
    host = parts.hostname.lower()

    allowed = [h.strip().lower() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()]
    if allowed and not any(host == h or host.endswith("." + h) for h in allowed):
        raise FetchError(f"Host not allowed: {host}", 403)

    if _private_ok():
        return
    if parts.port not in (None, 80, 443):
        raise FetchError("Only ports 80 and 443 are allowed.", 403)

    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise FetchError(f"Host resolves to a non-public address: {host}", 403)
    try:
        literal = {str(ipaddress.ip_address(host))}
    except ValueError:
        literal = set()
    if not literal and _via_proxy(url):
        # Behind an HTTP proxy the proxy resolves names (and this machine often cannot), so a local
        # lookup would be both impossible and meaningless. The proxy's egress policy is the control here.
        return
    try:
        addresses = literal or {info[4][0] for info in socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)}
    except socket.gaierror:
        raise FetchError(f"Could not resolve host: {host}", 502)
    for address in addresses:
        if not ipaddress.ip_address(address).is_global:
            raise FetchError(f"Host resolves to a non-public address: {host}", 403)


def _via_proxy(url: str) -> bool:
    return not requests.utils.should_bypass_proxies(url, None) and bool(
        requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url))
    )


def _open(url: str, accept: str):
    """GET a URL, following redirects manually so each hop is re-checked. Returns (response, final url, redirect chain)."""
    chain = []
    decoded_colon = False
    session = requests.Session()
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        check_url(current)
        for attempt in range(3):  # a dropped connection is retried (2 s, 4 s) before giving up
            try:
                resp = session.get(current, stream=True, allow_redirects=False, timeout=TIMEOUT,
                                   headers={"User-Agent": USER_AGENT, "Accept": accept})
                break
            except requests.exceptions.ProxyError:
                raise FetchError("The network proxy refused or could not reach this host (check its egress allowlist).", 502)
            except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as error:
                if attempt == 2:
                    if isinstance(error, requests.Timeout):
                        raise FetchError("Timed out fetching the URL.", 504)
                    raise FetchError(f"Could not fetch the URL: {error.__class__.__name__}", 502)
                time.sleep(2 * (attempt + 1))
            except requests.RequestException as error:
                raise FetchError(f"Could not fetch the URL: {error.__class__.__name__}", 502)
        if resp.status_code == 400 and "%3A" in current and not decoded_colon:
            resp.close()  # some servers cannot read an encoded colon in the path (Siemens asset links); same resource, plain colon
            decoded_colon, current = True, current.replace("%3A", ":")
            continue
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            target = resp.headers.get("Location")
            resp.close()
            if not target:
                raise FetchError("Redirect without a Location header.", 502)
            chain.append(current)
            current = urljoin(current, target)
            continue
        break
    else:
        raise FetchError("Too many redirects.", 502)
    return resp, current, chain


def fetch_page(url: str, max_bytes: int = 2 * 1024 * 1024) -> tuple[str, str]:
    """Download a web page (HTML) for link discovery. Returns (html, final url)."""
    resp, current, _ = _open(url, "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5")
    with resp:
        if resp.status_code != 200:
            raise FetchError(f"The server answered HTTP {resp.status_code}.", 502)
        kind = (resp.headers.get("Content-Type") or "").lower()
        if "html" not in kind and "xml" not in kind:
            raise FetchError(f"Not a web page ({kind.split(';')[0] or 'unknown type'}).", 415)
        body = b""
        for block in resp.iter_content(64 * 1024):
            body += block
            if len(body) > max_bytes:
                break
        return body[:max_bytes].decode(resp.encoding or "utf-8", "replace"), current


def download(url: str, dest_dir: str | Path) -> tuple[Path, dict]:
    """Download a PDF, following redirects manually so each hop is re-checked."""
    resp, current, chain = _open(url, "application/pdf,*/*;q=0.5")
    with resp:
        if resp.status_code != 200:
            raise FetchError(f"The server answered HTTP {resp.status_code}.", 502)
        declared = resp.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > MAX_BYTES:
            raise FetchError(f"File is larger than {MAX_BYTES // 1024 // 1024} MB.", 413)

        path = Path(dest_dir) / "download.pdf"
        size = 0
        with open(path, "wb") as out:
            for block in resp.iter_content(64 * 1024):
                size += len(block)
                if size > MAX_BYTES:
                    raise FetchError(f"File is larger than {MAX_BYTES // 1024 // 1024} MB.", 413)
                out.write(block)
        headers = resp.headers

    with open(path, "rb") as f:
        head = f.read(65536)
    if not head.startswith(b"%PDF-"):
        kind = (headers.get("Content-Type") or "unknown content type").split(";")[0]
        title = re.search(rb"<title[^>]*>(.*?)</title>", head, re.S | re.I)
        page = f' titled "{" ".join(title.group(1).decode("utf-8", "replace").split())[:80]}"' if title else ""
        raise FetchError(f"The URL did not return a PDF (got {kind}{page}). The link may be broken or moved.", 415)

    return path, {
        "finalUrl": current,
        "redirects": chain,
        "bytes": size,
        "contentType": headers.get("Content-Type"),
        "lastModified": headers.get("Last-Modified"),
        "etag": headers.get("ETag"),
    }


def url_metadata(url: str) -> dict:
    """Facts that can be read from the URL alone (no download)."""
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if not TRACKING.match(k)]
    canonical = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(kept), ""))

    path = unquote(parts.path)  # "Group%20ESG%20Report" -> "Group ESG Report"
    segments = [s for s in path.split("/") if s]
    filename = posixpath.basename(path)
    stem = re.sub(r"\.pdf$", "", filename, flags=re.I)

    # a date stamped into the name (2024-12-17) is a publication date, not the reporting year
    stamp = re.search(r"(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?!\d)", stem)
    undated = (stem[: stamp.start()] + " " + stem[stamp.end():]) if stamp else stem
    year_match = re.search(r"(?<!\d)(20\d{2})(?!\d)", undated) or re.search(r"(?<!\d)(20\d{2})(?!\d)", path) or stamp
    language = next((s.lower() for s in reversed(segments[:-1]) if s.lower() in LANGUAGES), None)
    suffix = re.search(r"[-_]([a-z]{2})$", stem, re.I)
    if not language and suffix and suffix.group(1).lower() in LANGUAGES:
        language = suffix.group(1).lower()

    slug = re.sub(r"(?<!\d)20\d{2}(?!\d)", " ", undated)
    slug = re.sub(r"[-_]([a-z]{2})$", " ", slug, flags=re.I) if language else slug
    document_type = re.sub(r"[-_\s]+", " ", slug).strip() or None

    return {
        "url": url,
        "canonicalUrl": canonical,
        "strippedParameters": [k for k, _ in pairs if TRACKING.match(k)],
        "host": parts.hostname,
        "fileName": filename or None,
        "year": int(year_match.group(1)) if year_match else None,
        "dateInName": f"{stamp.group(1)}-{stamp.group(2)}-{stamp.group(3)}" if stamp else None,
        "language": language,
        "documentType": document_type,
    }


# ======================================================================================================================
# 2. FINDING THE REPORT ON THE COMPANY'S OWN WEBSITE WHEN A LINK FAILS
# ======================================================================================================================
# Find a report on the company's own website when the link we were given does not work.
#
# A link that fails (HTTP 403 / 404, a "page not found" page, a moved file) says nothing about whether the report exists.
# So before giving up we look where a person would: the company's site, its sustainability / ESG / publications pages.
# Candidate PDFs are scored by how well they match the original link (year, words) and each downloaded one is checked
# to really be that report before it is accepted.

MAX_PAGES = 24          # pages fetched while looking
MAX_DEPTH = 2           # links followed from the start pages
TRY_PDFS = 4            # best-scoring PDFs that are downloaded and checked
INTEREST = re.compile(r"sustainab|esg|report|publication|librar|document|download|csr|environment|climate|responsib|disclos|statement|"
                      r"investor|reporting", re.I)
DISCOVER_REPORT_WORDS = re.compile(r"sustainab|esg|environmental[\s-]*report|data[\s-]*book|integrated[\s-]*report|csr|climate", re.I)
LESS_LIKELY = re.compile(r"polic|code[\s-]of|supplier|fact[\s-]?sheet|presentation|brochure|press|summary|assurance|gri[\s-]content|"
                         r"tcfd|index|questionnaire|slides|infographic|poster|flyer", re.I)
STOP = {"pdf", "web", "final", "fnl", "def", "www", "com", "assets", "media", "files", "file", "docs", "download", "interactive",
        "uuid", "asset", "the", "and", "en", "for", "of", "content", "dam", "upload", "uploads", "wp"}



class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []
        elif tag in ("link", "iframe", "embed", "object"):
            href = dict(attrs).get("href") or dict(attrs).get("src") or dict(attrs).get("data")
            if href:
                self.links.append((href, ""))

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def extract_links(html: str, base: str) -> list[tuple[str, str]]:
    parser = _Links()
    try:
        parser.feed(html)
    except Exception:
        pass
    out = []
    for href, text in parser.links:
        href = href.strip()
        if href and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
            out.append((urljoin(base, href).split("#")[0], text))
    return out


def registrable_domain(host: str) -> str:
    labels = host.lower().split(".")
    if len(labels) <= 2 or re.fullmatch(r"[\d.]+", host):
        return host.lower()
    return ".".join(labels[-3:] if labels[-2] in SECOND_LEVEL and len(labels[-1]) == 2 else labels[-2:])


def start_pages(url: str) -> list[str]:
    parts = urlsplit(url)
    host = parts.hostname or ""
    domain = registrable_domain(host)
    hosts = [host]
    if domain != host or not re.fullmatch(r"[\d.]+", host):
        hosts += [f"www.{domain}", domain, f"corporate.{domain}"]
    seen = []
    for h in hosts:
        page = f"{parts.scheme}://{h}{':' + str(parts.port) if parts.port and h == host else ''}/"
        if page not in seen:
            seen.append(page)
    return seen


def hint_from(url: str) -> dict:
    path = unquote(urlsplit(url).path)
    stem = re.sub(r"\.pdf$", "", path.rsplit("/", 1)[-1], flags=re.I)
    year = re.search(r"(?<!\d)(20\d\d)(?!\d)", stem) or re.search(r"(?<!\d)(20\d\d)(?!\d)", path)
    tokens = {t for t in re.split(r"[^a-z0-9]+", stem.lower()) if len(t) > 2 and not t.isdigit() and t not in STOP}
    return {"year": int(year.group(1)) if year else None, "tokens": tokens}


def score_link(link: str, text: str, hint: dict) -> int:
    low = unquote(f"{link} {text}").lower()
    score = 0
    if hint["year"]:
        years = set(re.findall(r"(?<!\d)(20\d\d)(?!\d)", low))
        if str(hint["year"]) in years:
            score += 6
        elif years:
            score -= 6  # a different year's report
    score += 2 * sum(1 for t in hint["tokens"] if t in low)
    if DISCOVER_REPORT_WORDS.search(low):
        score += 3
    if LESS_LIKELY.search(low):
        score -= 3
    if ".pdf" in low:
        score += 1
    return score


def is_pdf_link(link: str) -> bool:
    path = urlsplit(link).path.lower()
    return path.endswith(".pdf") or ".pdf?" in link.lower() or "/asset.pdf" in path


def crawl(url: str, get_page=fetch_page) -> dict:
    """Crawl the company's site: {"candidates": [(score, pdf url, link text)] best first, "fetched": pages read, "blocked": pages refused}."""
    hint = hint_from(url)
    site = registrable_domain(urlsplit(url).hostname or "")
    queue = deque((p, 0) for p in start_pages(url))
    seen, pdfs, fetched, blocked = set(), {}, 0, 0
    while queue and fetched < MAX_PAGES:
        page, depth = queue.popleft()
        if page in seen:
            continue
        seen.add(page)
        try:
            html, final = get_page(page)
        except FetchError as error:
            blocked += "HTTP 403" in str(error) or "HTTP 401" in str(error)
            continue
        fetched += 1
        for link, text in extract_links(html, final):
            if is_pdf_link(link):
                score = score_link(link, text, hint)
                if score > pdfs.get(link, (-99, ""))[0]:
                    pdfs[link] = (score, text)
            elif depth < MAX_DEPTH and registrable_domain(urlsplit(link).hostname or "") == site and INTEREST.search(f"{link} {text}"):
                if link not in seen and not re.search(r"\.(jpe?g|png|gif|svg|zip|xlsx?|docx?|pptx?|mp4)(\?|$)", link, re.I):
                    # pages whose address or wording is about sustainability are looked at first
                    (queue.appendleft if DISCOVER_REPORT_WORDS.search(f"{link} {text}") else queue.append)((link, depth + 1))
    ranked = sorted(((s, u, t) for u, (s, t) in pdfs.items()), key=lambda r: -r[0])
    minimum = 6 if hint["year"] else 3
    return {"candidates": [r for r in ranked if r[0] >= minimum], "fetched": fetched, "blocked": blocked}


def find_candidates(url: str, get_page=fetch_page) -> list[tuple[int, str, str]]:
    return crawl(url, get_page)["candidates"]


def looks_like_the_report(pdf_path: Path, hint: dict) -> bool:
    """The downloaded PDF must be a sustainability / ESG document of the year we were looking for."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(pdf_path)
        opening = " ".join((reader.pages[i].extract_text() or "") for i in range(min(3, len(reader.pages))))
    except Exception:
        return False
    if not DISCOVER_REPORT_WORDS.search(opening):
        return False
    return not hint["year"] or str(hint["year"]) in opening or str(hint["year"] + 1) in opening or str(hint["year"] - 1) in opening


def discover_report(url: str, dest_dir: str | Path, get_page=fetch_page, fetch_pdf=download) -> tuple[Path, dict, str]:
    """Return (pdf path, fetch info, official url) for the report, or raise FetchError saying exactly what happened."""
    found = crawl(url, get_page)
    candidates = found["candidates"]
    if not candidates and found["fetched"] == 0 and found["blocked"]:
        raise FetchError("The company's website refuses automated access (HTTP 403 on its own pages), so the report could not be located "
                         "automatically. That does not mean the report is unavailable: find it on the company's publications page in a browser "
                         "and run the extractor on the downloaded PDF.", 403)
    if not candidates:
        raise FetchError("The link does not work and no matching report was found on the company's website.", 404)
    hint = hint_from(url)
    blocked = None
    for score, link, text in candidates[:TRY_PDFS]:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                path, info = fetch_pdf(link, tmp)
            except FetchError as error:
                if "HTTP 403" in str(error) or "HTTP 401" in str(error):
                    blocked = blocked or link
                continue
            if looks_like_the_report(path, hint):
                final = Path(dest_dir) / "found.pdf"
                final.write_bytes(path.read_bytes())
                return final, info, link
    if blocked:
        raise FetchError(f"The report is on the company's website ({blocked}) but that server refuses automated downloads "
                         f"(HTTP 403); download it in a browser and run the extractor on the file.", 403)
    raise FetchError("The link does not work, and the PDFs found on the company's website did not match the report.", 404)


# ======================================================================================================================
# 3. REPORTING PERIOD, START AND END DATE (with the table of period keywords)
# ======================================================================================================================
# The reporting period, exactly as the report states it (and its start and end dates when it gives them).
#
# Every candidate found in the text is scored on how clearly it is about the report itself ("This report covers ...",
# "Reporting period: ...") and on how well it fits the report's own year; the best one wins. Candidates that are
# about something else (a survey, a subsidiary's 15-month year, a 2030 target) are rejected.

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
_M = "|".join(m.capitalize() for m in MONTHS)
_ORD = r"(?:\s?(?:st|nd|rd|th))?"
_DAY_MONTH = rf"(?:\d{{1,2}}{_ORD}\s+(?:{_M})|(?:{_M})\s+\d{{1,2}}{_ORD})"
_NUMERIC = r"(?:\d{1,2}\.\d{1,2}\.\d{4}|\d{4}-\d{2}-\d{2})"
_FULL = rf"(?:{_DAY_MONTH},?\s+\d{{4}}|{_NUMERIC})"
_SEP = r"\s*,?\s*(?:-|–|—|(?:up\s+)?to(?:\s+and\s+including)?|until|through(?:\s+and\s+(?:as\s+of|including))?)\s*"
_MONTH_YEAR = rf"(?:{_M})\s+\d{{4}}"

RANGE = re.compile(rf"(?P<a>{_FULL}|{_DAY_MONTH}){_SEP}(?P<b>{_FULL})", re.I)
MONTH_RANGE = re.compile(rf"(?P<a>{_MONTH_YEAR}){_SEP}(?P<b>{_MONTH_YEAR})", re.I)
YEAR_TO = re.compile(rf"\b(?P<u>year|period)\s+(?:to|ended|ending)\s+(?:on\s+)?(?P<b>{_FULL})", re.I)
CALENDAR = re.compile(
    r"calendar\s+year\s+(?P<y1>20\d\d)\b|\b(?P<y2>20\d\d)\s+calendar\s+year|"
    r"\byear\s+(?P<y3>20\d\d)\W{1,8}(?:which\s+)?(?:coincides|corresponds)\s+(?:with\s+)?the\s+calendar\s+year",
    re.I,
)
YEAR_LABEL = re.compile(
    r"\b(?:(?:financial|fiscal)\s+year\s+(?P<a>20\d\d)|FY\s?(?P<b>\d{2,4})|(?P<c>20\d\d)\s+(?:financial|fiscal)\s+year|"
    r"reporting\s+year\s+(?:to\s+which[^.]{0,80}?\s+(?:refer|relate)s?\s+is\s+)?(?P<d>20\d\d)|(?P<e>20\d\d)\s+reporting\s+year)\b",
    re.I,
)
# the sentence is about the report itself, not about some other figure
SELF = re.compile(
    r"\b(?:this|the|our)\s+(?:[\w&-]+\s+){0,3}(?:report|statement|document|databook|data\s?book|index|publication)\b|"
    r"\breport(?:ing)?\s+(?:period|year|scope|boundary)|\bperiod\s+covered|\bscope\s+of\s+(?:this|the)|\ball\s+information\b|"
    r"\bkey\s+figures\b|\binformation\s+and\s+data\b|\bcovering\s+the\s+same\s+period|\bthe\s+report\b|\bsustainability\s+information\b",
    re.I,
)
COVER = re.compile(r"\bperiod\b|\bcover|\bencompass|\bapplies\s+to|\bpertain|\brefer(?:s)?\s+to|\bbased\s+on\b|\breported\b", re.I)
OTHER = re.compile(
    r"baseline|target|compar|previous|prior\b|restat|forecast|expected|will\b|\bplan|outlook|ambition|by\s+20\d\d|since\s+\d|"
    r"survey|insurance|results\s+cover|joint\s+venture",
    re.I,
)
# a full dated range says more than a calendar year, which says more than whole months or an end date alone, whatever the keywords around it
KIND_BONUS = {"range": 6, "calendar": 4, "months": 2, "year_to": 2, "label": 0}

# The words reports use to point at the period they cover, what each one indicates, and how strongly it says "this sentence
# states the reporting period" (a date range in a sentence with a weight of 5 or more is accepted without any other sign).
PERIOD_KEYWORDS = [
    (r"reporting\s+period", "period covered by the report", 6),
    (r"reported\s+period", "period covered", 6),
    (r"period\s+covered", "reporting timeframe", 6),
    (r"reporting\s+cycle", "reporting timeframe", 5),
    (r"reporting\s+year", "year being reported", 5),
    (r"year\s+under\s+review", "year being reported", 5),
    (r"financial\s+reporting\s+period", "financial period covered", 6),
    (r"sustainability\s+reporting\s+period", "period covered by sustainability disclosures", 6),
    (r"annual\s+reporting\s+period", "annual reporting timeframe", 5),
    (r"for\s+the\s+year\s+ended", "reporting year ending on the stated date", 5),
    (r"for\s+the\s+period\s+ended", "reporting period ending on the stated date", 5),
    (r"reporting\s+scope|report\s+scope|scope\s+of\s+(?:this\s+|the\s+)?report(?:ing)?", "may identify the period covered", 4),
    (r"financial\s+year", "the company's financial reporting year", 3),
    (r"fiscal\s+year", "the company's financial reporting year", 3),
    (r"calendar\s+year", "January to December", 3),
]
_KEYWORDS = [(re.compile(p, re.I), meaning, weight) for p, meaning, weight in PERIOD_KEYWORDS]
# "Reporting year: 2024", "Year under review 2024": a year given right after a period keyword (not the start of a range)
KEYWORD_YEAR = re.compile(
    r"\b(?:reporting\s+(?:period|year|cycle)|reported\s+period|year\s+under\s+review|annual\s+reporting\s+period|"
    r"financial\s+reporting\s+period|sustainability\s+reporting\s+period)\W{1,12}(?P<y>20\d\d)\b(?!\s*(?:-|\u2013|\u2014|/|to)\s*\d)",
    re.I,
)


def keyword_weight(sentence: str, skip_ended: bool = False) -> tuple[int, str | None]:
    """The strongest period keyword in the sentence and what it indicates (skip_ended leaves out "for the year/period ended",
    which for an end-date phrase is the pattern itself and must not be counted twice)."""
    hits = [(weight, meaning) for rx, meaning, weight in _KEYWORDS if rx.search(sentence) and not (skip_ended and "ended" in rx.pattern)]
    return max(hits, default=(0, None))


def unbreak(text: str) -> str:
    """Rejoin words split across lines by hyphenation ("De - cember" -> "December")."""
    return re.sub(r"(?<=[A-Za-z]) - (?=[a-z])", "", " ".join(text.split()))


def _parse(token: str, year: int | None = None) -> date | None:
    token = re.sub(r"\s+", " ", token.strip())
    if m := re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", token):
        d, mo, y = int(m[1]), int(m[2]), int(m[3])
    elif m := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", token):
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
    else:
        m = re.search(rf"(?:(?P<d1>\d{{1,2}}){_ORD}\s+(?P<m1>{_M})|(?P<m2>{_M})\s+(?P<d2>\d{{1,2}}){_ORD})(?:,?\s+(?P<y>\d{{4}}))?", token, re.I)
        if not m:
            return None
        d = int(m["d1"] or m["d2"])
        mo = MONTHS.index((m["m1"] or m["m2"]).lower()) + 1
        y = int(m["y"]) if m["y"] else year
    try:
        return date(y, mo, d) if y else None
    except ValueError:
        return None


def _month_start(token: str) -> date | None:
    m = re.fullmatch(rf"({_M})\s+(\d{{4}})", token.strip(), re.I)
    return date(int(m[2]), MONTHS.index(m[1].lower()) + 1, 1) if m else None


def _month_end(token: str) -> date | None:
    first = _month_start(token)
    return first.replace(day=calendar.monthrange(first.year, first.month)[1]) if first else None


def _year_before(end: date) -> date:
    try:
        return end.replace(year=end.year - 1) + (date(2000, 1, 2) - date(2000, 1, 1))
    except ValueError:  # 29 February
        return date(end.year - 1, 2, 28) + (date(2000, 1, 2) - date(2000, 1, 1))


def _sentence(hay: str, span: tuple[int, int]) -> tuple[str, int, int]:
    """The sentence holding the candidate, and the candidate's position inside it."""
    lo = max(0, span[0] - 300)
    breaks = list(re.finditer(r"[.!?;]\s+(?=[A-Z(\[\u2022\d])", hay[lo: span[0]]))
    start = lo + breaks[-1].end() if breaks else lo
    after = hay[span[1]: span[1] + 250]
    stop = re.search(r"[.!?]\s+(?=[A-Z(\[\u2022])", after)
    end = span[1] + (stop.start() + 1 if stop else len(after))
    return hay[start:end], span[0] - start, span[1] - start


def _candidates(text: str, from_statement: bool) -> list[dict]:
    found = []
    for m in RANGE.finditer(text):
        end = _parse(m["b"])
        start = _parse(m["a"], end.year if end else None)
        if not (start and end):
            continue
        if start > end:
            if re.search(r"\d{4}|\d\.\d", m["a"]):
                continue  # both years are written and the start is after the end: a typo in the report, not a period
            start = start.replace(year=start.year - 1)  # "1 July to 30 June 2025"
        if 250 <= (end - start).days <= 400:
            found.append({"kind": "range", "start": start, "end": end, "text": " ".join(m.group(0).split()), "pos": m.start(), "span": m.span()})
    for m in MONTH_RANGE.finditer(text):
        start, end = _month_start(m["a"]), _month_end(m["b"])
        if start and end and 330 <= (end - start).days <= 400:
            found.append({"kind": "months", "start": start, "end": end, "text": " ".join(m.group(0).split()), "pos": m.start(), "span": m.span()})
    for m in YEAR_TO.finditer(text):
        end = _parse(m["b"])
        if end:
            found.append({"kind": "year_to", "start": _year_before(end), "end": end, "text": " ".join(m.group(0).split()), "pos": m.start(),
                          "span": m.span(), "unit": m["u"].lower()})
    for m in CALENDAR.finditer(text):
        year = int(next(g for g in (m["y1"], m["y2"], m["y3"]) if g))
        found.append({"kind": "calendar", "start": date(year, 1, 1), "end": date(year, 12, 31), "text": f"calendar year {year}",
                      "pos": m.start(), "span": m.span(), "year": year})
    for m in YEAR_LABEL.finditer(text):
        year = int(next(g for g in (m["a"], m["b"], m["c"], m["d"], m["e"]) if g))
        year += 2000 if year < 100 else 0
        found.append({"kind": "label", "start": None, "end": None, "text": " ".join(m.group(0).split()), "pos": m.start(), "span": m.span(), "year": year})
    for m in KEYWORD_YEAR.finditer(text):
        found.append({"kind": "label", "start": None, "end": None, "text": " ".join(m.group(0).split()), "pos": m.start(), "span": m.span(),
                      "year": int(m["y"])})
    for c in found:
        c["from_statement"] = from_statement
    return found


def find_period(texts: list[str], scope_statement: str | None, reporting_year: int | None = None, debug: bool = False,
                derive_start: bool = False):
    """The reporting period as the report states it.

    Dates are returned only when the report gives them: a full range, whole months ("April 2022 to March 2023" is read as
    1 April 2022 to 31 March 2023), or a named calendar year (January to December by definition). A year label such as
    "FY2024" gives no dates. A report that states only a year end ("year ended 31 December 2023") gives an end date and no start
    date, unless derive_start is set, in which case the start is taken to be the day after one year earlier (an assumption)."""
    full = unbreak("\n".join(texts))
    nothing = {"periodText": None, "startDate": None, "endDate": None, "basis": "not stated in the report", "text": None}

    def fits(year: int | None) -> bool:  # the year read from the cover can be the publication year, so allow one either side
        return reporting_year is None or (year is not None and abs(year - reporting_year) <= 1)

    pool = []
    if scope_statement:
        pool += _candidates(unbreak(scope_statement), True)
    pool += [dict(c, hay=full) for c in _candidates(full, False)]
    scored = []
    for c in pool:
        hay = c.get("hay") or unbreak(scope_statement or "")
        ctx, rel_start, rel_end = _sentence(hay, c["span"])
        near = ctx[max(0, rel_start - 110): rel_end + 60]  # negative words only count close to the dates
        year = c.get("year") or (c["end"].year if c["end"] else None)
        if not fits(year):
            continue
        selfref = bool(SELF.search(ctx))
        kw, indicates = keyword_weight(ctx)
        if c["kind"] != "label" and not (selfref or c["from_statement"] or kw >= 5):
            continue  # a date range that is not about the report (a survey, a subsidiary, a footnote)
        rank_kw = keyword_weight(ctx, skip_ended=c["kind"] == "year_to")[0]  # the keyword helps decide; it does not outweigh the kind of period
        score = KIND_BONUS[c["kind"]] + (6 if selfref else 0) + (3 if c["from_statement"] else 0) + (2 if COVER.search(ctx) else 0) + min(rank_kw, 3)
        score -= 4 if OTHER.search(near) else 0
        if reporting_year is not None and year == reporting_year:
            score += 2
        scored.append((score, -c["pos"], c))
    if debug:
        return sorted([(s, c["kind"], c["text"][:50]) for s, _, c in scored], key=lambda x: -x[0])
    if not scored:
        return nothing
    real = [s for s in scored if s[2]["kind"] != "label"]  # a year label ("FY2024") is only a fallback when no real period is stated
    best = max(real or scored, key=lambda s: (s[0], s[1]))[2]
    if best["kind"] == "year_to" and not (derive_start and best.get("unit") == "year"):  # a "period ended" has no known length
        return {"periodText": best["text"], "startDate": None, "endDate": best["end"].isoformat(),
                "basis": "only the end date is stated", "text": best["text"]}
    if best["kind"] == "label":
        # several year labels may appear: take the year the report is about, then the most frequent one
        labels = [c for _, _, c in scored if c["kind"] == "label"]
        years = [c["year"] for c in labels]
        pick = max(labels, key=lambda c: ((c["year"] == reporting_year), years.count(c["year"]), -c["pos"]))
        return {**nothing, "periodText": pick["text"]}
    basis = {"range": "stated", "months": "stated (whole months)", "calendar": "stated (calendar year)",
             "year_to": "end date stated; start derived as the first day of that 12-month year (assumption)"}[best["kind"]]
    return {"periodText": best["text"], "startDate": best["start"].isoformat(),
            "endDate": best["end"].isoformat(), "basis": basis, "text": best["text"]}


def year_only_period(texts: list[str], reporting_year: int | None, url: str | None = None) -> dict | None:
    """A report that states no dated period can still be plainly "the 2024 report": the year is on its cover (reporting_year),
    often in its file name, and recurs through the text and its chart and table titles. Then the reporting period is that year.
    Only the year is given: no start or end date is made up from it. Returns None when the evidence is thin or the years disagree."""
    if not reporting_year:
        return None
    full = unbreak("\n".join(texts))
    counts = Counter(int(y) for y in re.findall(r"(?<![\d.,/-])(20[0-3]\d)(?!\d|[.,]\d)", full))
    mentions = counts[reporting_year]
    rivals = max((n for y, n in counts.items() if y != reporting_year), default=0)
    in_file_name = bool(url) and hint_from(url)["year"] == reporting_year
    # the year must be at least as frequent as any other year (a 2024 report also mentions 2023 for comparison), and either
    # recur a lot or be in the file name as well
    if mentions >= rivals and (mentions >= 5 or (in_file_name and mentions >= 3)):
        where = "in the title" + (", in the file name" if in_file_name else "") + f" and mentioned {mentions} times"
        return {"periodText": str(reporting_year), "startDate": None, "endDate": None, "basis": "reporting year only",
                "text": f"{reporting_year}: {where}"}
    return None


def report_dates(texts: list[str], scope_statement: str | None, reporting_year: int | None = None, derive_start: bool = False) -> dict:
    period = find_period(texts, scope_statement, reporting_year, derive_start=derive_start)
    return {k: period[k] for k in ("startDate", "endDate", "basis", "text")}


# ======================================================================================================================
# 4. COMPANY NAME
# ======================================================================================================================
# Work out which company a report belongs to, from its URL, file name and text.
#
# Evidence is cross-checked: the domain gives a reliable but run-together label ("fonderieariotti"), the text gives
# properly spelled names ("Fonderie Ariotti", "Castings PLC"), and agreement between them is what makes a name confident.

LEGAL_FORMS = (
    r"plc|PLC|P\.L\.C\.|Ltd\.?|Limited|Inc\.?|Corp\.?|Corporation|LLC|GmbH(?: & Co\. KG)?|AG|SE|S\.p\.A\.?|SpA|"
    r"S\.r\.l\.?|Srl|S\.A\.?|N\.V\.|NV|B\.V\.|AB|ASA|Oyj|A/S|KG|Co\.|Company"
)
LEGAL_NAME = re.compile(r"((?:[A-Z][\w&.'’-]*,?\s){1,5}?)(" + LEGAL_FORMS + r")(?=[\s,.;:)]|$)")
WORD = re.compile(r"[A-Z][\w&'’-]*")
GENERIC_SUBDOMAINS = {"global", "en", "us", "uk", "eu", "corporate", "about", "group", "investors", "investor", "ir", "cdn", "assets",
                      "files", "media", "esg", "report", "reports", "sustainability", "annualreport2024", "annualreport", "static", "docs"}
SECOND_LEVEL = {"co", "com", "org", "net", "plc", "ltd", "ac", "gov", "edu"}
FILENAME_REPORT_WORDS = {"annual", "sustainability", "esg", "report", "reports", "integrated", "csr", "climate", "impact",
                "statement", "year", "review", "interactive", "web", "final", "doc", "document", "file", "pdf"}
LEGAL_CASE = {"plc": "PLC", "gmbh": "GmbH", "ag": "AG", "ltd": "Ltd", "inc": "Inc", "llc": "LLC", "spa": "S.p.A.",
              "srl": "S.r.l.", "nv": "N.V.", "bv": "B.V.", "se": "SE", "ab": "AB", "asa": "ASA", "sa": "S.A."}
GENERIC_NAME_WORDS = {"group", "company", "corporate", "global", "the", "our", "annual", "esg"}
FIRST_PAGES = 5
RUN = re.compile(r"[A-Z][\w&'’-]*(?:\s+(?:[A-Z][\w&'’-]*|&))*")
EDGE_WORDS = {"the", "our", "we", "in", "at", "for", "and", "of", "a", "an", "this", "that", "these", "with", "by", "on", "to",
              "as", "from", "page", "see", "all", "it", "its", "their", "is", "are", "was", "were", "&", "or", "per"}
GENERIC_WORDS = set((
    "sustainability report reports annual esg statement board message chapter table contents index environmental social governance "
    "performance health safety climate energy emissions carbon waste water materiality stakeholders stakeholder employees diversity "
    "human rights ethics code conduct policy policies management strategy strategic risk risks data key figures total europe european "
    "asia america africa united states north south east west kingdom january february march april may june july august september "
    "october november december monday tuesday wednesday thursday friday saturday sunday scope topic standard standards disclosure "
    "disclosures gri esrs csrd tcfd sasb issb cdp taxonomy product products customers suppliers supplier community communities "
    "introduction foreword overview about appendix glossary references assurance independent limited audit auditor corporate "
    "social responsibility csr impact goals targets objectives progress results year years division divisions segment segments "
    "business unit units subsidiary subsidiaries parent").split())
ORG_WORDS = set((
    "group foundry foundries fonderie fonderia giesserei gießerei castings casting industries industrie holding holdings company "
    "corporation corp technologies technology automotive metals steel engineering manufacturing systems solutions products "
    "international enterprises partners works plc ltd limited gmbh ag inc llc spa sa nv bv ab asa oyj aluminum aluminium chemicals "
    "motors electric materials resources mining minerals paper cement plastics tools bearings forgings").split())


ABBREVIATIONS = {"wm", "st", "co", "inc", "corp", "ltd", "mr", "dr", "no", "bros", "intl"}
AUDITORS = re.compile(
    r"pricewaterhouse|\bpwc\b|kpmg|deloitte|ernst|\bey\b|\bbdo\b|grant thornton|\btrc\b|\bsgs\b|bureau veritas|t[üu]v|\bdnv\b|lloyd|"
    r"intertek|sustainalytics|ecovadis|mazars|baker tilly|\brsm\b|crowe|\berm\b|moody|\bdekra\b|\bbsi\b",
    re.I,
)
STARTERS = EDGE_WORDS | {"since", "during", "while", "when", "after", "before", "today", "here", "however", "also", "but", "thanks",
                         "through", "across", "within", "about", "moreover", "furthermore", "additionally", "therefore", "overall",
                         "further", "last", "next", "each", "every", "both", "some", "many", "most", "other", "new", "more"}
SUBJECT_VERBS = (r"(?:is|are|was|were|has|have|had|operates|employs|reported|produces|manufactures|moved|serves|supplies|aims|"
                 r"continues|expects|believes|remains|offers|provides|develops|became|joined|achieved|invested|launched|committed)")


def _plausible(short: str) -> bool:
    """Rule out table codes ("AA"), abbreviations ("WFI"), headings, auditors and sentence openers."""
    words = short.split()
    low = [w.lower() for w in words]
    if not words or AUDITORS.search(short) or low[0] in STARTERS or any(w in GENERIC_WORDS for w in low):
        return False
    if any(len(w) <= 2 and w.isupper() for w in words):
        return False
    if len(words) == 1 and (low[0] in GENERIC_WORDS or low[0] in {"services", "solutions", "systems", "group", "holding", "holdings",
                                                                   "company", "corporation", "international", "industries", "technologies", "products"}):
        return False  # "Services A/S": a generic word is not a name
    return not (len(words) == 1 and words[0].isupper() and len(words[0]) <= 4)


def _subject_names(flat: list[str]) -> Counter:
    """Capitalised phrases that are the subject of a sentence: "BORG Automotive Group reported ...", "X is headquartered ...".
    Headings and topics rarely do that, so this separates a company from section titles like "Supply Chain"."""
    found, surface = Counter(), {}
    for text in flat:
        for m in RUN.finditer(text):
            if not re.match(r"(?:[’']s)?\s+" + SUBJECT_VERBS + r"\b", text[m.end(): m.end() + 40]):
                continue
            tokens = [re.sub(r"[’']s$", "", t) for t in m.group(0).split()]
            for i in range(max(0, len(tokens) - 4), len(tokens)):  # the name is the tail of the capitalised run
                window = tokens[i:]
                if len(window) >= 2 and _plausible(" ".join(window)):
                    key = " ".join(w.lower() for w in window)
                    found[key] += 1
                    surface.setdefault(key, Counter())[" ".join(window)] += 1
    return Counter({surface[k].most_common(1)[0][0]: v for k, v in found.items()})


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def host_label(url: str | None) -> str | None:
    """'www.fonderieariotti.com' -> 'fonderieariotti'; 'castings.plc.uk' -> 'castings'."""
    host = (urlsplit(url or "").hostname or "").lower()
    labels = [l for l in host.split(".") if l and l != "www"]
    while len(labels) > 1 and labels[0] in GENERIC_SUBDOMAINS:
        labels = labels[1:]
    if len(labels) == 1:  # a brand domain such as "global.toyota": the single label left is the name
        return _key(labels[0])
    if len(labels) >= 2:
        labels = labels[:-1]  # top-level domain
        if len(labels) >= 2 and labels[-1] in SECOND_LEVEL:
            labels = labels[:-1]
    return _key(labels[-1]) if labels else None  # letters and digits only: "borgautomotive-group" -> "borgautomotivegroup"


def _file_name_candidate(url: str | None) -> str | None:
    stem = re.sub(r"\.pdf$", "", unquote(urlsplit(url or "").path.rsplit("/", 1)[-1]), flags=re.I)
    leading = []
    for token in re.split(r"[-_\s]+", stem):
        if token.lower() in FILENAME_REPORT_WORDS or re.fullmatch(r"20\d\d", token):
            break
        leading.append(token)
    leading = [t for t in leading if t.isalpha() and len(t) >= 2]
    if not leading or len(leading) != len(re.split(r"[-_\s]+", stem)[: len(leading)]):
        return None
    if all(t.lower() in GENERIC_NAME_WORDS for t in leading):
        return None
    return " ".join(LEGAL_CASE.get(t.lower(), t.capitalize()) for t in leading)


def _strip_legal(name: str) -> str:
    return re.sub(r"\s+(?:" + LEGAL_FORMS + r")$", "", name).strip()


def _label_mentions(tokens: list[str], label: str) -> Counter:
    """Capitalised word runs whose letters spell the domain label, e.g. 'Fonderie Ariotti' for 'fonderieariotti'."""
    found = Counter()
    keys = [_key(t) for t in tokens]
    for i in range(len(tokens)):
        built = ""
        for j in range(i, min(i + 4, len(tokens))):
            built += keys[j]
            if built == label:
                found[" ".join(tokens[i : j + 1])] += 1
            if len(built) >= len(label):
                break
    return found


def detect_company(url: str | None, texts: list[str]) -> dict:
    label = host_label(url)
    flat = [" ".join(t.split()) for t in texts]

    legal, legal_raw = Counter(), Counter()
    for page, text in enumerate(flat):
        weight = 3 if page < FIRST_PAGES else 1
        for m in LEGAL_NAME.finditer(text):
            words = m.group(1).replace(",", "").split()
            for i in range(len(words) - 1, -1, -1):  # a word ending a sentence ("Switzerland.") cannot belong to the name after it
                if words[i].endswith(".") and len(words[i]) > 3 and words[i].rstrip(".").lower() not in ABBREVIATIONS:
                    words = words[i + 1:]
                    break
            if len(words) > 2 and words[0] in words[1:]:
                words = words[len(words) - 1 - words[::-1].index(words[0]):]
            while words and words[0] in {"The", "Our", "At", "By", "For", "With"}:
                words = words[1:]
            if words and _plausible(" ".join(words)):
                form = m.group(2).rstrip(".")
                dotted = "." in form  # N.V., S.p.A.: the closing period belongs to the abbreviation
                name = " ".join(words) + " " + (form + "." if form.lower() in {"inc", "corp", "co"} or dotted else form)
                legal[name] += weight
                legal_raw[name] += 1

    all_text = " ".join(flat)
    tokens = WORD.findall(all_text)
    spelled = _label_mentions(tokens, label) if label else Counter()
    subjects = _subject_names(flat)
    from_file = _file_name_candidate(url)

    def mentions_of(name: str) -> int:
        return len(re.findall(r"(?<!\w)" + re.escape(name) + r"(?!\w)", all_text, re.I))

    candidates = []
    for name, score in legal.items():
        short = _strip_legal(name)
        agrees = bool(label) and (_key(short).startswith(label) or label.startswith(_key(short)) and len(_key(short)) >= 4)
        # the parent is the entity the report talks about: its short name recurs far more often than a subsidiary's
        subject_hits = next((n for s, n in subjects.items() if _key(s) == _key(short)), 0)
        formal = 100 if legal_raw[name] >= 3 else 0  # stated formally several times: that is the entity, not a division
        rank = 3 * score + min(mentions_of(short), 100) + 5 * subject_hits + formal + (1000 if agrees else 0)
        candidates.append({"name": name, "shortName": short, "source": "content" + ("+url" if agrees else ""),
                           "mentions": score, "_rank": rank})
    for name, count in subjects.items():
        # a phrase that is only ever a sentence subject needs to look like an organisation ("... Group", "... Foundry") or recur often
        looks_like_org = any(w.lower() in ORG_WORDS for w in name.split())
        if count >= 2 and not any(_key(c["shortName"]) == _key(name) for c in candidates):
            weak = 0 if (count >= 5 or looks_like_org) else -100  # recurring phrases that do not look like an organisation rank last
            agrees = bool(label) and _key(name).startswith(label)
            candidates.append({"name": name, "shortName": name, "source": "content" + ("+url" if agrees else ""),
                               "mentions": count, "_rank": 5 * count + weak + (1000 if agrees else 0)})
    for name, count in spelled.items():
        if not any(_key(c["shortName"]) == _key(name) for c in candidates):
            candidates.append({"name": name, "shortName": name, "source": "content+url", "mentions": count,
                               "_rank": 500 + count})
    if from_file:
        candidates.append({"name": from_file, "shortName": _strip_legal(from_file), "source": "file name",
                           "mentions": None, "_rank": 50})
    if label:
        candidates.append({"name": label.capitalize(), "shortName": label.capitalize(), "source": "url",
                           "mentions": None, "_rank": 10})

    if label:  # the exact name the domain spells beats a longer, unsuffixed name that merely starts with it ("Baettr" vs "Baettr Tianjin")
        exact = [x for x in candidates if _key(x["shortName"]) == label and x["source"].endswith("+url") and x["name"] == x["shortName"]]
        if exact:
            for x in candidates:
                if x["name"] == x["shortName"] and _key(x["name"]).startswith(label) and _key(x["name"]) != label:
                    x["_rank"] -= 900
    for abbr in [x for x in candidates if x["name"].isupper() and 2 <= len(x["name"]) <= 5 and " " not in x["name"]]:
        for full in candidates:
            words = full["name"].split()
            initials = "".join(w[0].upper() for w in words if w[0].isalpha())
            without_form = "".join(w[0].upper() for w in _strip_legal(full["name"]).split() if w[0].isalpha())
            if full is not abbr and abbr["name"] in (initials, without_form) and full["mentions"]:
                full["_rank"] = max(full["_rank"], abbr["_rank"] + 1)  # "Commercial Metals Company" is what "CMC" stands for
                full["source"] = "content+url" if "+url" in abbr["source"] else full["source"]
                break

    if not candidates:
        return {"name": None, "shortName": None, "source": None, "confidence": None, "candidates": []}
    candidates.sort(key=lambda c: -c["_rank"])
    seen, unique = set(), []
    for c in candidates:  # keep the best-evidenced entry for each name
        if _key(c["name"]) not in seen:
            seen.add(_key(c["name"]))
            unique.append(c)
    candidates = unique
    best = candidates[0]
    if best["source"] == "content" and best["mentions"] and best["name"] == best["shortName"]:
        legal_match = next((x for x in candidates if x is not best and x["shortName"] != x["name"]
                            and _key(x["shortName"]) == _key(best["name"])), None)
        if legal_match:
            best = {**best, "name": legal_match["name"]}
    confidence = "high" if "+url" in best["source"] else (
        "medium" if best["source"] == "content" and (best["mentions"] or 0) >= 3 else "low")
    return {
        "name": best["name"], "shortName": best["shortName"], "source": best["source"], "confidence": confidence,
        "candidates": [{k: v for k, v in c.items() if not k.startswith("_")} for c in candidates[:5]],
    }


# ======================================================================================================================
# 5. HEAD-OFFICE LOCATION (CITY AND COUNTRY)
# ======================================================================================================================
# Where the company is based (country and city), from address blocks and 'headquartered in ...' sentences.

COUNTRIES = {
    "United Kingdom": ["United Kingdom", "UK", "U.K.", "Great Britain", "England", "Scotland", "Wales"],
    "United States": ["United States of America", "United States", "USA", "U.S.A.", "U.S."],
    "Germany": ["Germany", "Deutschland"], "Switzerland": ["Switzerland", "Schweiz", "Suisse", "Svizzera"],
    "Italy": ["Italy", "Italia"], "France": ["France"], "Spain": ["Spain", "España"], "Portugal": ["Portugal"],
    "Netherlands": ["Netherlands", "The Netherlands", "Nederland"], "Belgium": ["Belgium", "België"],
    "Austria": ["Austria", "Österreich"], "Sweden": ["Sweden", "Sverige"], "Norway": ["Norway", "Norge"],
    "Denmark": ["Denmark", "Danmark"], "Finland": ["Finland", "Suomi"], "Poland": ["Poland", "Polska"],
    "Czech Republic": ["Czech Republic", "Czechia"], "Slovakia": ["Slovakia"], "Hungary": ["Hungary"],
    "Romania": ["Romania"], "Slovenia": ["Slovenia"], "Croatia": ["Croatia"], "Greece": ["Greece"],
    "Ireland": ["Ireland"], "Luxembourg": ["Grand Duchy of Luxembourg", "Luxembourg"], "Turkey": ["Turkey", "Türkiye"],
    "Canada": ["Canada"], "Mexico": ["Mexico"], "Brazil": ["Brazil", "Brasil"], "India": ["India"],
    "China": ["China"], "Japan": ["Japan"], "South Korea": ["South Korea", "Korea"], "Taiwan": ["Taiwan"],
    "Singapore": ["Singapore"], "Australia": ["Australia"], "South Africa": ["South Africa"],
}
ALIAS = {a.lower(): c for c, names in COUNTRIES.items() for a in names}
US_STATES = {s.lower() for s in (
    "Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware Florida Georgia Hawaii Idaho Illinois Indiana "
    "Iowa Kansas Kentucky Louisiana Maine Maryland Massachusetts Michigan Minnesota Mississippi Missouri Montana Nebraska "
    "Nevada Ohio Oklahoma Oregon Pennsylvania Tennessee Texas Utah Vermont Virginia Washington Wisconsin Wyoming "
    "New-Hampshire New-Jersey New-Mexico New-York North-Carolina North-Dakota Rhode-Island South-Carolina South-Dakota "
    "West-Virginia").replace("-", " ").split(" ") if s} | {"new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "rhode island", "south carolina", "south dakota", "west virginia"}
TLD = {"uk": "United Kingdom", "it": "Italy", "de": "Germany", "ch": "Switzerland", "fr": "France", "es": "Spain",
       "nl": "Netherlands", "be": "Belgium", "at": "Austria", "se": "Sweden", "no": "Norway", "dk": "Denmark",
       "fi": "Finland", "pl": "Poland", "ie": "Ireland", "pt": "Portugal", "cz": "Czech Republic", "us": "United States",
       "ca": "Canada", "jp": "Japan", "cn": "China", "in": "India", "br": "Brazil", "mx": "Mexico", "au": "Australia"}
VAT_PREFIX = {"IT": "Italy", "DE": "Germany", "FR": "France", "ES": "Spain", "NL": "Netherlands", "BE": "Belgium",
              "AT": "Austria", "SE": "Sweden", "DK": "Denmark", "FI": "Finland", "PL": "Poland", "GB": "United Kingdom",
              "IE": "Ireland", "PT": "Portugal", "CH": "Switzerland"}
UK_COUNTIES = {"west midlands", "east midlands", "staffordshire", "warwickshire", "worcestershire", "shropshire", "dorset",
               "lancashire", "yorkshire", "west yorkshire", "south yorkshire", "north yorkshire", "derbyshire", "nottinghamshire",
               "lincolnshire", "leicestershire", "cheshire", "merseyside", "greater manchester", "kent", "essex", "surrey", "sussex",
               "hampshire", "devon", "cornwall", "somerset", "norfolk", "suffolk", "cambridgeshire", "hertfordshire", "oxfordshire",
               "berkshire", "buckinghamshire", "gloucestershire", "durham", "cumbria", "northumberland", "united kingdom", "england"}
STREET = re.compile(r"\d|\b(road|street|lane|avenue|drive|way|close|park|estate|via|strasse|straße)\b", re.I)
UK_POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s?(\d[A-Z]{2})\b")
ITALY = re.compile(r"\b\d{5}\s+([A-Z][\w'’ -]{1,30}?)\s*\(([A-Z]{2})\)")
US_ZIP = re.compile(r"\b([A-Z][a-z]+(?: [A-Z][a-z]+)?),?\s+([A-Z]{2})\s+\d{5}(?:-\d{4})?\b")
POSTAL_LINE = re.compile(r"^(?:[A-Z]{1,2}-)?(\d{4,5})\s+([A-Z][^\W\d_][\w'’. -]{2,28})$")  # "35260 Stadtallendorf", "L-1160 Luxembourg"
HQ = re.compile(
    r"(?i:headquarter(?:s|ed)|head ?office|registered office|principal office)\s+(?:(?i:is|are)\s+)?(?:(?i:located|situated|based)\s+)?(?i:in)\s+"
    r"(?:the\s+(?:city|town)\s+of\s+)?([A-Z][\w.'’ -]{1,30}?)(?:\s*\(([A-Z]{2})\))?(?:,\s*([A-Z][\w.'’ -]{1,30}?))?"
    r"(?=[.;,)]|\s+(?:and|with|where|is|has|which|since|that|in|at)\b|$)"
)
OFFICE_LABEL = re.compile(r"(?i:head\s*offi\s?ce|headquarters|registered office|corporate (?:office|address)|company address)")
NOT_A_CITY = re.compile(r"report|statement|sustainab|annual|contents|chapter|page|table|figure", re.I)
BAD_CITY = re.compile(
    r"\b(offices?|headquarters?|campus|plants?|centre|center|department|division|financial|corporation|company|group|holdings?|"
    r"motors?|industries|limited|ltd|inc|gmbh|plc|factory|facility|facilities|site|region|europe|asia|america|africa|pacific|"
    r"international|global|north|south|east|west|director|officer|president|manager|chairman|chief|ceo|cfo|vice|executive|"
    r"representative|secretary|member|board|established)\b|\d",
    re.I,
)
REGION_SEGMENT = re.compile(r"prefecture|province|state|county|region|district|\d", re.I)


def country_of(token: str | None) -> str | None:
    return ALIAS.get((token or "").strip().rstrip(".").lower()) or ALIAS.get((token or "").strip().lower())


def _classify(first: str, second: str | None) -> tuple[str | None, str | None]:
    """'Waupaca, Wisconsin' -> (city, country); 'Switzerland' -> (None, country)."""
    if country_of(first):
        return None, country_of(first)
    if second and country_of(second):
        return first.strip(), country_of(second)
    if second and second.strip().lower() in US_STATES:
        return first.strip(), "United States"
    return first.strip(), None


CITY_STATES = {"Luxembourg", "Singapore"}


def _clean_city(text: str) -> str | None:
    text = re.sub(r"\s+", " ", text).strip(" ,.-|")
    text = re.sub(r"^[A-Z]{2}\s+(?=[A-Z])", "", text)  # Dutch postcodes are "2132 LS Hoofddorp": the letters are not the city
    if not text or len(text) > 32 or NOT_A_CITY.search(text) or BAD_CITY.search(text):
        return None
    if country_of(text) and country_of(text) not in CITY_STATES:
        return None
    return text


def _country_at_start(segment: str) -> str | None:
    low = segment.strip(" .").lower()
    for alias in sorted(ALIAS, key=len, reverse=True):
        if low.startswith(alias) and not low[len(alias):len(alias) + 1].isalpha():
            return ALIAS[alias]
    return None


def _office_address(flat: str) -> tuple[str | None, str | None]:
    """'Head Office 3-11-8, Sumiyoshi-cho, Anjo, Aichi 446-8502, Japan' -> ('Anjo', 'Japan')."""
    for m in OFFICE_LABEL.finditer(flat):
        segments = [s.strip() for s in flat[m.end(): m.end() + 170].split(",")]
        for i, segment in enumerate(segments):
            country = _country_at_start(segment)
            if country and i >= 2:
                for back in range(i - 1, 0, -1):  # skip the prefecture / state / postcode, take the place before it
                    seg = segments[back]
                    if REGION_SEGMENT.search(seg) and not re.search(r"\bcity\b", seg, re.I) or seg.lower() in US_STATES:
                        continue
                    city = _clean_city(seg.split(" Head")[-1]) or (_clean_city(re.sub(r"\bCity\b", "", seg)) and seg.strip())
                    if city and re.search(r"-(?:ku|cho|machi|gun)$", city, re.I) and back + 1 < i:
                        city = _clean_city(re.sub(r"[\d-]+", "", segments[back + 1])) or city  # "Chiyoda-ku, Tokyo 100-8071" -> Tokyo
                    if city:
                        return city, country
                    break
            if country:
                break
    return None, None


def detect_location(url: str | None, texts: list[str], company: str | None = None, short_name: str | None = None, debug: bool = False):
    """The company's base. Only addresses and sentences about the company itself count; a bare "City, Country" mention
    (a plant, a customer, a supplier) is never used to pick a city. City and country come from the same piece of evidence."""
    found: list[tuple[int, str | None, str | None, str]] = []  # (strength, city, country, evidence)
    names = [n for n in (company, short_name) if n and len(n) > 2]
    for full in {n for n in (company, short_name) if n}:  # "Commercial Metals Company" -> "CMC", "Commercial Metals" -> "CM"
        words = [w for w in full.split() if w[0].isalpha()]
        stripped = [w for w in words if not re.fullmatch(r"(?:" + "|".join(["Company", "Corporation", "Corp\\.?", "Inc\\.?", "Ltd\\.?", "Limited", "AG", "SE", "PLC", "N\\.V\\.?", "S\\.p\\.A\\.?", "A/S", "ASA", "GmbH"]) + ")", w, re.I)]
        for group in (words, stripped):
            if len(group) >= 2 and 2 <= len(group) <= 5:
                names.append("".join(w[0].upper() for w in group))
    name_rx = re.compile("|".join(re.escape(n) for n in names), re.I) if names else None
    pages = [[l.strip() for l in t.splitlines() if l.strip()] for t in texts]
    edge = list(dict.fromkeys(list(range(min(2, len(pages)))) + list(range(max(2, len(pages) - 4), len(pages)))))

    def near_name(lines: list[str], i: int) -> int:
        return 2 if name_rx and name_rx.search(" ".join(lines[max(0, i - 5): i + 1])) else 0

    for p in edge:  # opening and closing pages, where contact details live
        lines = pages[p]
        for i, line in enumerate(lines):
            bonus = near_name(lines, i)
            if m := UK_POSTCODE.search(line):
                before = line[: m.start()]
                city = _clean_city(re.split(r"[|,]", before)[-1]) if before.strip(" ,|") else None
                k = i - 1
                while city is None and k >= max(0, i - 4):
                    cand = lines[k]
                    if cand.lower() not in UK_COUNTIES and not STREET.search(cand):
                        city = _clean_city(cand)
                    k -= 1
                if city:
                    found.append((5 + bonus, city, "United Kingdom", "address (UK postcode)"))
            elif m := ITALY.search(line):
                if city := _clean_city(m.group(1)):
                    found.append((5 + bonus, city, "Italy", "address (postcode + province)"))
            elif m := US_ZIP.search(line):
                if city := _clean_city(m.group(1)):
                    found.append((5 + bonus, city, "United States", "address (city, state ZIP)"))
            elif (m := POSTAL_LINE.match(line)) and not re.match(r"(19|20)\d\d$", m.group(1)):
                around = lines[max(0, i - 3): i + 4]
                country = next((country_of(x) for x in around if country_of(x)), None)
                vat = re.search(r"\b(?:VAT|P\.?\s?IVA|USt\.?-?Id\w*)\s*(?:No\.?|Nr\.?)?:?\s*([A-Z]{2})\d", " ".join(around))
                if city := _clean_city(m.group(2)):
                    found.append((4 + bonus, city, country or (VAT_PREFIX.get(vat.group(1)) if vat else None), "address (postcode + city)"))

    flat = " ".join(" ".join(texts).split())
    edge_flat = " ".join(" ".join(texts[p] for p in edge).split())
    country_rx = "|".join(re.escape(a) for a in sorted(ALIAS, key=len, reverse=True))
    inline = re.compile(rf"\b\d{{4,6}}\s+([A-Z][^\W\d_][\w'’.-]*(?:\s[A-Z][\w'’.-]*){{0,2}}),?\s+({country_rx})\b", re.I)
    for m in inline.finditer(edge_flat):  # "... Via Pasolini 74 20151 Milano Italy"
        city = _clean_city(m.group(1))
        if city and country_of(m.group(2)):
            near = 2 if name_rx and name_rx.search(edge_flat[max(0, m.start() - 160): m.start()]) else 0
            found.append((4 + near, city, country_of(m.group(2)), "address (postcode + city + country)"))

    city, country = _office_address(flat)
    if city:
        found.append((6, city, country, "head office address"))

    pronoun = re.compile(r"\b(?:our|its|the company['’]s|the group['’]s|the company|the group)\s+(?:[\w-]+\s+){0,2}$", re.I)
    for m in HQ.finditer(flat):
        before, after = flat[max(0, m.start() - 120): m.start()], flat[m.end(): m.end() + 80]
        about_us = bool(
            (name_rx and name_rx.search(before)) or pronoun.search(before)
            or (name_rx and flat[m.start(): m.start() + 12].lower() == "headquartere" and name_rx.search(after))  # "Headquartered in Detroit, GM is ..."
        )
        if not about_us:
            continue  # "a theatre company based in St. Paul" is not about the reporting company
        second = m.group(3)
        city, country = _classify(m.group(1), second)
        if city and re.search(r"-(?:ku|cho|machi|gun)$", city, re.I):
            continue  # a district or neighbourhood, not the city
        if m.group(2) and not country:
            country = "Italy"  # "Borgo Valsugana (TN)": an Italian province code
        if city and (not _clean_city(city) or len(city) < 3):
            continue
        found.append((7 if city else 6, city, country, "headquarters sentence"))
    for name in [company] if company and company != short_name else []:  # "Georg Fischer AG, Schaffhausen and its consolidated subsidiaries"
        for m in re.finditer(re.escape(name) + r",\s+([A-Z][^\W\d_][\w'’ -]{2,24}?)(?=\s+(?:and|is|has|was)\b|[.;,)])", flat):
            if c := _clean_city(m.group(1)):
                found.append((5, c, None, "company name followed by its seat"))

    # a city without a country may borrow one from a "City, Country" mention, but such a mention never chooses a city
    pair_country = {}
    for m in re.finditer(r"\b([A-Z][a-zäöüéè'’-]+(?: [A-Z][a-zäöüéè'’-]+)?),\s+([A-Z][A-Za-z .]+?)(?=[\s.,;)]|$)", flat):
        c, k = _classify(m.group(1), m.group(2))
        if c and k:
            pair_country.setdefault(c, k)

    if debug:
        return sorted(found, key=lambda f: -f[0])

    form = re.search(r"\b(S\.?p\.?A\.?|S\.?r\.?l\.?|Oyj|ASA|A/S|AB|PLC|plc)\W*$", company or "")
    form_country = {"spa": "Italy", "srl": "Italy", "oyj": "Finland", "asa": "Norway", "a/s": "Denmark", "ab": "Sweden", "plc": "United Kingdom"}.get(
        re.sub(r"[^a-z/]", "", form.group(1).lower()) if form else "")
    host = (urlsplit(url or "").hostname or "").lower().split(".")
    tld_country = TLD.get(host[-1]) if len(host) > 1 else None
    vat = re.search(r"\b(?:VAT|P\.?\s?IVA|USt\.?-?Id\w*)\s*(?:No\.?|Nr\.?)?:?\s*([A-Z]{2})\d", flat)
    vat_country = VAT_PREFIX.get(vat.group(1)) if vat else None

    groups: dict[tuple[str, str | None], tuple[int, str]] = {}
    for strength, c, k, why in found:
        if c and strength > groups.get((c, k), (0, ""))[0]:
            groups[(c, k)] = (strength, why)
    best_city = max(groups.items(), key=lambda kv: kv[1][0], default=None)  # first of equals wins: earlier evidence
    country_only = Counter()
    for strength, c, k, why in found:
        if k and not c:
            country_only[(k, why)] += strength

    if best_city:
        (city, country), (_, why) = best_city
        country_why = why
        if not country:
            country = pair_country.get(city)
            country_why = "'City, Country' mention" if country else None
        if not country and country_only:
            (country, country_why), _ = country_only.most_common(1)[0]
        country = country or vat_country or form_country or tld_country
        return {"city": city, "cityEvidence": why, "country": country,
                "countryEvidence": country_why or ("VAT number prefix" if country == vat_country else "legal form of the company name"
                                                   if country == form_country else "web address ending" if country else None)}
    if country_only:
        (country, why), _ = country_only.most_common(1)[0]
        return {"city": None, "cityEvidence": None, "country": country, "countryEvidence": why}
    country = vat_country or form_country or tld_country
    return {"city": None, "cityEvidence": None, "country": country,
            "countryEvidence": "VAT number prefix" if country == vat_country else "legal form of the company name"
                               if country == form_country else "web address ending" if country else None}


# ======================================================================================================================
# 6. CERTIFICATES (holder, issuer, standard, validity dates)
# ======================================================================================================================
# Extract structured metadata from certificate PDFs (ISO 9001 style).

CERT_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
# ISO (2024-05-22), German (22.05.2024) or English (June 14, 2025) dates
DATE = rf"\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}\.\d{{1,2}}\.\d{{4}}|(?:{CERT_MONTHS})\s+\d{{1,2}},\s*\d{{4}}"
ISO_DATE = DATE
STANDARD = re.compile(r"(?:DIN\s+)?(?:EN\s+)?(?:ISO(?:/\w+)?|IATF)\s*\d{3,5}(?::\d{4}(?:-\d{2})?)?", re.I)


def _section(text: str, start: str, end: str) -> str | None:
    m = re.search(rf"(?:{start})\s*([\s\S]*?)\s*(?:{end})", text, re.I)
    return m.group(1).strip() if m else None


def _lines(s: str | None) -> list[str]:
    return [l.strip() for l in (s or "").split("\n") if l.strip()]


def _date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s.strip())
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%B %d, %Y", "%B %d,%Y"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _first(pattern: str, text: str, flags: int = re.I) -> str | None:
    m = re.search(pattern, text, flags)
    return m.group(1).strip() if m else None


SITE = re.compile(r"^(?P<street>.*?)(?:,|\s+in)\s+(?:[A-Z]{1,2}-)?(?P<postal>\d{4,5})\s+(?P<city>.+)$")


def _sites(lines: list[str]) -> list[dict]:
    sites = []
    for line in lines:
        m = SITE.match(line)
        sites.append(
            {"street": m["street"].strip(), "postalCode": m["postal"], "city": m["city"].strip()}
            if m
            else {"street": line, "postalCode": None, "city": None}
        )
    return sites


def extract_certificate(path: str | Path) -> dict:
    """Handles TÜV-style certificates (English or German) and multi-site environmental-verifier certificates."""
    path = Path(path)
    data = path.read_bytes()
    reader = PdfReader(path)
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    text = "\n".join(re.sub(r"[ \t]+", " ", l).strip() for l in text.replace("\r", "").splitlines()).strip()
    meta = reader.metadata
    german = bool(re.search(r"bescheinigt|Geltungsbereich|Zertifizierungsstelle", text))

    name = street = postal = city = country = None
    sites: list[dict] = []
    scope = None
    signed_by = None
    body = _first(r"(?:Certification Body|Zertifizierungsstelle)\s+(?:of|der)\s+([^\n]+)", text)

    if re.search(r"at their sites", text, re.I):
        # Environmental-verifier layout: name over several lines, then a list of sites.
        name = " ".join(_lines(_section(text, r"Management System of", r"at their sites"))) or None
        sites = _sites(_lines(_section(text, r"at their sites", r"has been evaluated")))
        verifier = list(re.finditer(r"^(.+)\n(?:\s*\n)*accredited environmental verifier", text, re.M | re.I))
        signed_by = verifier[-1].group(1).strip() if verifier else None
        verifier_id = _first(r"registration number\s+(\S+)", text)
        if signed_by:
            body = f"{signed_by} (accredited environmental verifier{f' {verifier_id}' if verifier_id else ''})"
        if len(sites) == 1:
            street, postal, city = sites[0]["street"], sites[0]["postalCode"], sites[0]["city"]
    else:
        holder = _lines(_section(text, r"certifies that the organization|bescheinigt, dass die Organisation",
                                 r"for the scope|f\u00fcr den Geltungsbereich"))
        city_m = re.match(r"^(\d{4,5})\s+(.+)$", holder[-2]) if len(holder) >= 2 else None
        name = holder[0] if holder else None
        street = ", ".join(holder[1:-2]) or None
        postal, city = (city_m.group(1), city_m.group(2)) if city_m else (None, None)
        country = holder[-1] if len(holder) > 1 else None
        scope = _section(text, r"for the scope|f\u00fcr den Geltungsbereich",
                         r"has established|ein\s+\S*managementsystem")
        scope = re.sub(r"\s*\n\s*", " ", scope) if scope else None
        signed_by = _first(r"^(.+)\n(?:Head of Certification Body|Leiter der Zertifizierungsstelle)", text, re.M)

    validity = re.search(rf"(?:valid\s+from|g\u00fcltig\s+vom)\s+({DATE})\s+(?:until|bis)\s+({DATE})", text, re.I)
    issued = re.search(rf"^([^\W\d_][\w .-]*?),\s*({DATE})\s*$", text, re.M)
    standard = STANDARD.search(text)

    return {
        "fileName": path.name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "language": "de" if german else "en",
        "registrationNo": _first(r"(?:Registration No\.?|Zertifikat-Registrier-Nr\.?):\s*([^/\n]+?)\s*(?:/|\n)", text)
        or _first(r"Reg\.-No\.?\s+(\S+)", text),
        "orderNo": _first(r"(?:Order No\.?|Auftrags-Nr\.?):?\s*(\S+)", text),
        "certificationBody": body,
        "organization": {
            "name": name,
            "street": street,
            "postalCode": postal,
            "city": city,
            "country": country,
        },
        "sites": sites,
        "scope": scope,
        "standard": re.sub(r"\s+", " ", standard.group(0)) if standard else None,
        "validFrom": _date(validity.group(1)) if validity else None,
        "validUntil": _date(validity.group(2)) if validity else None,
        "issuedPlace": issued.group(1).strip() if issued else None,
        "issuedDate": _date(issued.group(2)) if issued else None,
        "signedBy": signed_by,
        "pdf": {
            "pages": len(reader.pages),
            "author": (meta.author if meta else None) or None,
            "creator": (meta.creator if meta else None) or None,
            "createdAt": meta.creation_date if meta else None,
        },
        "text": text,
    }


def embedding_text(c: dict) -> str:
    """Text that gets embedded: the fields people actually search by."""
    org = c["organization"]
    address = ", ".join(filter(None, [org["street"], org["postalCode"], org["city"], org["country"]]))
    sites = "; ".join(
        ", ".join(filter(None, [x["street"], x["postalCode"], x["city"]])) for x in c.get("sites", [])
    )
    parts = [
        org["name"],
        address,
        sites and f"Sites: {sites}",
        c["standard"] and f"Standard: {c['standard']}",
        c["scope"] and f"Scope: {c['scope']}",
        c["certificationBody"] and f"Certified by {c['certificationBody']}",
    ]
    return "\n".join(p for p in parts if p)


# ======================================================================================================================
# 7. THE REPORT ITSELF: TITLE, SCOPE, TEXT OF EACH PAGE
# ======================================================================================================================
# Generic PDF metadata for documents that are not certificates (annual / sustainability reports).

MAX_SCAN_PAGES = int(__import__("os").getenv("MAX_SCAN_PAGES", "300"))

FRAMEWORKS = {
    "ESRS": r"\bESRS\b",
    "CSRD": r"\bCSRD\b",
    "GRI": r"\bGRI\b",
    "TCFD": r"\bTCFD\b",
    "TNFD": r"\bTNFD\b",
    "SASB": r"\bSASB\b",
    "ISSB": r"\bISSB\b",
    "SBTi": r"\bSBTi\b",
    "CDP": r"\bCDP\b",
    "EU Taxonomy": r"EU Taxonomy",
    "GHG Protocol": r"GHG Protocol",
    "UN Global Compact": r"Global Compact",
}


SCOPE_HEADING = re.compile(
    r"(report parameters|about (?:this|the) (?:report|sustainability report|statement)|scope of (?:this|the) (?:report|statement)"
    r"|reporting (?:scope|boundar(?:y|ies))|basis (?:of|for) (?:the )?(?:preparation|reporting)|scope and boundar(?:y|ies))",
    re.I,
)
_MONTH = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
_ANY_DATE = rf"(?:{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}|\d{{1,2}}\s+{_MONTH}\s+\d{{4}}|\d{{4}}-\d{{2}}-\d{{2}})"
# the first date may omit its year: "1 January to 31 December 2024"
PERIOD_RANGE = re.compile(
    rf"(?:{_ANY_DATE}|\d{{1,2}}\s+{_MONTH}|{_MONTH}\s+\d{{1,2}})\s*(?:-|\u2013|\u2014|to|until|through)\s*{_ANY_DATE}", re.I
)
PERIOD_YEAR = re.compile(
    r"\b(?:(?:calendar|financial|fiscal) year (?:ended? )?\d{4}|FY\s?\d{2,4}|20\d{2} (?:financial|fiscal) year)\b", re.I
)
APPROACH = re.compile(
    r"\b(in accordance with|with reference to|based on|aligned with)\s+(?:the\s+)?(GRI|ESRS|TCFD|SASB|ISSB|CDP|GHG Protocol)\b", re.I
)


def _unbreak(text: str) -> str:
    """Rejoin words split across lines by hyphenation ("De - cember" -> "December")."""
    return re.sub(r"(?<=[A-Za-z]) - (?=[a-z])", "", " ".join(text.split()))


def _scope_statement(pages: list[str]) -> dict | None:
    """The report's own description of what it covers, taken from a heading line such as "Report Parameters"."""
    heading_line = re.compile(rf"^(?:{SCOPE_HEADING.pattern})(?:\s+and\s+[\w ]{{1,30}})?\s*$", re.I)
    for number, page in enumerate(pages, 1):
        lines = [l.strip() for l in page.splitlines()]
        for i, line in enumerate(lines):
            if not heading_line.match(line):
                continue
            rest = [l for l in lines[i + 1:] if l]
            if rest and len(rest[0]) < 30 and rest[0].lower().startswith("and "):
                rest = rest[1:]  # second line of a wrapped heading ("... and GRI Index")
            body = _unbreak(" ".join(rest))
            page_numbers = sum(bool(re.search(r"\s\d{1,3}$", l)) for l in rest[:12])
            if re.search(r"\.{4,}|(?:\. ){4,}", body[:260]) or page_numbers >= 4:
                continue  # a table of contents (dotted leaders / lines ending in page numbers), not the section itself
            if len(body) < 80:
                continue
            cut = body[:500]
            end = cut.rfind(". ")
            return {"heading": line, "text": (cut[: end + 1] if end > 120 else cut).strip(), "page": number}
    return None


def _scope(pages: list[str], reporting_year: int | None = None, derive_start: bool = False, url: str | None = None) -> dict:
    full = "\n".join(pages)
    statement = _scope_statement(pages)
    period = find_period(pages, statement["text"] if statement else None, reporting_year, derive_start=derive_start)
    if period["periodText"] is None and period["endDate"] is None:  # nothing stated: fall back to the report's own year
        period = {**period, **(year_only_period(pages, reporting_year, url) or {})}
    approach, seen = [], set()
    for m in APPROACH.finditer(full):
        item = (m.group(2).upper() if m.group(2).lower() != "ghg protocol" else "GHG Protocol", m.group(1).lower())
        if item not in seen:
            seen.add(item)
            approach.append({"framework": item[0], "basis": item[1]})
    ghg = {f"scope{n}": len(re.findall(rf"Scope\s*{n}\b", full, re.I)) for n in (1, 2, 3)}
    return {
        "statement": statement,
        "reportingPeriod": period["periodText"],
        "_period": period,
        "reportedAgainst": approach,
        "ghgScopeMentions": ghg if any(ghg.values()) else None,
    }


def _outline_titles(outline, depth=0, out=None, limit=80) -> list[str]:
    out = [] if out is None else out
    for item in outline:
        if len(out) >= limit or depth > 1:
            break
        if isinstance(item, list):
            _outline_titles(item, depth + 1, out, limit)
        else:
            title = getattr(item, "title", None)
            if title:
                out.append(("  " * depth + title.strip()).rstrip())
    return out


GENERIC_TITLE = re.compile(
    r"^(untitled\b.*|(new |word |pdf )?document\d*|(powerpoint )?presentation\d*|slide \d+|microsoft (word|powerpoint)\b.*"
    r"|.*\.(docx?|pptx?|indd|pdf|qxp))$",
    re.I,
)
GENERIC_BOOKMARK = re.compile(r"^(slide|page|bookmark)\s*\d+$", re.I)


TITLE_LABEL = re.compile(
    r"(?i)\b(sustainability|esg|annual|integrated|environmental|climate|corporate|data ?book)\b.{0,30}\b(report|statement|review|data ?book)\b|"
    r"\b(report|statement)\s+20\d\d")
REPORT_WORD = re.compile(r"(?i)report|statement|review|data ?book|esg|sustainab")


def _page_chunks(page) -> list[tuple[float, str]]:
    chunks: list[tuple[float, str]] = []

    def visit(text, cm, tm, font_dict, font_size):
        text = " ".join(text.split())
        if len(text) > 1 and "\n" not in text.strip():
            scale = abs(tm[3]) * (abs(cm[3]) or 1)
            chunks.append((round(font_size * scale, 1), text))

    try:
        page.extract_text(visitor_text=visit)
    except Exception:
        return []
    return chunks


def _page_heading(page, chunks: list[tuple[float, str]] | None = None) -> str | None:
    """The largest text on the page, e.g. the cover title (chunks of the same size are joined)."""
    chunks = _page_chunks(page) if chunks is None else chunks
    if not chunks:
        return None
    biggest = max(size for size, _ in chunks)
    big = [i for i, (size, _) in enumerate(chunks) if size >= biggest * 0.95]
    first, last = big[0], big[-1]
    words = " ".join(text for _, text in chunks[first: last + 1]).split()
    end = last
    tail = re.compile(r"(?:[\w&]+\s+){0,2}(?:reports?|statement|review|summary|update|data\s?book|databook)", re.I)
    # A cover title is often split into blocks ("ESG" / "REPORT" / "2024"): continue a one-word heading, or one ending in a title word
    while end + 1 < len(chunks) and len(chunks[end + 1][1]) <= 25 and end - last < 2 and (
        len(words) < 2 or tail.fullmatch(chunks[end + 1][1].strip())
    ):
        end += 1
        words += chunks[end][1].split()
    if end + 1 < len(chunks) and re.fullmatch(r"20\d{2}", chunks[end + 1][1]) and not re.search(r"20\d{2}", " ".join(words)):
        words += chunks[end + 1][1].split()  # a year printed just after the title belongs to it
    return " ".join(words)[:160] or None


def _cover_title(page) -> str | None:
    """The cover's title. The biggest text is sometimes only a year ("20" "24") or a slogan, with the report's real name
    in smaller type ("Expanded Sustainability Statement", "Sustainability Report 2024"): then that line is the title."""
    chunks = _page_chunks(page)
    heading = _page_heading(page, chunks)
    if not heading:
        return None
    label = next((t for _, t in chunks if TITLE_LABEL.search(t) and len(t) < 70 and t not in heading), None)
    digits = re.sub(r"\s", "", heading)
    if digits.isdigit() and (m := re.match(r"20\d\d", digits)):
        return f"{m.group(0)} {label}" if label else m.group(0)  # the year was printed in pieces: "20" "24"
    if label and not REPORT_WORD.search(heading):
        return label
    return heading


def _clean_title(title: str | None) -> str | None:
    if not title:
        return title
    title = re.sub(r"^[\s\-\u2013\u2014]*\d{1,3}[\s\-\u2013\u2014]+(?=[A-Za-z])", "", title)  # a page marker such as "- 1 -"
    title = title.split("\u00a9")[0]  # "Sustainability Report © 2025 Acme" -> "Sustainability Report"
    title = re.sub(r"\b(\w+)(\s+\1\b)+", r"\1", title, flags=re.I)  # "2024 2024 Report" -> "2024 Report"
    return " ".join(title.split()) or None


def _choose_title(pdf_title: str | None, heading: str | None, first_line: str | None, opening_text: str = "") -> tuple[str | None, str | None]:
    """Prefer a meaningful PDF title, then the cover heading, then the first line of text."""
    key = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    if pdf_title and len(pdf_title.split()) >= 2 and not GENERIC_TITLE.match(pdf_title.strip()) and key(pdf_title) in key(opening_text):
        return pdf_title.strip(), "pdf-metadata (also printed in the report)"  # a file property only counts when the report itself says it
    if heading:
        return heading, "first-page-heading"
    if first_line:
        return first_line, "first-line"
    return None, None


def extract_document(path: str | Path, url: str | None = None, derive_start: bool = False) -> dict:
    path = Path(path)
    reader = PdfReader(path)
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("The PDF is password protected.")
    meta = reader.metadata
    pages = reader.pages

    texts = []
    for page in list(pages)[:MAX_SCAN_PAGES]:
        try:
            texts.append(page.extract_text() or "")
        except Exception:  # a single unreadable page should not fail the whole document
            texts.append("")
    first = "\n".join(texts[:2])
    body = "\n".join(texts)

    first_line = next((l.strip() for l in first.splitlines() if len(l.strip()) > 3), None)
    year = re.search(r"(?<!\d)(20[12]\d)(?!\d)", f"{meta.title if meta else ''} {first}")

    frameworks = {name: n for name, rx in FRAMEWORKS.items() if (n := len(re.findall(rx, body)))}
    iso = sorted(set(re.sub(r"\s+", " ", m) for m in re.findall(r"ISO\s?\d{4,5}(?::\d{4})?", body)))

    try:
        outline = _outline_titles(reader.outline)
    except Exception:
        outline = []
    if outline and sum(bool(GENERIC_BOOKMARK.match(t.strip())) for t in outline) > len(outline) / 2:
        outline = []  # "Slide 1, Slide 2 ..." says nothing about the content

    created: datetime | None = None
    try:
        created = meta.creation_date if meta else None
    except Exception:
        pass

    pdf_title = (meta.title if meta and meta.title else None) or None
    title, title_source = _choose_title(pdf_title, _cover_title(pages[0]) if len(pages) else None, first_line, " ".join(texts[:2]))
    title = _clean_title(title)

    company = detect_company(url, texts)
    scope = _scope(texts, int(year.group(1)) if year else None, derive_start, url)
    period = scope.pop("_period")

    return {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "company": company,
        "location": detect_location(url, texts, company["name"], company["shortName"]),
        "dates": {k: period[k] for k in ("startDate", "endDate", "basis", "text")},
        "scope": scope,
        "title": title,
        "titleSource": title_source,
        "pdfTitle": pdf_title,
        "author": (meta.author if meta else None) or None,
        "creator": (meta.creator if meta else None) or None,
        "createdAt": created,
        "pages": len(pages),
        "pagesScanned": len(texts),
        "reportingYear": int(year.group(1)) if year else None,
        "outline": outline,
        "frameworks": dict(sorted(frameworks.items(), key=lambda kv: -kv[1])),
        "isoStandards": iso,
        "firstPageText": first.strip()[:1500],
    }


# ======================================================================================================================
# 8. THE SHORT RECORD: company, country, city, author or issuer, title, period, start date, end date, notes
# ======================================================================================================================
# The short metadata record: company, country, city, author or issuer, title, start and end date.

def _issuer(company: str | None) -> tuple[str | None, str | None]:
    """Only the report itself can name an author. The PDF's author field is software or an employee's name, so it is not
    used: the issuer is the company that published the report."""
    return company, "issuer" if company else None


def summarize(full: dict) -> dict:
    """Boil a full extraction result down to the fields people asked for, plus notes on anything uncertain."""
    notes = []
    source = full.get("source") or {}
    if source.get("resolvedUrl"):
        notes.append(f"the link given did not work ({source['originalError'].rstrip('.')}); the report was found on the company's website: {source['resolvedUrl']}")
    if full["kind"] == "certificate":
        c = full["certificate"]
        org = c["organization"]
        sites = c.get("sites") or []
        city = org["city"] or (sites[0]["city"] if len(sites) == 1 else None)
        if len(sites) > 1:
            notes.append("multiple sites: " + ", ".join(sorted({s["city"] for s in sites if s["city"]})))
        title = f"{c['standard']} certificate" if c["standard"] else "Certificate"
        return {
            "companyName": org["name"], "country": country_of(org["country"]) or org["country"], "city": city,
            "authorOrIssuer": c["certificationBody"] or c["signedBy"], "authorOrIssuerRole": "issuer",
            "reportTitle": title, "reportingPeriod": None,
            "startDate": c["validFrom"].date().isoformat() if c["validFrom"] else None,
            "endDate": c["validUntil"].date().isoformat() if c["validUntil"] else None,
            "notes": notes,
        }

    d = full["document"]
    company, loc, dates = d["company"], d["location"], d["dates"]
    author, role = _issuer(company["name"])
    if company["confidence"] != "high":
        notes.append(f"company name: {company['confidence']} confidence ({company['source']})")
    if not loc["country"]:
        notes.append("country not found")
    elif loc["countryEvidence"] in ("web address ending", "VAT number prefix"):
        notes.append(f"country taken from the {loc['countryEvidence']}")
    if not loc["city"]:
        notes.append("city not found")
    basis = dates["basis"]
    if basis.startswith("end date stated"):
        notes.append(f"start date derived (assumption): the report states only \"{dates['text']}\", so the start is taken as the first day of that 12-month year")
    elif basis == "only the end date is stated":
        notes.append(f"start date not stated: the report gives only a year end (\"{dates['text']}\")")
    elif basis == "stated (calendar year)":
        notes.append(f"dates are the calendar year the report names (\"{dates['text']}\"): 1 January to 31 December")
    elif basis == "stated (whole months)":
        notes.append(f"dates are the first and last day of the months the report names (\"{dates['text']}\")")
    elif basis == "reporting year only":
        notes.append(f"reporting period is the report's year only ({dates['text']}); the report states no start or end date")
    elif dates["startDate"] is None:
        notes.append("start and end date " + basis)
    if not d["titleSource"].startswith(("pdf-metadata", "first-page-heading")):
        notes.append(f"title taken from {d['titleSource']}")
    return {
        "companyName": company["name"], "country": loc["country"], "city": loc["city"],
        "authorOrIssuer": author, "authorOrIssuerRole": role, "reportTitle": d["title"],
        "reportingPeriod": d["scope"]["reportingPeriod"],
        "startDate": dates["startDate"], "endDate": dates["endDate"], "notes": notes,
    }


# ======================================================================================================================
# 9. THE PIPELINE: one PDF file or one URL in, full result out
# ======================================================================================================================
# The extraction pipeline: PDF file (or URL) in, full result out. No web framework needed.

def looks_like_certificate(document: dict) -> bool:
    return document["pages"] <= 5 and bool(re.search(r"certificat|zertifikat", document["firstPageText"], re.I))


def validate_certificate(c: dict, now: datetime) -> dict:
    checks = [
        {"check": "organization_found", "ok": bool(c["organization"]["name"])},
        {"check": "standard_found", "ok": bool(c["standard"])},
        {"check": "validity_dates_found", "ok": bool(c["validFrom"] and c["validUntil"])},
    ]
    status, days = "unknown", None
    if c["validFrom"] and c["validUntil"]:
        end = c["validUntil"].replace(hour=23, minute=59, second=59)
        days = (end - now).days
        status = "not_yet_valid" if c["validFrom"] > now else "expired" if end < now else "valid"
        checks.append({"check": "currently_valid", "ok": status == "valid", "detail": status})
    return {"passed": all(x["ok"] for x in checks), "status": status, "daysRemaining": days, "checks": checks}


def validate_document(d: dict) -> dict:
    checks = [
        {"check": "title_found", "ok": bool(d["title"])},
        {"check": "reporting_year_found", "ok": d["reportingYear"] is not None},
    ]
    return {"passed": all(x["ok"] for x in checks), "checks": checks}


def analyze_pdf(path: str | Path, url: str | None = None, now: datetime | None = None, source: dict | None = None,
                derive_start: bool = False) -> dict:
    """Extract everything from one PDF on disk. `url` (if known) helps find the company name."""
    now = now or datetime.now(timezone.utc)
    path = Path(path)
    try:
        document = extract_document(path, url, derive_start)
        certificate = extract_certificate(path) if looks_like_certificate(document) else None
    except Exception as error:
        raise FetchError(f"The PDF could not be read: {error}", 422)

    result = {"source": source or {"fileName": path.name}, "kind": "certificate" if certificate else "document"}
    if certificate:
        certificate.pop("text", None)
        result["certificate"] = certificate
        name = certificate["organization"]["name"]
        if name:  # a certificate states its holder outright, which beats guessing from the URL
            document["company"] = {"name": name, "shortName": None, "source": "certificate", "confidence": "high", "candidates": []}
        result["validation"] = validate_certificate(certificate, now)
    result["document"] = document
    if not certificate:
        result["validation"] = validate_document(document)
    return result


def _worth_searching(error: FetchError) -> bool:
    """A server refusal or a non-PDF page says nothing about whether the report exists, so look for it on the company's site."""
    text = str(error)
    return "The server answered HTTP" in text or "did not return a PDF" in text


def process(url: str, now: datetime | None = None, discover: bool = True, derive_start: bool = False) -> dict:
    """Download a PDF from a URL (with SSRF protection) and extract everything from it.

    If the link fails, the company's own website is searched for the report before giving up (discover=False turns that off).
    """
    with tempfile.TemporaryDirectory() as tmp:
        try:
            path, fetched = download(url, tmp)
            return analyze_pdf(path, url, now, {**url_metadata(url), **fetched}, derive_start)
        except FetchError as error:
            if not (discover and _worth_searching(error)):
                raise
            try:
                path, fetched, official = discover_report(url, tmp)
            except FetchError as search_error:
                raise FetchError(f"{error} {search_error}", 403 if search_error.status == 403 else error.status)
            source = {**url_metadata(url), **fetched, "requestedUrl": url, "resolvedUrl": official, "originalError": str(error)}
            return analyze_pdf(path, url, now, source, derive_start)


# ======================================================================================================================
# 10. SPREADSHEET, JSON, MARKDOWN, MONGODB AND THE COMMAND LINE
# ======================================================================================================================

#!/usr/bin/env python3



FIELDS = [("companyName", "Company name"), ("country", "Country"), ("city", "City"),
          ("authorOrIssuer", "Author or issuer"), ("authorOrIssuerRole", "Author / issuer"),
          ("reportTitle", "Title of report"), ("reportingPeriod", "Reporting period"),
          ("startDate", "Start date"), ("endDate", "End date")]
FONT = "Arial"
CONTRACT_KEYS = ["url", "companyName", "country", "city", "authorOrIssuer", "authorOrIssuerRole", "reportTitle", "startDate", "endDate"]


def is_url(text: str) -> bool:
    return text.lower().startswith(("http://", "https://"))


def gather(sources: list[str], urls_file: str | None, recursive: bool, file_urls: dict[str, str] | None = None) -> list[tuple]:
    """Turn the command line into a list of ("file" | "url", value, address the file was published at or None).

    file_urls maps a downloaded PDF to the URL it came from (--file-url): a URL that is also in the list is read from that
    file instead of being fetched, in the same position, so a site that refuses automated downloads can still be covered.
    """
    by_url = {url: str(Path(path).expanduser()) for path, url in (file_urls or {}).items()}
    items: list[tuple] = []
    for source in sources:
        if is_url(source):
            items.append(("file", by_url.pop(source), source) if source in by_url else ("url", source, None))
            continue
        path = Path(source).expanduser()
        if path.is_dir():
            found = sorted(path.rglob("*") if recursive else path.glob("*"))
            items += [("file", str(p), None) for p in found if p.is_file() and p.suffix.lower() == ".pdf"]
        elif path.is_file():
            items.append(("file", str(path), None))
        else:
            sys.exit(f"Not found: {source}")
    if urls_file:
        for line in Path(urls_file).expanduser().read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                url = line.strip()
                items.append(("file", by_url.pop(url), url) if url in by_url else ("url", url, None))
    items += [("file", path, url) for url, path in by_url.items()]  # mapped files whose URL was not in the list
    return items


def extract_one(kind: str, value: str, published_at: str | None = None, derive_start: bool = False) -> dict:
    """published_at: for a PDF file, the address it was published at (helps find the company; becomes the record's url)."""
    entry = {"url": value if kind == "url" else published_at, "requestedUrl": None, "file": value if kind == "file" else None}
    try:
        result = process(value, derive_start=derive_start) if kind == "url" else analyze_pdf(value, published_at, derive_start=derive_start)
        resolved = (result.get("source") or {}).get("resolvedUrl")
        if resolved:  # the link given failed, the report was found on the company's site: that address is the one that was read
            entry.update(url=resolved, requestedUrl=value)
        summary = summarize(result)
        if kind == "file" and published_at:
            summary["notes"] = ["read from the PDF file supplied; url is the address it was published at"] + summary["notes"]
        return {**entry, "status": "read", **summary}
    except Exception as error:  # one bad PDF must not stop the other 26
        return {**entry, "status": "not read", **{k: None for k, _ in FIELDS}, "notes": [str(error) or error.__class__.__name__]}


def to_contract(entry: dict) -> dict:
    """One record in the MongoDB data contract. A local PDF is identified by its file:// address."""
    doc = {key: entry[key] for key in CONTRACT_KEYS if key != "url"}
    url = entry["url"] or Path(entry["file"]).expanduser().resolve().as_uri()
    return {"url": url, **doc}


def write_mongo(entries: list[dict], collection) -> dict:
    """Upsert every report that was read, keyed on url (running it again updates instead of duplicating)."""
    docs = [to_contract(e) for e in entries if e["status"] == "read"]
    collection.create_index("url", unique=True)
    inserted = updated = 0
    for doc in docs:
        result = collection.replace_one({"url": doc["url"]}, doc, upsert=True)
        inserted += result.upserted_id is not None
        updated += result.upserted_id is None and result.modified_count > 0
    return {"written": len(docs), "inserted": inserted, "updated": updated, "skipped": len(entries) - len(docs)}


def _md(value) -> str:
    return "—" if value in (None, "", []) else str(value).replace("|", "\\|").replace("\n", " ")


def to_markdown(entries: list[dict]) -> str:
    read = sum(e["status"] == "read" for e in entries)
    out = ["# Report metadata", "",
           f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by `extract_metadata.py`. {read} of {len(entries)} PDFs were read.", "",
           "| # | Company name | Country | City | Author or issuer | Title of report | Reporting period | Start date | End date |",
           "|---|---|---|---|---|---|---|---|---|"]
    for i, e in enumerate(entries, 1):
        who = f"{e['authorOrIssuer']} ({e['authorOrIssuerRole']})" if e["authorOrIssuer"] else None
        out.append("| " + " | ".join([str(i), _md(e["companyName"]), _md(e["country"]), _md(e["city"]), _md(who),
                                       _md(e["reportTitle"]), _md(e["reportingPeriod"]), _md(e["startDate"]), _md(e["endDate"])]) + " |")
    out += ["", "## Sources and notes", ""]
    for i, e in enumerate(entries, 1):
        out.append(f"{i}. `{e['url'] or e['file']}`" + (f" (requested: `{e['requestedUrl']}`)" if e["requestedUrl"] else ""))
        for note in e["notes"]:
            out.append(f"   - {note}")
    out += ["", "Reporting period is the period as written in the report. Start and end dates are given only when the report states them; "
                "an empty date means it is not stated. A note explains anything missing."]
    return "\n".join(out) + "\n"


def to_xlsx(entries: list[dict], path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Metadata"
    header = ["#", "URL", "Requested URL (if the link failed)", "File", "Status"] + [label for _, label in FIELDS] + ["Notes"]
    ws.append(header)
    for i, e in enumerate(entries, 1):
        row = [i, e["url"], e["requestedUrl"], e["file"], e["status"]]
        for key, _ in FIELDS:
            value = e[key]
            row.append(date.fromisoformat(value) if key in ("startDate", "endDate") and value else value)
        row.append("; ".join(e["notes"]) or None)
        ws.append(row)
    col = {name: i for i, name in enumerate(header, 1)}
    widths = {"#": 5, "URL": 45, "Requested URL (if the link failed)": 40, "File": 40, "Status": 10, "Company name": 28, "Country": 16, "City": 16, "Author or issuer": 28,
              "Author / issuer": 11, "Title of report": 38, "Reporting period": 26, "Start date": 12, "End date": 12, "Notes": 60}
    wrap = {col[n] for n in ("URL", "Requested URL (if the link failed)", "File", "Company name", "Title of report", "Reporting period", "Notes")}
    for cell in ws[1]:
        cell.font = Font(name=FONT, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F3864")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.font = Font(name=FONT, size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=cell.column in wrap)
            if cell.column in (col["Start date"], col["End date"]) and cell.value:
                cell.number_format = "yyyy-mm-dd"
    for name, i in col.items():
        ws.column_dimensions[get_column_letter(i)].width = widths[name]
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    status = get_column_letter(col["Status"])
    notes = wb.create_sheet("Notes")
    for label, value in [
        ("Generated", f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by extract_metadata.py"),
        ("PDFs listed", "=COUNT(Metadata!A2:A2000)"),
        ("PDFs read", f'=COUNTIF(Metadata!{status}2:{status}2000,"read")'),
        ("PDFs not read", f'=COUNTIF(Metadata!{status}2:{status}2000,"not read")'),
        ("Author / issuer", "'author' = the author named in the PDF; 'issuer' = the company (or, for certificates, the certification body) that published it."),
        ("Reporting period", "The period as written in the report (for example 'April 1, 2024 - March 31, 2025' or 'FY2023'). If the report states no period but is plainly for one year "
         "(the year is in its title and recurs through the text, and is at least as frequent as any other year), that year is given (for example '2024') "
         "and the Notes column says so; no start or end date is derived from it. Otherwise empty."),
        ("Start / end date", "Taken from the report. Filled when it gives (1) a full range with both dates, (2) whole months (April 2022 to March 2023 = 1 April 2022 to 31 March 2023), "
         "or (3) a named calendar year (1 January to 31 December). (2) and (3) are noted in the Notes column. A report that states only a year end "
         "('year ended 31 December 2023') gets an end date and NO start date. Nothing else is inferred; an empty date means the report does not state it."),
        ("Country / city", "The company's base, from an address block or a 'headquartered in' sentence in the report; the web address or VAT prefix is used only as a fallback and is noted."),
        ("Notes column", "Empty means every value was read directly from the report. A note flags anything uncertain or missing."),
    ]:
        notes.append([label, value])
    for row in notes.iter_rows():
        row[0].font = Font(name=FONT, bold=True, size=10)
        row[1].font = Font(name=FONT, size=10)
        row[1].alignment = Alignment(wrap_text=True, vertical="top")
        row[0].alignment = Alignment(vertical="top")
    notes.column_dimensions["A"].width = 18
    notes.column_dimensions["B"].width = 110
    wb.save(path)


def main(argv: list[str] | None = None) -> int:
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)  # damaged PDFs would otherwise spam the console
    ap = argparse.ArgumentParser(description="Extract metadata from PDF reports/certificates into JSON, Excel and Markdown.")
    ap.add_argument("sources", nargs="*", help="PDF files, folders of PDFs, or http(s) URLs")
    ap.add_argument("--urls", metavar="FILE", help="text file with one URL per line (# starts a comment)")
    ap.add_argument("-o", "--out", default="metadata", metavar="BASE", help="output path without extension (default: metadata)")
    ap.add_argument("-r", "--recursive", action="store_true", help="also look in sub-folders of a folder")
    ap.add_argument("--file-url", action="append", default=[], metavar="PDF=URL",
                    help="a downloaded PDF and the URL it came from (repeatable); used instead of fetching that URL")
    ap.add_argument("--derive-year-start", action="store_true",
                    help="when a report states only a year end (\"year ended 31 December 2023\"), assume the year began a year earlier "
                         "(off by default: the start date is then left empty)")
    ap.add_argument("--mongo", action="store_true", help="also write the records to MongoDB (connection string from $MONGODB_URI)")
    ap.add_argument("--mongo-uri", metavar="URI", help="MongoDB connection string (implies --mongo)")
    ap.add_argument("--mongo-db", default=os.getenv("MONGODB_DB", "portfolio"), help="database name (default: portfolio, or $MONGODB_DB)")
    ap.add_argument("--mongo-collection", default=os.getenv("MONGODB_COLLECTION", "report_metadata"),
                    help="collection name (default: report_metadata, or $MONGODB_COLLECTION)")
    args = ap.parse_args(argv)

    mongo_uri = args.mongo_uri or (os.getenv("MONGODB_URI") if args.mongo else None)
    if (args.mongo or args.mongo_uri) and not mongo_uri:
        ap.error("--mongo needs a connection string: set $MONGODB_URI or pass --mongo-uri")
    file_urls = {}
    for pair in args.file_url:
        path, _, url = pair.rpartition("=")
        if not path or not is_url(url) or not Path(path).expanduser().is_file():
            ap.error(f"--file-url needs an existing PDF and a URL, as PDF=URL (got: {pair})")
        file_urls[path] = url
    items = gather(args.sources, args.urls, args.recursive, file_urls)
    if not items:
        ap.error("nothing to do: give PDF files, a folder, URLs, or --urls FILE")
    entries = []
    for n, (kind, value, published_at) in enumerate(items, 1):
        entry = extract_one(kind, value, published_at, args.derive_year_start)
        entries.append(entry)
        label = Path(value).name if kind == "file" else value
        print(f"[{n}/{len(items)}] {entry['status']:8} {label[:70]}" + (f"  ->  {entry['companyName']}" if entry["companyName"] else ""), flush=True)

    base = Path(args.out)
    base.parent.mkdir(parents=True, exist_ok=True)
    base.with_suffix(".json").write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
    to_xlsx(entries, base.with_suffix(".xlsx"))
    base.with_suffix(".md").write_text(to_markdown(entries), encoding="utf-8")
    contract = [to_contract(e) for e in entries if e["status"] == "read"]
    base.with_suffix(".mongo.json").write_text(json.dumps(contract, indent=2, ensure_ascii=False), encoding="utf-8")
    read = sum(e["status"] == "read" for e in entries)
    print(f"\n{read} of {len(entries)} read. Wrote {base.with_suffix('.json')}, {base.with_suffix('.xlsx')}, {base.with_suffix('.md')}, "
          f"{base.with_suffix('.mongo.json')}")
    if mongo_uri:
        from pymongo import MongoClient

        with MongoClient(mongo_uri, serverSelectionTimeoutMS=15000) as client:
            summary = write_mongo(entries, client[args.mongo_db][args.mongo_collection])
        print(f"MongoDB {args.mongo_db}.{args.mongo_collection}: {summary['inserted']} inserted, {summary['updated']} updated, "
              f"{summary['skipped']} not written (could not be read)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
