# NASA APOD viewer — fixed & rebuilt

**Problem you saw:** `Could not load (rate limit or offline). Add your own free key…`

## Why it happened

The old-style APOD app calls `https://api.nasa.gov/planetary/apod` with the shared `DEMO_KEY`.
That demo key is limited to **30 requests per IP per hour and 50 per day** — a few page
refreshes, date-hopping clicks, or other people on the same network exhaust it, and the app
can then only show a dead-end error. (When tested on 2026-12-26, the classic endpoint was
also returning upstream timeouts/503s, while NASA's current endpoint responded instantly.)

## The fix (what this app does differently)

1. **No key needed for everyday use.** It reads the same pictures from NASA's current APOD
   endpoint — `https://science.nasa.gov/wp-json/wp/v2/apod-basic/YYMMDD` (e.g. `…/261226`
   for 2026-12-26) — which is keyless and allows browser requests (CORS-open).
2. **Caching everywhere.** A picture for a past date never changes, so it is cached forever:
   in the server's `cache/` folder and in your browser's `localStorage`. Revisits cost
   zero NASA requests.
3. **Sensible fallbacks, in order:** browser cache → local viewer server (disk-cached) →
   direct `science.nasa.gov` → classic `api.nasa.gov` (your own key if you add one, else
   `DEMO_KEY`) → embedded cached samples (captured 2026-12-26), always labelled.
   The page is never blank, and every failure mode (404 gap date, 429 rate limit, offline)
   gets a plain-English message with a next step.
4. **Your own free key is optional.** If you add one in the viewer's ⚙ panel it's stored
   only in your browser, sent only to api.nasa.gov, and used only for that last-resort
   fallback (personal keys allow 1,000 requests/hour vs DEMO_KEY's 30/hour per IP).
   Get one free in ~1 minute at <https://api.nasa.gov/> — NASA emails it to you.
   Never publish a personal key in public code/screenshots.

## Older dates (1995–2001) & "full resolution"

For many early APODs NASA's current endpoint returns a generic
`news-thumbnail.png` **placeholder** instead of the real picture — that was the
"no picture / full resolution doesn't work" bug for 1990s dates. The real image is
still linked inside each article's HTML, so the viewer (both `server.py` and the
browser code) now recovers it from there whenever the main image field is the
placeholder, and prefers a `_big`/`-large` variant when one is linked.

Two cache generations were also invalidated so stale placeholder copies can't
resurface: server cache files are now `cache/YYYY-MM-DD.v2.json` (and a cached
placeholder entry is always refetched), and the browser cache key moved from
`apod_cache_v2:` to `apod_cache_v3:`. The caption under a recovered picture says so,
and shows the original file's pixel size — note many 1990s APODs were published as
small GIFs (e.g. the very first APOD, 1995-06-16, is a 204×204 GIF); that file *is*
the complete original, there is no larger version.

## Features

- Today's picture, prev/next day, date picker (1995-06-16 → today), random picture
- Image and video APODs (YouTube/Vimeo embeds are extracted and played inline)
- Full-resolution link, original NASA page link, copy-link button, `?date=YYYY-MM-DD` URLs
- "Around this date" strip of the previous 6 days
- Keyboard: `←`/`→` previous/next day, `R` random, `T` today
- Live status pill: Live / Cached / Cached sample / Rate-limited

## Run it

With the caching server (recommended — this is what the live preview uses):

```bash
cd nasa-apod
python3 server.py 8000        # http://localhost:8000/
curl http://localhost:8000/api/health
curl "http://localhost:8000/api/apod?date=2026-12-26"
```

Or just open `index.html` directly in a browser — it then skips the server and talks to
`science.nasa.gov` straight from the browser, with the same fallbacks.

## Files

| File | What it is |
|---|---|
| `index.html` | The whole viewer (inline CSS/JS, no CDN dependencies; embedded offline samples) |
| `server.py` | Stdlib-only server: serves the viewer + `/api/apod` proxy with disk caching |
| `cache/` | One JSON per date fetched through the server (safe to delete anytime) |
| `samples.json` | Readable copy of the embedded offline samples |

Data & images: NASA / Science Mission Directorate. Unofficial educational viewer — the
original APOD is at <https://science.nasa.gov/apod/>.
