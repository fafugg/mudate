# Mudate — Documentation

## Table of Contents

1. [Why Mudate?](#why-mudate)
2. [Getting Started](#getting-started)
3. [Usability Guide](#usability-guide)
4. [Integrations](#integrations)
5. [Architecture](#architecture)
6. [Folder Structure](#folder-structure)
7. [Main Functions](#main-functions)
8. [Testing](#testing)

---

## Why Mudate?

Finding a home is not a single moment — it's a process that can stretch over weeks or months. Existing real estate sites like Zonaprop and Argenprop are built for sellers and for the first step of that journey: discovery. Once you've found a listing you like, you're on your own. There's no way to compare two properties side by side, no place to leave yourself a note about why you liked or disliked something, no way to track whether a price dropped since you last checked, and no way to see all the properties you're considering on a map at once.

Mudate solves the entire lifecycle:

- **Discovery** — scrape listings in bulk from a filtered search URL, without clicking through pages manually.
- **Tracking** — every price change is recorded automatically. You always know whether a property got cheaper or more expensive since you first saw it.
- **Organization** — mark properties as *Interesting*, *Contact*, *Unsure*, or *Discard*. Leave notes. Filter by any combination of criteria. Hide removed listings.
- **Comparison** — sort and filter by price, size, rooms, price-per-m², neighbourhood, and more in a single table.
- **Mapping** — see every property you're considering on an interactive map with one click.
- **Persistence** — your data survives browser refreshes, new tabs, and sessions. Everything is saved server-side.

Mudate is designed to be self-hosted: you control your data, and nothing is sent to any third-party analytics service.

It supports four Argentine real estate portals: **Zonaprop**, **Argenprop**, **MercadoLibre**, and **Remax**. Each session can combine multiple search engines, and properties found across different engines are automatically deduplicated.

---

## Getting Started

### Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Mac/Windows) or Docker Engine (Linux), **or** Python 3.11+.

---

### Option A — Docker (recommended)

```bash
git clone https://github.com/YOUR_USERNAME/mudate.git
cd mudate
docker compose up
```

Open **http://localhost:8010**.

Data is stored in `./data/db.json` on your machine and survives container restarts.

**Useful commands:**

```bash
docker compose up -d          # run in the background
docker compose logs -f        # follow logs
docker compose down           # stop
docker compose up --build     # rebuild after a code change
```

---

### Option B — Manual (Python 3.11+)

```bash
git clone https://github.com/YOUR_USERNAME/mudate.git
cd mudate/backend

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -r requirements.txt
playwright install --with-deps chromium   # also installs the distro's libraries

uvicorn main:app --host 0.0.0.0 --port 8010 --reload
```

> `--with-deps` is what resolves the system package names for you. Installing
> manually is error-prone — on Debian 11/12 and Raspberry Pi OS the ALSA
> library is `libasound2`, while Ubuntu 24.04+ and Debian 13 call it
> `libasound2t64`.

Open **http://localhost:8010**.

---

### Configuration

All settings are passed as environment variables.

| Variable | Default | Description |
|---|---|---|
| `DB_PATH` | `../db.json` | Path to the JSON database file |
| `GEOAPIFY_API_KEY` | *(empty)* | Optional Geoapify fallback. Free plan: 3,000 credits/day with attribution. |
| `OPENCAGE_API_KEY` | *(empty)* | Optional OpenCage fallback; its free trial is for testing only. |
| `NOMINATIM_URL` | *(empty)* | Optional self-hosted or third-party Nominatim search endpoint. Public OSMF Nominatim is not used for automated jobs. |
| `PLAYWRIGHT_HEADLESS` | *(auto)* | `1` forces headless, `0` forces headed. Zonaprop defaults to **headed** mode unless Docker is detected (`/.dockerenv`), because a real window bypasses Cloudflare more reliably. On a machine without a display — Raspberry Pi, NAS, VPS — set `PLAYWRIGHT_HEADLESS=1` in the process environment, otherwise Chromium tries to open a window and exits |
| `PLAYWRIGHT_START_VISIBLE` | *(empty)* | `1` shows the headed Zonaprop window. By default it opens off-screen and is minimized immediately, so a local or scheduled run never appears or steals focus |

**With Docker**, create a `.env` file next to `docker-compose.yml`:

```env
OPENCAGE_API_KEY=your_key_here
```

**Manually**, prefix the command:

```bash
OPENCAGE_API_KEY=your_key_here uvicorn main:app --host 0.0.0.0 --port 8010
```

---

## Usability Guide

### 1. Log in

Enter any username on the login screen. No password is required — usernames exist only to separate data between multiple people sharing the same instance. A new user must enter a country before continuing; existing users missing a country are prompted to add one. Change it later from the sessions menu.

### 2. Create a search

Click **Nueva búsqueda**, enter the required province, and paste a Zonaprop, Argenprop, MercadoLibre, or Remax search URL. For example:

```
/inmuebles-venta-palermo-capital-federal-argentina.html
```

You can also give the search a custom label to identify it later. The source editor lets you correct the province. The country and province are mandatory geocoding constraints; Argentina's provinces are currently supported.

### 3. Run the scraper

Click **Actualizar**. The scraper runs in the background and populates the table with all listings that match your filter. A progress bar shows how many pages have been processed.

You can cancel a run mid-way and the results scraped so far will be saved.

### 4. Review listings

| Action | How |
|---|---|
| Change review status | Use the dropdown on each row (*A revisar*, *Interesante*, *En duda*, *Contactar*, *Descartada*) |
| Leave a note | Open the detail panel (🔍 icon) and type in the Notes field |
| See price history | Open the detail panel — previous prices are listed with timestamps |
| See original date & age | Open the detail panel → **Fechas** shows *Antigüedad* (days) and *Re-publicaciones* (🔁); *Publicado originalmente* appears only when it differs from the current *Publicado* date |
| View photos | Open the detail panel and click any image, or press ← → to browse |
| See the original listing | Click the ↗ icon on any row |

### 5. Filter and sort

- **Revisión** — filter by review status.
- **Tipo** — filter by property type (house, apartment, PH, etc.).
- **Estado** — show active listings, removed listings, or all.
- **Precio máx.** — hide listings above a price threshold.
- **Dirección** — fuzzy text search on the address field.
- **Inmobiliaria** — fuzzy text search on the real estate agency name.
- Click any column header to sort.

On mobile, extra filters collapse under a **Filtros** toggle button. The Tabla/Mapa switch is always visible.

### 6. Map view

Click **Mapa**. Addresses are geocoded automatically when needed. A session shows pins only if their coordinates are inside its selected province according to the bundled Georef/IGN boundaries; outside or unverifiable coordinates remain stored but are hidden. **Ver todo** continues to display all pins, with a warning for unverified locations. Buenos Aires province and CABA are distinct. Province membership does not establish exact address accuracy.

If an address fails to geocode, you can enter a corrected address manually in the detail panel and click **Geocodificar** to retry.

#### Selecting multiple pins (desktop only)

**Ctrl**+click (or **Cmd**+click on macOS) a pin to add it to a selection instead of opening the detail panel; Ctrl+click it again to remove it. Selected pins keep their review color and gain a blue ring and a larger radius.

To select a whole area at once, **Ctrl+drag** (or **Cmd+drag**) on the map: a dashed blue rectangle follows the pointer and, on release, every pin whose centre falls inside it is added to the selection — the same rubber-band gesture as dragging a box on the Windows desktop. The selection is additive, like Ctrl+click, so consecutive boxes accumulate; use **Limpiar** or **Esc** to start over. Dragging without the modifier still pans the map as usual, a drag never zooms, and a drag of only a few pixels (a jittery Ctrl+click) is ignored so it cannot wipe out an intended click. Pressing **Esc** while the rectangle is being drawn cancels just that drag and leaves the existing selection untouched.

Only pins that pass the active filters can be selected, so the box respects whatever you have filtered on screen. While one or more pins are selected, the bulk-action bar appears above the map:

- **Revisión** — batch-apply a review status to every selected property; pins recolor immediately and a toast confirms the count.
- **Comparar** — open the side-by-side comparison modal (2–5 properties).
- **Todo lo visible** — add every pin inside the current viewport to the selection.
- **Limpiar** or **Esc** — clear the selection.

The selection is shared with the table view: properties selected on the map appear as checked rows in the table and vice versa. Touch devices always open the detail panel on tap, and the modifier paths ignore touch-origin events; the box gesture needs a real Ctrl/Cmd key, so it cannot trigger from touch.

### 7. Export

Open the **⋯** menu and choose **Exportar CSV**. The export respects the currently active filters.

### 8. Daily auto-refresh

The scheduler re-scrapes every session for every user every morning at **08:00 Argentina time**. New listings are added, price changes are recorded, and listings that disappeared from the search results are marked as *Removida*.

---

## Integrations

### Zonaprop

- **URL:** `https://www.zonaprop.com.ar`
- **Method:** Playwright (Chromium, stealth mode) — the site is a Next.js app that requires JavaScript execution.
- **Scraping strategy:** Listing cards are extracted from the search results pages via a JavaScript evaluation of the DOM. Detail pages are loaded individually to extract full data (images, description, specs). Detail pages are skipped for listings already in the database — only card-level data (price, size) is re-fetched to detect price changes.
- **Anti-bot notes:** Zonaprop uses Cloudflare. The scraper uses a persistent browser profile so that Cloudflare cookies (`cf_clearance`) survive between runs. Headed mode (local) and headless mode (Docker) use **separate browser profiles** to prevent a Docker run from poisoning the local profile with bot-flagged cookies. The profile in use is `~/.mudate_browser` when headed and `~/.mudate_browser_headless` when headless.
- **The headed window is hidden:** a local run keeps a real window (the best Cloudflare clearance) without showing it. Chromium is launched with `--window-position=-32000,-32000` so it never flashes, `--start-minimized`, and the window is then minimized through CDP (`Browser.setWindowBounds`), because `--start-minimized` is ignored once Playwright creates the window itself. Occlusion throttling is disabled (`--disable-background-timer-throttling`, `--disable-backgrounding-occluded-windows`, `--disable-renderer-backgrounding`) so a minimized page runs exactly like a visible one. All detail pages are tabs of that single window, so one minimize covers the whole run. `PLAYWRIGHT_START_VISIBLE=1` keeps the window on screen — useful when watching a Cloudflare challenge solve by hand.
- **Blocked detection:** every Zonaprop navigation — the initial search page, pagination **and each detail page** — is checked for a Cloudflare interstitial or a block status (`403`, `429`, `503`, …). When one is found the scraper raises `ScrapeBlockedError` instead of silently returning zero listings, and the run banner prints the profile directory to delete (`rm -rf <profile>`). A block status is authoritative and needs no page inspection; otherwise the page must not look like a genuine results page (listing cards, `__PRELOADED_STATE__` or a title naming the site) before any marker is considered, so listing text is never mistaken for a challenge. Verified against a live Zonaprop fetch, including a real Spanish-language 403 challenge.
  - **Detail pages are checked in two stages.** First the HTTP status, right after navigation — before the selector waits, which would otherwise burn up to 8 s per blocked card. Second, only when the extraction comes back with no property content, a confirmation pass over the page. A page that yields property data is never scanned for markers, so a listing's own description can never trigger a false positive.
  - **Blocks on detail pages are counted, not fatal.** One blocked detail page only costs that listing's address, images and description: its card-level data still reaches `db.json`, and the details are refetched on the next run. The run aborts with `ScrapeBlockedError` only when the blocks are systemic — a total block (`blocked == attempted`), or at least 3 blocks covering at least 50 % of the detail attempts. That is the same "half the evidence" rule used by the pagination and persistence safeguards (`_should_abort_on_detail_blocks()`).
  - **Blocked pagination URLs are recovered, not fatal.** Zonaprop answers a deterministic `403` challenge to *direct* requests for deep pagination URLs (`pagina-10` and beyond) while still serving those exact pages through its own SPA pager, which fetches via XHR. When a direct page navigation is blocked, the scraper reloads the last good page, switches to click-driven (SPA) pagination for the rest of the run, and only raises `ScrapeBlockedError` if that recovery also fails — a genuine block is never hidden behind a silently truncated run.

### Argenprop

- **URL:** `https://www.argenprop.com`
- **Method:** Playwright (Chromium, stealth mode).
- **Scraping strategy:** Similar to Zonaprop — search pages are paginated, detail pages are loaded for new listings only. DOM-based extraction pulls property specs, images, and agent info.
- **Block handling:** a refused search page (HTTP 403/429/503) or a served Cloudflare challenge raises `ScrapeBlockedError`, which the run banner surfaces as `Falló: argenprop: …` — but only when nothing was collected yet; a mid-pagination block keeps the already-collected cards for the partial-scrape safeguard to guard.

### MercadoLibre

- **URL:** `https://inmuebles.mercadolibre.com.ar`
- **Method:** Playwright (Chromium, stealth mode).
- **Scraping strategy:** Click-based pagination through search results. Listing cards are parsed from the DOM. Detail pages are loaded for new listings to extract full specs, images, and agent contact info.

### Remax

- **URL:** `https://www.remax.com.ar`
- **Method:** Direct HTTP requests to the Remax API (`api-ar.redremax.com`), supplemented by Playwright for listing details.
- **Scraping strategy:** Uses the internal Remax API for search results (no Cloudflare issues). Detail pages are scraped via Playwright for full property data.
- **Block handling:** the Playwright search phase detects refusals the same way as Argenprop — HTTP 403/429/503 or a Cloudflare challenge marker with nothing collected yet raises `ScrapeBlockedError`; mid-pagination it keeps the already-collected cards.

### Geocoding providers

- [Georef](https://www.argentina.gob.ar/georef) is the default, with no API key. Its results are approximate; requests are conservatively rate- and quota-limited and attribution is displayed on the map.
- Geoapify and OpenCage are optional fallbacks enabled by their API keys. OpenCage's free trial is for testing only.
- `NOMINATIM_URL` optionally enables a self-hosted or third-party search endpoint. Automated jobs do not use the public OSMF endpoint; its [usage policy](https://operations.osmfoundation.org/policies/nominatim/) discourages large or regular bulk geocoding.
- A match must include a street number and compatible locality context. Ambiguous results are not silently accepted.

---

## Architecture

```
┌──────────────────────────────────────────────┐
│                  Browser                     │
│          (Alpine.js + Tailwind + Leaflet)     │
└─────────────────────┬────────────────────────┘
                      │ HTTP / REST
┌─────────────────────▼────────────────────────┐
│               FastAPI  (main.py)             │
│                                              │
│  ┌─────────────┐  ┌──────────────────────┐  │
│  │  Scheduler  │  │    Background tasks   │  │
│  │ (08:00 ART) │  │  scrape / geocode     │  │
│  └──────┬──────┘  └──────────┬───────────┘  │
│         │                    │               │
│  ┌──────▼────────────────────▼───────────┐  │
│  │            scrapers/                  │  │
│  │  zonaprop.py    argenprop.py          │  │
│  │  mercadolibre.py  remax.py           │  │
│  │       base.py / factory.py            │  │
│  └───────────────────────────────────────┘  │
│                                              │
│  ┌───────────────────────────────────────┐  │
│  │            geocoder.py               │  │
│  │  Georef → optional fallbacks         │  │
│  └───────────────────────────────────────┘  │
│                                              │
│  ┌───────────────────────────────────────┐  │
│  │  deduplicator.py  same_engine_dedup  │  │
│  │  cross-engine & reactivation dedup   │  │
│  └───────────────────────────────────────┘  │
│                                              │
│  ┌───────────────────────────────────────┐  │
│  │            storage.py                │  │
│  │   atomic read/write  •  filelock     │  │
│  └──────────────────┬────────────────────┘  │
└─────────────────────┼────────────────────────┘
                      │
              ┌───────▼───────┐
              │   db.json     │
              └───────────────┘
```

### Key design decisions

**Single-file JSON database.** All data lives in one `db.json` file. This keeps deployment trivial (no database server to manage) and makes backup/restore a single file copy. Writes are protected by a file lock (`filelock`) and use a write-to-temp-then-`os.replace` pattern so a crash mid-write never corrupts the file. Reads are served from an in-memory copy validated against the file's mtime, so a 6 MB parse per request became one parse per actual change; the file is written compact (no indentation) to cut the size and the serialize time of every save.

**Gzip + ETag on API responses.** Static assets and JSON go out gzipped, and GET JSON responses carry a weak `ETag` with `Cache-Control: no-cache`: the session payload (1.7–2.6 MB) answers `304 Not Modified` while nothing changed, and the browser revalidates on every fetch instead of trusting a stale copy.

**No build step.** The frontend is served as static files (Alpine.js + Tailwind via CDN). No npm, no bundler, no compilation. FastAPI serves it as a static file mount.

**In-memory run state.** Scrape and geocode job progress is stored in a Python dict (`runs`) in the FastAPI process memory, not in the database. The frontend polls `/api/runs/{run_id}` every second to update the progress bar. This state is lost on server restart, but jobs that were running will simply stop and their results (up to the point of cancellation) will already be persisted.

**House deduplication across sessions.** A house scraped in session A and re-found in session B is stored only once. This means review status, notes, geocoordinates, and price history are shared across sessions for the same property — you don't lose your work if you create a new search with overlapping results.

---

## Folder Structure

```
mudate/
│
├── backend/
│   ├── main.py              # FastAPI app: all API routes + background task launchers
│   ├── config.py            # Centralized settings (env vars & constants)
│   ├── schemas.py           # Pydantic request/response models
│   ├── storage.py           # Atomic JSON read/write with filelock
│   ├── house_fields.py      # Single source of truth for house-field rules
│   ├── deduplicator.py      # Cross-engine fuzzy deduplication
│   ├── same_engine_dedup.py # Same-engine reactivation detection
│   ├── geocoder.py          # Address → coordinates (Georef + optional fallbacks)
│   ├── geocoding_tasks.py   # Concurrent batch geocoding with Semaphore
│   ├── scheduler.py         # APScheduler: daily 08:00 ART refresh of all sessions
│   ├── requirements.txt     # Python dependencies
│   │
│   ├── scrapers/
│   │   ├── __init__.py      # Re-exports: run_scrape, make_run, get_scraper
│   │   ├── base.py          # BaseScraper ABC + shared utils (coerce, parse_price)
│   │   ├── factory.py       # Engine name → scraper class mapping
│   │   ├── runner.py        # run_scrape() orchestration + make_run()
│   │   ├── persistence.py   # Merge listings into db.json (dedup + price history)
│   │   ├── zonaprop.py      # Zonaprop scraper (Playwright, stealth)
│   │   ├── argenprop.py     # Argenprop scraper (Playwright, stealth)
│   │   ├── mercadolibre.py  # MercadoLibre scraper (Playwright, click pagination)
│   │   └── remax.py         # Remax scraper (API + Playwright detail)
│   │
│   └── tests/
│       ├── test_cloudflare.py       # Diagnose Cloudflare blocks / profile poisoning
│       ├── test_block_detection.py  # Unit tests for block detection (offline)
│       ├── test_detail.py           # Smoke-test Zonaprop detail page extractor
│       ├── test_images.py           # Debug Zonaprop image extraction failures
│       ├── test_pagination.py       # Validate Zonaprop click-based pagination
│       ├── test_suggested.py        # Inspect Zonaprop suggested listings behaviour
│       ├── test_argenprop.py        # Diagnostic tests for Argenprop scraper
│       ├── test_argenprop_pagination.py # Argenprop pagination validation
│       ├── test_mercadolibre.py     # Diagnostic tests for MercadoLibre scraper
│       ├── test_remax.py            # Diagnostic tests for Remax scraper
│       ├── test_persistence.py      # Multi-engine persistence behavior
│       ├── test_house_fields.py     # House publish-tracking field rules
│       ├── test_same_engine_dedup.py # Reactivation detection & merge
│       └── test_pagination_all.py   # Pagination verification for all engines
│
├── frontend/
│   ├── index.html           # SPA shell (Alpine.js + Tailwind CDN + Leaflet)
│   ├── app.js               # Alpine component (state, methods, filters)
│   ├── map.js               # Leaflet map & geocoding methods
│   ├── constants.js         # Review options, pin colors, api() helper
│   └── dark.css             # Dark mode overrides
│
├── scripts/
│   ├── reimage_argenprop.py # One-off script to re-scrape Argenprop images
│   ├── repair_ml_m2.py      # Repair ML covered/total m² from detail pages
│   └── repair_ml_images.py  # Restore ML galleries clobbered to card thumbnails
│
├── data/                    # Created automatically — holds db.json (git-ignored)
│   ├── db.json
│   └── db.json.geocache.json  # Address → coords cache (TTL'd failures)
│
├── Dockerfile
├── docker-compose.yml
├── README.md
├── DOCS.md
└── AGENTS.md                # Project context for AI sessions
```

---

## Main Functions

### Backend — `storage.py`

#### `read_db() → dict`
Reads and returns the full database from `db.json`. Safe to call without holding the file lock (reads are non-destructive). Returns a default empty structure `{"users": {}, "houses": {}}` if the file doesn't exist or is corrupted.

`db.json` is parsed at most once per mtime change: the parsed dict is cached in memory and reused while the file is untouched (any external write — `import-db`, a script, another process — bumps the mtime and invalidates it automatically). **The returned dict IS that cache, not a copy**, so treat it as read-only: mutating it outside `atomic_update()` changes what later reads see while never reaching disk.

#### `atomic_update(fn: Callable[[dict], None]) → None`
The only way to write to the database. Acquires the file lock, reads the current state, calls `fn(db)` to mutate it in-place, writes to a `.tmp` file, then atomically replaces `db.json`. A crash mid-write never leaves the database in a corrupt state. The in-memory cache stays in sync (the written dict is the cached one); if `fn` or the write raises, the cache is dropped so the next read re-parses the file on disk.

---

### Backend — `config.py`

#### `settings` (Settings dataclass)
Centralized configuration singleton. All environment variables and magic constants live here:
- `db_path` — path to `db.json` (env: `DB_PATH`, default: `../db.json`)
- `opencage_api_key` — OpenCage API key (env: `OPENCAGE_API_KEY`)
- `geoapify_api_key` — Geoapify API key (env: `GEOAPIFY_API_KEY`)
- `nominatim_url` — optional private Nominatim search endpoint (env: `NOMINATIM_URL`)
- `geocode_batch_size` — max concurrent geocoding tasks (default: 10)
- `nominatim_interval` — seconds between Nominatim sends (default: 1.1)
- `scheduler_hour` / `scheduler_minute` — daily auto-refresh time (default: 08:00 ART)
- `valid_engines` — tuple of supported engine names: `("zonaprop", "argenprop", "mercadolibre", "remax")`
- `max_upload_mb` — max import file size (default: 50)
- `run_prune_hours` — max age for finished runs in memory (default: 24)
- `playwright_executable_path` — optional Chromium binary (env: `PLAYWRIGHT_EXECUTABLE_PATH`); empty uses Playwright's bundled build

---

### Backend — `geocoder.py`

#### `geocode(address: str, country: str, province: str, force: bool = False) → GeocodeResult`
Consults the scope-specific address cache, then Georef, optional Geoapify, OpenCage and private Nominatim. Provider results must match the selected province and its polygon. `force=True` bypasses negative cache entries, not successful ones. Results carry provider and approximate-precision metadata; temporary provider errors are distinguished from no match.

If a provider becomes unavailable during a geocoding run, later addresses in that run skip it and continue with the other providers. Requests already in flight may finish. Unresolved addresses remain retryable; a subsequent run can try the provider again, subject to the existing cooldown and quota limits.

#### `save_geocache() → None`
Persists successful and definitive no-match results next to the database. Cache and in-flight keys include country and province; legacy address-only entries are not reused. Failures expire after seven days. Temporary errors are never negatively cached. `db.json.geocode-quota.json` tracks conservative request limits across restarts and workers.

#### Province data and migration
`backend/location_scope.py` checks coordinates offline using the Georef/IGN data in `backend/data/` (see its attribution and licence). Unknown scopes fail closed. `backend/location_migration.py` performs the one-time requested backfill for all houses and for `facu`, creating a timestamped database backup before the first write. On import, older backups receive the same idempotent backfill. The migration never clears coordinates.

---

### Backend — `scrapers/runner.py`

#### `run_scrape(session, username, run_id, runs) → None`
Top-level background task for a scrape run. Supports multiple search sources — runs each engine's scraper sequentially (to avoid Playwright resource conflicts). Updates `runs[run_id]` with progress, status, and errors throughout. On completion, calls `persist_listings()` and then detects same-engine reactivation duplicates.

#### `make_run(run_id, ...) → dict`
Creates a new run status dict with id, status, progress, timestamps, and error list.

#### `mark_cancelled(runs, run_id) → None`
Marks a run as cancelled by setting status, message, and finished_at.

### Backend — `scrapers/persistence.py`

#### `persist_listings(listings, session, username) → None`
Merges a list of scraped listing dicts into the database in a single `atomic_update`. For each listing:
- If a house with the same `search_engine_id` or URL already exists in **any** of the user's sessions, it is updated in-place (price history is appended if the price changed).
- If a house reappears after being marked `removed`, its `republish_count` is incremented (a detected re-post).
- If it's new, a fresh house record is created (`first_published_at` from the portal date, else now; `republish_count = 0`).
- Houses that were in the session previously but absent from the current scrape are marked as `status: "removed"`.
- **Partial scrape safeguard:** If the scraper returned far fewer listings than the session previously had (likely Cloudflare block), removal is skipped to prevent mass data loss.

#### `_merge(house, listing, now) → None`
Updates a house record's mutable fields (price, images, specs, etc.) from a fresh listing dict without touching user-set fields (review, notes, manual_address, lat, lng) nor the publish-tracking fields. All field rules come from `house_fields.py`. The one shrink-proof field is `images`: a shorter list (e.g. a search-card thumbnail) never replaces a stored detail-page gallery.

### Backend — `scrapers/factory.py`

#### `get_scraper(engine: str) → BaseScraper`
Returns the correct scraper instance for the given engine name (`"zonaprop"`, `"argenprop"`, `"mercadolibre"`, or `"remax"`). Raises `ValueError` for unknown engines.

---

### Backend — `house_fields.py`

The **single source of truth** for every rule about a house record's mutable
fields, its publication dates, and its re-post counter. No other module may
re-implement these rules — they all import from here.

Two persisted fields are owned exclusively by this module and are deliberately
**not** part of `MUTABLE_LISTING_FIELDS`, so a scrape or merge can never
overwrite them:

- `first_published_at` — the *original* publication date (stable forever).
- `republish_count` — how many times the listing was detected as re-published.

`published_at` remains the *current* posting date and is refreshed on every scrape.

#### `MUTABLE_LISTING_FIELDS` / `PUBLISH_FIELDS`
`MUTABLE_LISTING_FIELDS` is the one field list copied from a scraped listing
onto an existing house (`published_at` is included). `PUBLISH_FIELDS` lists the
publish-tracking fields that are intentionally excluded from it.

#### `original_published_at(house) → str | None`
Returns the best-known original date: `first_published_at`, else `published_at`,
else `created_at`, normalized to `YYYY-MM-DD`.

#### `earliest_date(*dates) → str | None`
Returns the earliest non-empty date (ISO `YYYY-MM-DD`).

#### `advance_first_published(house, published_at) → None`
Moves `first_published_at` *earlier* if `published_at` predates it; it never
moves later, so re-scrapes and re-posts cannot overwrite the original date.

#### `backfill_publish_fields(house) → None`
Idempotently ensures `first_published_at` and `republish_count` exist. Used when
a house is created and when migrating legacy records.

#### `bump_republish(house, by=1) → None`
Increments the re-post counter, initializing it when missing.

#### `remember_price(house, new_price, now) → None`
Appends the current price to `previous_prices` when `new_price` differs.

#### `sync_mutable_fields(house, source) → None`
Copies non-null `MUTABLE_LISTING_FIELDS` from `source` onto `house`. Never
touches user-set fields (review, notes, manual_address, lat, lng) nor the
publish-tracking fields.

`images` is the one field that never shrinks: known listings skip the detail
page and the search card only carries a thumbnail (MercadoLibre: 1 image,
Argenprop: up to 5), so a shorter list can neither replace the stored gallery
nor wipe it with `[]` — only a gallery at least as long as the stored one is
written (equal length still refreshes, so replaced photos are picked up).

#### `migrate_publish_fields() → int`
Backfills publish-tracking fields on every legacy house in `db.json`. Runs once
at application startup (FastAPI lifespan); idempotent.

---

### Backend — `deduplicator.py`

#### `find_duplicates(session, username) → List[dict]`
Finds groups of properties across different search engines that are likely the same listing, using fuzzy address matching (Jaccard similarity ≥ 0.75), price tolerance (±10%), and square-meter tolerance (±10%). Returns groups of duplicate houses, each with a designated `keep_id` (the property from the highest-priority engine).

#### `apply_dedup(session, username, groups) → int`
Marks duplicate houses as `review: "duplicado"` and merges their metadata (notes, review status) into the kept house. Returns the number of houses marked as duplicates.

---

### Backend — `same_engine_dedup.py`

#### `find_same_engine_duplicates(session, username, run_started_at=None) → List[dict]`
Detects reactivation duplicates: cases where a real estate agent deactivated a listing and re-created it as "new" to bump it to the top. Finds pairs of houses from the **same** search engine where one was removed and one was newly added, matching on address similarity, price tolerance, and square-meter tolerance. When `run_started_at` is provided, only considers houses changed during that specific scrape run.

#### `apply_same_engine_dedup(session, username, groups) → int`
Merges selected same-engine duplicate groups. For each group: updates the old house with the new house's mutable fields, records price changes in `previous_prices`, keeps the earliest original publication date (`first_published_at`) and counts the re-post (`republish_count`), transfers the `search_engine_id`, and deletes the new house from the database. Returns the number of houses merged.

---

### Backend — `main.py`

#### `POST /api/users/{username}` / `PUT /api/users/{username}`
Create a user or update its country with `{ "country": "Argentina" }`. The country is required and must be non-empty. Session creation also requires a non-empty `province`.

#### `GET /api/users/{username}/houses`
Returns every house of the user across all their sessions, deduplicated by `internal_id` (a house shared by two searches is stored once). Feeds the "Ver todo" aggregate view, which reuses the session table/card/map screen without a real session behind it.

#### `POST /api/users/{username}/sessions/{session_id}/run`
Launches a scrape as a FastAPI background task. Returns immediately with a `run_id`. Rejects duplicate runs for the same session (returns `already_running: true`).

#### `GET /api/runs/{run_id}`
Returns current run state: `status`, `progress`, `total`, `message`, `errors`. Polled by the frontend every second while a run is active.

#### `DELETE /api/runs/{run_id}`
Cancels an active run by setting `runs[run_id]["cancelled"] = True`. The scraper checks this flag between pages and stops cleanly.

#### `PATCH /api/houses/{house_id}`
Updates user-set fields on a house: `review`, `notes`, and/or `manual_address`. Setting a `manual_address` clears the existing geocode result so it can be re-geocoded with the corrected address.

#### `PATCH /api/houses/bulk`
Applies one `review` value to many houses in a single write. The bulk-action bar used to fire one `PATCH /api/houses/{id}` per selected house, and each one rewrote the whole `db.json`; 50 houses meant ~4 s of writes. `review` is validated against the values the UI offers, since a typo would otherwise be stamped on every selected house at once.

#### `POST /api/users/{username}/sessions/{session_id}/geocode`
Launches geocoding for all un-geocoded houses in a session as a background task. Accepts a `force=true` query parameter to retry previously failed addresses.

#### `POST /api/users/{username}/sessions/{session_id}/deduplicate/preview`
Finds groups of cross-engine duplicates in the session using fuzzy address matching. Returns the groups without modifying anything.

#### `POST /api/users/{username}/sessions/{session_id}/deduplicate/apply`
Marks cross-engine duplicates as `review: "duplicado"` and merges their metadata into the kept house. Optionally accepts `selected_groups` (list of group indices) to only deduplicate specific groups.

#### `POST /api/users/{username}/sessions/{session_id}/same-engine-dedup/preview`
Detects same-engine reactivation duplicates (agent deactivated + re-listed). Returns pairs without modifying anything.

#### `POST /api/users/{username}/sessions/{session_id}/same-engine-dedup/apply`
Merges same-engine reactivation duplicates: keeps the original house, transfers data from the re-listed house, and deletes the duplicate. Optionally accepts `selected_groups`.

#### `_run_geocode(house_ids, run_id, runs) → None`
Geocodes a list of house IDs concurrently (up to 10 at a time via `asyncio.Semaphore`). Results are written with `atomic_update` every 10 houses and exposed as deltas. A result is discarded if the address changed or another operation already set coordinates. Temporary errors produce a partial run and remain retryable.

---

### Frontend — `app.js` (Alpine.js)

Main Alpine component. Source is split across `app.js` (core logic), `map.js` (Leaflet methods), and `constants.js` (review options, pin colors, `api()` helper). These are merged at runtime into a single Alpine component.

#### `selectSession(sessionId)`
Loads a session from the API, sets `this.houses`, resets all filter state and pagination, and switches the screen to `'session'`. Called when opening a session from the list or after creating a new one.

#### `openAllHouses()`
Loads `GET /api/users/{username}/houses` into the same table/card/map screen as a normal session. `currentSession` becomes a placeholder (`id: null`, label `"Todos"`) and `isAllView` hides every session-scoped action (scrape, geocode, dedup); filters, sorting, map, bulk review and CSV export keep working. Entry point: the **Ver todo** button next to **Nueva búsqueda**.

#### `goBack()`
Returns to the session list. Refreshes the session list from the API, resets all filter state, and stops any active geocoding poll.

#### `saveReview(house, value)`
Updates `house.review` in local state immediately (optimistic update), then sends a `PATCH /api/houses/{id}` request in the background.

#### `saveNotes(house)`
Debounced. Sends a `PATCH /api/houses/{id}` with the current `house.notes` value.

#### `triggerRun()`
Calls `POST /run` for the current session and starts polling the run status via `startPolling()`.

#### `startPolling()` / `stopPolling()`
Polls `GET /api/runs/{run_id}` every second while a run is active. Updates `runStatus` which drives the progress bar. Stops automatically when `status` is `done`, `error`, or `cancelled`.

#### `initMap()`
Initialises the Leaflet map (first call) or resizes and re-renders pins (subsequent calls). Uses `clip-path` instead of `overflow: hidden` for rounded corners to avoid clipping Leaflet's zoom animations.

#### `renderPins()`
Clears and re-renders all map pins for the filtered house list. Uses `L.circleMarker` with colour-coded fills by review status. Clicking a pin opens the detail panel.

#### `geocode(address, houseId)`
Calls `POST /api/houses/{id}/geocode?username=...&session_id=...` to re-geocode a single house in its search scope, then polls until the run completes and refreshes the house data. In **Ver todo**, omit `session_id` to use the house's province with the user's country. A scoped single-house GET accepts the same query parameters.

#### `openLightbox(images, index)` / `lightboxNext()` / `lightboxPrev()`
Opens the image lightbox at a given index. Arrow keys navigate images. If no lightbox is open but a detail panel is open, arrow keys open the lightbox from the first or last image.

#### `get filteredHouses()`
Computed getter. Applies all active filters (review, type, status, max price, address, real estate) and then the active sort. Fuzzy text matching uses Unicode NFD normalisation (strips accents, lowercases) so searching for "Belgrano" matches "Bélgrano".

#### `get activeExtraFilters()`
Returns the count of non-default extra filters (type, status, max price, address, real estate). Used to show a badge on the mobile Filtros toggle button.

#### `exportCSV()`
Serialises `filteredHouses` to a CSV string and triggers a browser download. Respects all active filters — what you see in the table is what you get in the file.

---

## Testing

The tests in `backend/tests/` are **standalone diagnostic scripts**, not a pytest suite. They require a live network connection and a real Chromium browser (via Playwright). They are designed to be run manually when debugging scraper issues — not as part of a CI pipeline.

All scripts should be run from the `backend/` directory:

```bash
cd backend
source .venv/bin/activate
```

---

### `test_cloudflare.py` — Diagnose Cloudflare blocks

Checks whether the local browser profile can successfully reach Zonaprop without being blocked by Cloudflare.

**Run:**
```bash
python tests/test_cloudflare.py
```

**What it checks:**
1. `_HEADLESS` flag and environment (Docker vs local)
2. Browser profile directory — existence, size, cookie files
3. HTTP response status from a test Zonaprop URL
4. Whether a Cloudflare challenge page is detected (English and Spanish variants)
5. Whether `[data-posting-type]` listing cards are found in the DOM
6. Cloudflare cookies (`cf_clearance`, `__cf_bm`, etc.)

**Common fix:** If the profile is poisoned (a Docker/headless run stored bot-flagged cookies), delete the profile the run is actually using — the script prints the exact path in its verdict:
```bash
rm -rf ~/.mudate_browser           # headed run (local)
rm -rf ~/.mudate_browser_headless  # headless run / Docker
```
A blocked run also prints this command in the run banner.

---

### `test_block_detection.py` — Unit tests for block detection

Covers the logic that decides whether a Zonaprop page is a Cloudflare challenge rather than a results page. **Runs fully offline**: no browser is launched and no network request is made, because detection is factored out of navigation into the pure function `_looks_like_challenge()`.

**Run (from `backend/`):**
```bash
python -m tests.test_block_detection
python tests/test_block_detection.py   # equivalent
```

**What it covers:**
1. Block statuses (`403`, `429`, `503`, …) are always treated as blocked, and win even when the page cannot be inspected at all
2. English and Spanish challenge titles (`Just a moment…`, `Un momento…`, `Attention Required!`)
3. Challenge text markers (`verifying you are human`, `verifica que eres un humano`, and the Spanish 403 wording observed live on Zonaprop)
4. Challenge **markup** markers (`_cf_chl_opt`, `cf-browser-verification`) — these live in a `<script>`, so they are matched against the markup, never `innerText`
5. The false-positive guard — a page recognised as a results page is never flagged, and `un momento` matches the **title** only, never listing text
6. `_blocked_error()` produces a message containing the profile path and the `rm -rf` command
7. `_raise_if_blocked()` raises `ScrapeBlockedError` on a block, and stays silent on a healthy page, a malformed payload, or when the page cannot be inspected
8. `_scrape_detail()` checks the status **before** waiting on selectors, re-raises instead of swallowing blocks, and keeps the original "log and return `{}`" contract for genuine navigation errors
9. `_is_usable_detail()` gates the marker pass — empty extractions, per-field values, and blank/empty values that must not count as content
10. `_should_abort_on_detail_blocks()` — complete blocks always abort, isolated blocks are noise, `>= 3` blocks **and** `>= 50 %` escalates
11. The wiring through `scrape_search()` against a stubbed browser: the counter, threshold and escalation all run for real, the blocked listing still comes back with its card-level data, and tabs are still closed by the `finally` when the detail call raises
12. Pagination recovery — a blocked deep-page navigation (`pagina-10`+ answers 403 to direct requests while the SPA pager still works) reloads the last good page and continues via click; a banned profile or a dead pager still raises `ScrapeBlockedError` with the reset hint, and non-block failures keep the old graceful-stop contract

---

### `test_detail.py` — Smoke-test detail page extraction

Loads two real Zonaprop property URLs through the same `_scrape_detail()` function used in production and prints all extracted fields in a formatted table.

**Run:**
```bash
python tests/test_detail.py
```

Useful when a field (price, specs, images) is returning `None` for a specific listing — add the URL to the `URLS` list at the top of the file to inspect it.

---

### `test_images.py` — Debug image extraction

Deep-inspects why a listing returns fewer images than expected. For each URL it shows:
- How many images the BeautifulSoup extractor returns
- How many images the JavaScript extractor (same as production) returns
- All photo-like arrays found in `__NEXT_DATA__` (Zonaprop embeds all page data in a Next.js JSON blob)
- What the DOM gallery portal contains (`<img>` tags, `srcset`, lazy-load attributes)

**Run:**
```bash
python tests/test_images.py
```

Add the problematic URL to `URLS_PROBLEM` at the top of the file before running.

---

### `test_pagination.py` — Validate pagination

Tests that the scraper can navigate from page 1 to page 2 using Zonaprop's click-based pagination. Prints the cards found on each page and the structure of pagination links/buttons in the DOM.

**Run:**
```bash
python tests/test_pagination.py "/casas-ph-venta-san-isidro-300000-310001-dolar.html"
```

The argument is the search filter path (same format used when creating a session).

---

### `test_suggested.py` — Inspect suggested listings

Examines the "suggested" or "related" listings that Zonaprop injects into search results pages (listings that don't strictly match the filter). Useful for understanding how many results on a given page are genuine matches vs. suggestions.

**Run:**
```bash
python tests/test_suggested.py
```

---

### `test_argenprop.py` — Diagnostic tests for Argenprop

Runs a suite of diagnostic tests against the Argenprop scraper, covering listing extraction, detail page parsing, and pagination.

**Run:**
```bash
python tests/test_argenprop.py
```

---

### `test_argenprop_pagination.py` — Argenprop pagination validation

Validates that the Argenprop scraper correctly paginates through search results, testing URL format, page navigation, and listing extraction across multiple pages.

**Run:**
```bash
python tests/test_argenprop_pagination.py
```

---

### `test_search_block_detection.py` — Argenprop/Remax search-phase blocks

Offline tests for the search-phase block contract on Argenprop and Remax: a refused navigation (HTTP 403/429/503) or a served Cloudflare challenge raises `ScrapeBlockedError` when nothing has been collected yet, a mid-pagination block keeps the already-collected cards, and a healthy empty result page is never mistaken for a block.

**Run:**
```bash
python -m tests.test_search_block_detection
```

---

### `test_mercadolibre.py` — Diagnostic tests for MercadoLibre

Runs diagnostic tests against the MercadoLibre scraper, covering click-based pagination, listing card parsing, and detail page extraction.

**Run:**
```bash
python tests/test_mercadolibre.py
```

---

### `test_mercadolibre_m2.py` — MercadoLibre card-clobber regressions

Offline regression tests for the two ways search-card data used to degrade stored records: the card's `floorSize` (the *covered* surface) being written to both `covered_m2` and `total_m2`, and the card's single thumbnail image shrinking the detail-page gallery on every daily run. Covers the Argentine number formats (`202,4 m²` → 202.4), the specs-table parser, and `persist_listings` keeping both the total surface and the gallery for known listings (ML and Argenprop).

**Run:**
```bash
python -m tests.test_mercadolibre_m2
```

---

### `test_remax.py` — Diagnostic tests for Remax

Runs diagnostic tests against the Remax scraper, covering API-based search, image URL construction, listing detail extraction, and URL format handling.

**Run:**
```bash
python tests/test_remax.py
```

---

### `test_persistence.py` — Multi-engine persistence behavior

Tests the persistence layer's behavior when scraping multiple engines in the same session: deduplication across engines, price history tracking, the "removed" marking logic, and re-post counting (`republish_count`) with a stable `first_published_at`.

**Run:**
```bash
python -m tests.test_persistence
```

---

### `test_house_fields.py` — House publish-tracking field rules

Unit tests for `house_fields.py`: earliest-date selection, original-date fallback, `advance_first_published` (never moves later), the "never overwrite publish fields" invariant, price history, the images never-shrink merge rule (card thumbnails cannot strip a detail-page gallery), and the idempotent startup migration.

**Run:**
```bash
python -m tests.test_house_fields
```

---

### `test_same_engine_dedup.py` — Reactivation detection & merge

Tests `same_engine_dedup.py`: detecting removed+new pairs, the merge keeping the earliest original date, counting re-posts (`old + 1 + new`), transferring `search_engine_id`, and preserving a legacy original date.

**Run:**
```bash
python -m tests.test_same_engine_dedup
```

---

### `test_pagination_all.py` — Pagination verification for all engines

Runs pagination tests across all four scrapers (Zonaprop, Argenprop, MercadoLibre, Remax) to verify that each engine correctly navigates through multiple pages of results.

**Run:**
```bash
python tests/test_pagination_all.py
```

---

### When to run which test

| Symptom | Test to run |
|---|---|
| Scraper returns 0 results | `test_cloudflare.py` |
| Run banner reports "Zonaprop bloqueado" (HTTP 403) | `test_cloudflare.py` to diagnose the profile, `test_block_detection.py` for the detection logic |
| A specific Zonaprop listing is missing fields | `test_detail.py` |
| A listing shows only 1 image | `test_images.py` |
| Galleries shrank to 1 image after daily updates | `test_mercadolibre_m2.py` (regression), `scripts/repair_ml_images.py` (repair data) |
| Only page 1 is scraped (Zonaprop) | `test_pagination.py` |
| Result count seems higher than expected | `test_suggested.py` |
| Argenprop scraper not working | `test_argenprop.py` |
| Argenprop only scrapes page 1 | `test_argenprop_pagination.py` |
| Argenprop/Remax run says "Listo" but the engine's results look stale or empty | `test_search_block_detection.py` (detection), re-run the session to see the "Falló:" banner |
| MercadoLibre scraper not working | `test_mercadolibre.py` |
| Remax scraper not working | `test_remax.py` |
| Deduplication or price history issues | `test_persistence.py` |
| Original date / re-post counter looks wrong | `test_house_fields.py`, `test_same_engine_dedup.py` |
| Any engine's pagination broken | `test_pagination_all.py` |
