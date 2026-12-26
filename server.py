#!/usr/bin/env python3
"""
NASA APOD viewer - tiny stdlib-only server.

Why this exists
---------------
The classic APOD endpoint (api.nasa.gov/planetary/apod) uses the shared
DEMO_KEY, limited to 30 requests/hour and 50/day per IP, and has been
returning upstream timeouts from many networks. NASA now publishes the
same pictures at science.nasa.gov/wp-json/wp/v2/apod-basic/YYMMDD which
needs *no* API key and is CORS-open.

This server:
  * serves index.html (the viewer), and
  * proxies  GET /api/apod?date=YYYY-MM-DD  ->  that new endpoint,
    normalising the response and caching it on disk.
Past dates never change, so they are cached forever; "today" is cached
for one hour. If NASA is unreachable but a cached copy exists, the stale
copy is served instead of an error. The user's own optional API key is
never sent to (or stored by) this server - the browser only uses it,
directly, for the classic api.nasa.gov fallback.

Run:  python3 server.py [port]        (default 8000, binds 0.0.0.0)
"""

import datetime
import html as html_lib
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "index.html"
CACHE_DIR = ROOT / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

APOD_START = datetime.date(1995, 6, 16)
UPSTREAM = "https://science.nasa.gov/wp-json/wp/v2/apod-basic/{code}"
TODAY_TTL_SECONDS = 3600

_lock = threading.Lock()


def today_utc() -> datetime.date:
    return datetime.datetime.now(datetime.timezone.utc).date()


def yymmdd(d: datetime.date) -> str:
    return f"{d.year % 100:02d}{d.month:02d}{d.day:02d}"


def _video_embed_from_html(text: str):
    """Find a YouTube/Vimeo embed URL in article HTML or explanation links."""
    if not text:
        return None
    m = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', text, re.I)
    if m:
        src = html_lib.unescape(m.group(1).strip())
        if src.startswith("//"):
            src = "https:" + src
        return src
    for href in re.findall(r'href=["\']([^"\']+)["\']', text):
        href = html_lib.unescape(href)
        m = re.search(r"youtube\.com/watch\?v=([\w-]{6,})", href)
        if m:
            return f"https://www.youtube.com/embed/{m.group(1)}"
        m = re.search(r"youtu\.be/([\w-]{6,})", href)
        if m:
            return f"https://www.youtube.com/embed/{m.group(1)}"
        m = re.search(r"vimeo\.com/(\d+)", href)
        if m:
            return f"https://player.vimeo.com/video/{m.group(1)}"
    return None


# Many older APODs (especially 1995-2001) have hdurl = a generic NASA
# "news-thumbnail.png" placeholder instead of the real picture. The real
# image is still linked in the article HTML (basic_html) as
#   <a href="REAL_IMAGE"> <IMG SRC="REAL_IMAGE" ...>
# so we recover it from there.
_PLACEHOLDER_MARKERS = ("news-thumbnail.png", "news-thumbnail", "/placeholder")
_IMAGE_EXT_RE = r"\.(?:jpg|jpeg|png|gif)"


def _is_bad_image_url(u) -> bool:
    """True only for URLs that are certainly NOT the real picture."""
    if not u or not isinstance(u, str):
        return True
    low = u.lower()
    if any(m in low for m in _PLACEHOLDER_MARKERS):
        return True
    if not (low.startswith("http://") or low.startswith("https://")):
        return True
    return False


def _canonical_asset_url(u):
    if not u:
        return None
    u = html_lib.unescape(str(u).strip())
    if u.startswith("//"):
        u = "https:" + u
    elif not (u.startswith("http://") or u.startswith("https://")):
        u = urljoin("https://science.nasa.gov/apod/", u)
    # dynamicimage variant -> the direct DAM file, without resize query params
    if "/dynamicimage/assets/" in u:
        u = re.sub(
            r"^https://assets\.science\.nasa\.gov/dynamicimage/assets/",
            "https://assets.science.nasa.gov/content/dam/",
            u,
        )
        u = u.split("?")[0].split("#")[0]
    return u


def _featured_image_from_html(text: str):
    """Extract the featured image (full-size link) from APOD article HTML."""
    if not text:
        return None

    def _ok(u):
        u = _canonical_asset_url(u)
        if _is_bad_image_url(u):
            return None
        if (
            "/cds/apod/" in u
            or "assets.science.nasa.gov" in u
            or "apod.nasa.gov/apod/image" in u
        ):
            return u
        return None

    # 1) <a href="IMAGE"> <IMG SRC="...">  (the classic featured-picture markup)
    m = re.search(
        r'<a\s+href=["\']([^"\']+' + _IMAGE_EXT_RE + r')["\'][^>]*>\s*<img[^>]+src=["\']([^"\']+)["\']',
        text,
        re.I | re.S,
    )
    if m:
        return _ok(m.group(1)) or _ok(m.group(2))
    # 2) first <IMG SRC="..."> in the article that points at an APOD asset
    for src in re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', text, re.I):
        got = _ok(src)
        if got:
            return got
    # 3) first image href under the APOD asset tree
    for href in re.findall(r'href=["\']([^"\']+' + _IMAGE_EXT_RE + r')["\']', text, re.I):
        got = _ok(href)
        if got:
            return got
    return None


def _looks_like_big(u) -> bool:
    if not u:
        return False
    base = u.split("?")[0].rsplit("/", 1)[-1].lower()
    return any(
        t in base
        for t in ("_big", "-big", "big.", "_large", "-large", "large.", "highres", "_hi.")
    )


def _cached_entry_is_bad(data) -> bool:
    if not isinstance(data, dict):
        return True
    if (data.get("media_type") or "image").lower() == "image":
        return _is_bad_image_url(data.get("image_url"))
    return False


def normalize(d: dict) -> dict:
    """Map the science.nasa.gov payload onto one canonical shape."""
    media = (d.get("media_type") or "image").strip().lower()
    hd = _canonical_asset_url(d.get("hdurl")) if d.get("hdurl") else None
    featured = _featured_image_from_html(d.get("basic_html", ""))
    embed = None
    if media == "video":
        embed = _video_embed_from_html(d.get("basic_html", "")) or _video_embed_from_html(
            d.get("explanation", "")
        )

    extracted = False
    if media == "image":
        display = hd if (hd and not _is_bad_image_url(hd)) else featured
        full = display
        if featured and not _is_bad_image_url(featured):
            if _is_bad_image_url(hd):
                full = featured
                extracted = True
            elif _looks_like_big(featured) and not _looks_like_big(hd):
                full = featured
        image_url = display or full
        hd_url = full or display
        thumbnail_url = image_url
    else:  # video: hdurl is the poster frame
        thumbnail_url = hd if (hd and not _is_bad_image_url(hd)) else featured
        if _is_bad_image_url(hd) and featured:
            extracted = True
        image_url = None
        hd_url = hd if not _is_bad_image_url(hd) else featured

    return {
        "date": d.get("date"),
        "title": d.get("title") or "Untitled",
        "explanation_html": d.get("explanation") or "",
        "credit_html": d.get("credit") or d.get("copyright") or "",
        "alt": d.get("alt") or "",
        "media_type": media,
        "image_url": image_url,
        "hd_url": hd_url,
        "thumbnail_url": thumbnail_url,
        "page_url": d.get("permalink") or d.get("url") or "https://science.nasa.gov/apod/",
        "video_embed": embed,
        "featured_image_extracted": extracted,
        "source": "science.nasa.gov",
    }


CACHE_VERSION = "v2"  # bumped when the normaliser changes (old files are ignored)


def cache_paths(d: datetime.date):
    return CACHE_DIR / f"{d.isoformat()}.{CACHE_VERSION}.json"


def _cache_fresh(d: datetime.date, path: Path) -> bool:
    if d < today_utc():
        return path.exists()  # published pictures never change
    if not path.exists():
        return False
    age = datetime.datetime.now(datetime.timezone.utc).timestamp() - path.stat().st_mtime
    return age < TODAY_TTL_SECONDS


def fetch_upstream(d: datetime.date) -> dict:
    url = UPSTREAM.format(code=yymmdd(d))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (NASA-APOD-viewer; +science.nasa.gov/apod)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    if isinstance(payload, list):  # defensive: endpoint normally returns an object here
        if not payload:
            raise urllib.error.HTTPError(url, 404, "APOD not found", {}, None)
        payload = payload[0]
    return normalize(payload)


class Handler(BaseHTTPRequestHandler):
    server_version = "NasaApodViewer/1.0"

    # --- helpers ---------------------------------------------------------
    def log_message(self, fmt, *args):  # concise logs in the preview panel
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))
        sys.stdout.flush()

    def _send_json(self, obj, status=200, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    # --- routes ----------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                body = INDEX.read_bytes()
            except FileNotFoundError:
                self._send_json({"error": "index.html not found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/favicon.ico":
            svg = (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
                b'<circle cx="32" cy="32" r="30" fill="#0b1026"/>'
                b'<circle cx="24" cy="26" r="3" fill="#fff"/>'
                b'<circle cx="42" cy="20" r="2" fill="#fff"/>'
                b'<circle cx="44" cy="40" r="2.5" fill="#ffd9a0"/>'
                b'<circle cx="30" cy="34" r="9" fill="none" stroke="#7dd3fc" stroke-width="3"/>'
                b"</svg>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(svg)))
            self.end_headers()
            self.wfile.write(svg)
            return

        if path == "/api/health":
            cached = len(list(CACHE_DIR.glob(f"*.{CACHE_VERSION}.json")))
            self._send_json(
                {
                    "ok": True,
                    "upstream": "science.nasa.gov/wp-json/wp/v2/apod-basic",
                    "today_utc": today_utc().isoformat(),
                    "cached_dates": cached,
                }
            )
            return

        if path == "/api/apod":
            self._handle_apod(parse_qs(parsed.query))
            return

        self._send_json({"error": "not_found", "path": path}, 404)

    def _handle_apod(self, query):
        raw = (query.get("date") or [""])[0]
        force = (query.get("force") or [""])[0] in ("1", "true")
        try:
            d = datetime.datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            self._send_json({"error": "invalid_date", "detail": "Use ?date=YYYY-MM-DD"}, 400)
            return
        if d < APOD_START:
            self._send_json(
                {"error": "before_apod_start", "detail": f"APOD began on {APOD_START.isoformat()}"},
                400,
            )
            return
        # Allow a little slack for time zones (e.g. IST is ahead of UTC);
        # if NASA has not published that date yet we simply relay its 404.
        if d > today_utc() + datetime.timedelta(days=2):
            self._send_json({"error": "future_date", "detail": "That date is in the future"}, 400)
            return

        path = cache_paths(d)

        if not force and _cache_fresh(d, path):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not _cached_entry_is_bad(data):
                    self._serve_apod(data, d, "HIT")
                    return
                # placeholder-era cache entry -> fall through and refetch
            except Exception:
                pass  # corrupt cache -> refetch below

        try:
            with _lock:
                data = fetch_upstream(d)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                tmp.replace(path)
            self._serve_apod(data, d, "MISS")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                self._send_json(
                    {"error": "no_apod_for_date", "date": d.isoformat(),
                     "detail": "NASA published no APOD picture for this date."},
                    404,
                )
            elif path.exists() and not _cached_entry_is_bad(
                json.loads(path.read_text(encoding="utf-8"))
            ):
                self._serve_apod(json.loads(path.read_text(encoding="utf-8")), d, "STALE")
            else:
                self._send_json(
                    {"error": "upstream_unavailable", "detail": f"NASA returned HTTP {e.code}"},
                    502,
                )
        except Exception as e:  # timeouts, DNS, connection resets, bad JSON...
            if path.exists():
                try:
                    cached = json.loads(path.read_text(encoding="utf-8"))
                    if not _cached_entry_is_bad(cached):
                        self._serve_apod(cached, d, "STALE")
                        return
                except Exception:
                    pass
            self._send_json(
                {"error": "upstream_unavailable", "detail": str(e)[:200]},
                502,
            )

    def _serve_apod(self, data, d, cache_status):
        max_age = "public, max-age=86400" if d < today_utc() else "no-cache"
        self._send_json(data, 200, extra={"X-Cache": cache_status, "Cache-Control": max_age})


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"NASA APOD viewer running at http://0.0.0.0:{port}/  (cache: {CACHE_DIR})", flush=True)
    print("Upstream (no key needed): " + UPSTREAM.format(code="YYMMDD"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
