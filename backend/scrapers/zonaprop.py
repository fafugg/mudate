import asyncio
import datetime
import json
import logging
import os
import random
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

from contextlib import asynccontextmanager

from .portal_coords import extract_zonaprop
from .base import BaseScraper, ScrapeBlockedError, UA, normalize_phone, parse_price
from config import settings

logger = logging.getLogger(__name__)

BASE_URL = "https://www.zonaprop.com.ar"

# Run headed locally (bypasses Cloudflare more reliably) but headless in Docker.
# /.dockerenv is created by Docker on every container — reliable, macOS-safe.
# PLAYWRIGHT_HEADLESS env var always overrides (1/true = force headless, 0/false = force headed).
_explicit = os.environ.get("PLAYWRIGHT_HEADLESS", "").lower()
_HEADLESS = (
    _explicit in ("1", "true", "yes")
    or (os.path.exists("/.dockerenv") and _explicit not in ("0", "false", "no"))
)

# Use separate browser profiles for headed (local) and headless (Docker) runs.
# This prevents a Docker/headless run from poisoning the local profile with
# bot-flagged Cloudflare cookies, which would block the headed browser too.
_PROFILE_DIR = os.path.expanduser(
    "~/.mudate_browser_headless" if _HEADLESS else "~/.mudate_browser"
)

# The headed window is hidden — parked off-screen when it opens and minimized
# right after — so a local run never appears or steals focus. On a desktop
# (KDE, X11/Wayland) that is what makes an 08:00 auto-refresh invisible.
# PLAYWRIGHT_START_VISIBLE=1 keeps the window on screen, which is worth having
# when watching a Cloudflare challenge solve by hand.
_START_VISIBLE = os.environ.get("PLAYWRIGHT_START_VISIBLE", "").lower() in (
    "1", "true", "yes",
)

# Minimized windows count as occluded, and Chromium throttles their timers and
# rendering. These keep a hidden page running exactly like a visible one, so
# the Cloudflare challenge and the detail-page loads are not slowed down.
_UNTHROTTLED_ARGS = [
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
]

# ── Block detection (Cloudflare challenge / HTTP 403) ─────────────────────────

# Statuses Cloudflare or the origin return when they refuse the request.
_BLOCK_STATUSES = {401, 403, 405, 407, 408, 418, 429, 451, 503}

# Interstitial titles (English and Spanish variants, matching
# tests/test_cloudflare.py). Matched against document.title.
_CHALLENGE_TITLE = (
    "just a moment",
    "attention required",
    "access denied",
    "checking your browser",
    "un momento",
)

# Text the interstitial renders literally. Matched against document.body.innerText
# — never against markup, because script contents are not rendered text.
_CHALLENGE_TEXT = (
    "just a moment",
    "verifying you are human",
    "verifica que eres un humano",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "performing security verification",
    "this process is automatic",
    "your browser will redirect shortly",
    # Spanish variant observed live on a 403 from zonaprop.com.ar
    "verificación de seguridad en curso",
    "protegerse contra bots maliciosos",
)

# Challenge bootstrap, matched against the markup because it lives in a <script>
# and never reaches innerText. It is written only while a challenge is being
# served, so a healthy page — including one with an interactive Turnstile
# widget, which does not define _cf_chl_opt — never carries it.
_CHALLENGE_MARKUP = (
    "_cf_chl_opt",
    "cf-browser-verification",
)


def _looks_like_challenge(
    status: Optional[int],
    title: str,
    text: str,
    has_challenge_bootstrap: bool,
    is_results_page: bool,
) -> tuple:
    """Pure block detection — no browser needed, so it stays unit-testable.

    status                  HTTP status of the navigation (None when unavailable).
    title                   document.title of the loaded page.
    text                    First ~2 KB of document.body.innerText.
    has_challenge_bootstrap Whether the markup carries the Cloudflare challenge
                            bootstrap (checked in-page, see _CHALLENGE_MARKUP).
    is_results_page         Whether the page looks like a genuine Zonaprop
                            results page: listing cards, __PRELOADED_STATE__ or
                            a title that names the site. Verified against a live
                            page — healthy results are never flagged, even when
                            their text happens to contain a marker.

    Returns (blocked, reason).
    """
    if status in _BLOCK_STATUSES:
        return True, f"HTTP {status}"
    if is_results_page:
        return False, ""

    t = (title or "").lower()
    s = (text or "").lower()
    for marker in _CHALLENGE_TITLE:
        if marker in t:
            return True, f'página de desafío ("{title.strip()}")'
    if has_challenge_bootstrap:
        return True, "página de desafío de Cloudflare (bootstrap)"
    for marker in _CHALLENGE_TEXT:
        if marker in s:
            return True, f"página de desafío de Cloudflare ({marker})"
    return False, ""


# Markers are serialized into the page script so Python stays the single source
# of truth, and so markup matching happens in-page instead of shipping hundreds
# of KB of HTML back on every navigation.
_DETECT_SCRIPT = (
    """() => {
    const title = document.title || '';
    const html = document.documentElement.innerHTML || '';
    return {
        title: title.slice(0, 300),
        text: (document.body?.innerText || '').slice(0, 2000),
        hasBootstrap: __MARKERS__.some(m => html.includes(m)),
        isResults: !!document.querySelector('[data-posting-type]')
                || !!window.__PRELOADED_STATE__
                || /zonaprop/i.test(title),
    };
}"""
).replace("__MARKERS__", json.dumps(list(_CHALLENGE_MARKUP)))


async def _detect_block(page, resp) -> tuple:
    """Detect a Cloudflare challenge/block on the current page.

    Returns (blocked, reason). Never raises: a failure to inspect the page is
    reported as "not blocked" so detection can never abort a healthy scrape.
    A block status short-circuits first, so it is reported even when the page
    cannot be inspected at all (destroyed context, navigation error, …).
    """
    status = getattr(resp, "status", None)
    if status in _BLOCK_STATUSES:
        return True, f"HTTP {status}"
    try:
        info = await page.evaluate(_DETECT_SCRIPT)
        if not isinstance(info, dict):
            return False, ""
        return _looks_like_challenge(
            status,
            info.get("title", ""),
            info.get("text", ""),
            bool(info.get("hasBootstrap")),
            bool(info.get("isResults")),
        )
    except Exception:
        return False, ""


def _blocked_error(reason: str) -> ScrapeBlockedError:
    """Build the user-facing block message (Spanish, shown in the run banner)."""
    return ScrapeBlockedError(
        f"Zonaprop bloqueado ({reason}). Es probable que el perfil del navegador "
        f"tenga cookies marcadas por Cloudflare (perfil envenenado). "
        f"Elimina el perfil y vuelve a intentarlo: rm -rf {_PROFILE_DIR}"
    )


def _should_abort_on_detail_blocks(blocked: int, attempted: int) -> bool:
    """Whether a run's detail-page blocks are systemic enough to abort it.

    Pure function so it stays unit-testable in isolation from navigation.

    A single blocked detail page only costs that listing's detail data (address,
    images, description) — the card-level fields still reach db.json — so it is
    recoverable on the next run and must not kill a healthy one. Escalate only
    when the whole run looks blocked.

    Threshold follows the same "half the evidence" rule already used by
    `_collect_all_pages`, `persist_listings` and `run_scrape`, so one block
    policy is shared across the scraper. `blocked == attempted` short-circuits
    it: a complete block always aborts, however small the session.
    """
    if blocked <= 0 or attempted <= 0:
        return False
    return blocked == attempted or (blocked >= 3 and blocked >= attempted * 0.5)


# Fields that only a real property page produces. A Cloudflare interstitial
# carries no property markup, so its extraction comes back empty — which makes
# this the "we already suspect this page" signal for the marker inspection.
_DETAIL_IDENTITY_FIELDS = (
    "address", "description", "images", "type",
    "covered_m2", "total_m2", "ambientes", "dormitorios", "real_estate",
)


def _is_usable_detail(detail: Optional[Dict[str, Any]]) -> bool:
    """Whether a detail extraction produced any property-level content."""
    if not detail:
        return False
    return any(detail.get(key) for key in _DETAIL_IDENTITY_FIELDS)


async def _raise_if_blocked(page, resp) -> None:
    """Raise ScrapeBlockedError when the portal is refusing us."""
    blocked, reason = await _detect_block(page, resp)
    if not blocked:
        return
    logger.error(
        "ZP block detected (%s). Reset the profile with: rm -rf %s "
        "— then diagnose with: python tests/test_cloudflare.py",
        reason, _PROFILE_DIR,
    )
    raise _blocked_error(reason)


_TYPE_MAP = {
    "House": "Casa",
    "SingleFamilyResidence": "Casa",
    "Apartment": "Departamento",
    "ApartmentComplex": "Departamento",
    "OfficeBuilding": "Oficina",
    "Store": "Local Comercial",
    "LodgingBusiness": "Local Comercial",
}

_ORI_ABBR = {
    "N": "Norte", "S": "Sur", "E": "Este", "O": "Oeste",
    "NE": "Noreste", "NO": "Noroeste", "SE": "Sureste", "SO": "Suroeste",
}
_ORI_WORDS = {"norte", "sur", "este", "oeste", "noreste", "noroeste", "sureste", "suroeste"}


def _browser_args() -> List[str]:
    """Platform/window args for the Chromium launch.

    Headless runs need the container flags; headed runs must stay out of sight
    unless PLAYWRIGHT_START_VISIBLE is set (see the module constants).
    """
    if _HEADLESS:
        return ["--no-sandbox", "--disable-dev-shm-usage", "--log-level=3"]
    if _START_VISIBLE:
        return []
    return [
        "--start-minimized",
        # Off-screen from the very first frame: the ~200 ms before the CDP
        # minimize lands (see _minimize_window) must not flash a window either.
        "--window-position=-32000,-32000",
        *_UNTHROTTLED_ARGS,
    ]


async def _minimize_window(page) -> None:
    """Ask the window manager to minimize the browser window.

    `--start-minimized` is ignored once Playwright creates the window itself
    (and it does nothing at all on Wayland), so the state is set explicitly
    through CDP. Best effort: a compositor that refuses the request must never
    break a scrape, and the off-screen `--window-position` keeps the window out
    of sight even when this call fails.
    """
    try:
        session = await page.context.new_cdp_session(page)
        try:
            win = await session.send("Browser.getWindowForTarget")
            await session.send(
                "Browser.setWindowBounds",
                {"windowId": win["windowId"], "bounds": {"windowState": "minimized"}},
            )
        finally:
            await session.detach()
    except Exception as exc:  # noqa: BLE001 — minimization is cosmetic
        logger.debug("Could not minimize browser window: %s", exc)


class ZonapropScraper(BaseScraper):
    BASE_URL = BASE_URL

    @asynccontextmanager
    async def launch_browser(self, headless: bool = True):
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        hidden = not _HEADLESS and not _START_VISIBLE
        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(
                user_data_dir=_PROFILE_DIR,
                headless=_HEADLESS,
                executable_path=settings.playwright_executable_path or None,
                user_agent=UA,
                viewport={"width": 1280, "height": 900},
                locale="es-AR",
                args=[
                    "--disable-blink-features=AutomationControlled",
                    *_browser_args(),
                ],
            )
            page = await context.new_page()
            if _HEADLESS:
                _BLOCK = {"image", "media", "font"}
                await page.route(
                    "**/*",
                    lambda route, req: (
                        route.abort() if req.resource_type in _BLOCK else route.continue_()
                    ),
                )
            elif hidden:
                await _minimize_window(page)
            try:
                yield page
            finally:
                await context.close()

    async def scrape_search(
        self,
        search_filter: str,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        existing_ids: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        async with self.launch_browser() as page:
            # ── Phase 1: collect raw card data clicking through all pages ──
            all_raw_cards, paging_info = await _collect_all_pages(
                page, search_filter, progress_callback, cancel_check
            )

            # ── Phase 2: visit detail pages — 2 tabs in parallel ──────────
            total = len(all_raw_cards)
            completed = 0
            # Detail-page blocks are counted rather than fatal: one blocked page
            # only costs that listing's details, so the run continues and only
            # systemic failures escalate after the gather below.
            detail_attempts = 0
            blocked_details: List[str] = []
            sem = asyncio.Semaphore(2)
            context = page.context
            _headless = _HEADLESS

            async def _process_card(raw: dict) -> Dict[str, Any]:
                nonlocal completed, detail_attempts
                if cancel_check and cancel_check():
                    return {}

                listing = _parse_card(raw)
                se_id    = listing.get("search_engine_id") or ""
                is_known = bool(existing_ids and se_id and se_id in existing_ids)
                # Always fetch detail pages to get full galleries
                if listing.get("url"):
                    async with sem:
                        if cancel_check and cancel_check():
                            return {}
                        detail_page = await context.new_page()
                        if _headless:
                            _BLOCK = {"image", "media", "font"}
                            await detail_page.route(
                                "**/*",
                                lambda route, req: (
                                    route.abort()
                                    if req.resource_type in _BLOCK
                                    else route.continue_()
                                ),
                            )
                        try:
                            detail_attempts += 1
                            detail = await _scrape_detail(detail_page, listing["url"])
                            listing.update({k: v for k, v in detail.items() if v is not None})
                            await asyncio.sleep(random.uniform(0.3, 0.7))
                        except ScrapeBlockedError as e:
                            # Keep the card-level listing: it still reaches db.json
                            # and is repaired on the next run once the profile is
                            # cleared. The page is closed by the finally below, so
                            # we never leak a tab per blocked card.
                            blocked_details.append(str(e))
                            logger.warning(
                                "ZP detail blocked (%d/%d so far): %s",
                                len(blocked_details), detail_attempts, e,
                            )
                        finally:
                            await detail_page.close()

                listing["price_per_m2"] = self.compute_price_per_m2(
                    listing.get("price"),
                    listing.get("covered_m2") or listing.get("total_m2"),
                )
                completed += 1
                if progress_callback:
                    action = "Verificando" if is_known else "Descargando detalle"
                    progress_callback(
                        f"{action} {completed}/{total}", completed, total
                    )
                return listing

            raw_results = await asyncio.gather(
                *[_process_card(raw) for raw in all_raw_cards]
            )
            results = [r for r in raw_results if r]

            # Escalate only when the detail-page blocks look systemic. The card
            # count is unaffected by them, so the paging partial check below and
            # run_scrape's `partial` detection both miss this case entirely.
            if blocked_details and not (cancel_check and cancel_check()):
                if _should_abort_on_detail_blocks(
                    len(blocked_details), detail_attempts
                ):
                    logger.error(
                        "ZP detail blocks are systemic: %d/%d detail pages "
                        "blocked. Reset the profile with: rm -rf %s "
                        "— then diagnose with: python tests/test_cloudflare.py",
                        len(blocked_details), detail_attempts, _PROFILE_DIR,
                    )
                    raise _blocked_error(
                        f"{len(blocked_details)} de {detail_attempts} páginas "
                        f"de detalle bloqueadas"
                    )
                logger.warning(
                    "ZP %d/%d detail pages blocked — saving the run as-is; "
                    "the missing details are refetched on the next run.",
                    len(blocked_details), detail_attempts,
                )

        # Warn if we got significantly fewer results than expected
        expected = paging_info.get("total", 0) if paging_info else 0
        if expected and len(results) < expected * 0.5:
            logger.warning(
                "ZP partial scrape: got %d listings but expected ~%d (%d pages). "
                "Cloudflare may have blocked pagination.",
                len(results), expected, paging_info.get("totalPages", 0),
            )
        self.last_paging_info = paging_info

        return results


# ── Phase 1: paginate via click ───────────────────────────────────────────────

async def _collect_all_pages(
    page,
    search_filter: str,
    progress_callback,
    cancel_check=None,
) -> tuple:
    all_raw: list = []
    seen_ids: set = set()

    resp = await page.goto(
        f"{BASE_URL}{search_filter}", wait_until="domcontentloaded", timeout=30000
    )
    await asyncio.sleep(2)

    await _raise_if_blocked(page, resp)

    await _accept_cookies(page)
    await asyncio.sleep(1)

    # Extract total pages from __PRELOADED_STATE__ on first load.
    paging_info = await _extract_paging_info(page)
    total_pages = paging_info.get("totalPages", 1)
    total_results = paging_info.get("total", 0)
    logger.info(
        "ZP paging info: %d total results, %d pages", total_results, total_pages
    )

    if not paging_info:
        # A results page always exposes paging via __PRELOADED_STATE__ or a
        # numeric <title>. Missing both means we are on an interstitial that
        # answered 200 — re-check for a challenge before giving up.
        await _raise_if_blocked(page, resp)
        logger.warning("ZP paging info missing — unexpected page layout")

    current_page = 1
    prev_card_ids: set = set()
    # After a blocked direct navigation, skip URL attempts entirely: Zonaprop
    # challenges deep pagination URLs (pagina-10+) while still serving those
    # pages through its own SPA pager, so the click path is the reliable one.
    click_only = False
    while current_page <= total_pages:
        if cancel_check and cancel_check():
            break
        if progress_callback:
            progress_callback(
                f"Página {current_page}/{total_pages} — {len(all_raw)}/{total_results} propiedades",
                len(all_raw), total_results,
            )

        cards = await _extract_cards_js(page)
        if not cards:
            # No cards means the page is either a challenge that slipped past
            # the status check, or a layout change. Detect before bailing out —
            # this also covers the click-based pagination fallback path.
            await _raise_if_blocked(page, None)
            break

        added = 0
        for c in cards:
            cid = c.get("id", "")
            if cid and cid in seen_ids:
                continue
            if cid:
                seen_ids.add(cid)
            all_raw.append(c)
            added += 1

        if added == 0:
            break

        if current_page >= total_pages:
            break

        next_page = current_page + 1
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(0.5)

        # ── Navigate to next page: URL first, SPA pager as fallback ──────────
        # Zonaprop now answers HTTP 403 (challenge) to DIRECT requests for deep
        # pagination URLs — verified live: pagina-10+ 403s deterministically —
        # while still serving those exact pages through its own pager, which
        # fetches via XHR. A blocked direct navigation is therefore recoverable:
        # reload the last good page and click through. Only when the recovery
        # also fails do we escalate — a genuine block must never be hidden
        # behind a silently truncated run.
        navigated = False
        block_reason: Optional[str] = None

        if not click_only:
            # Attempt 1: direct URL navigation (most reliable in headless mode)
            next_url = f"{BASE_URL}{search_filter}-pagina-{next_page}.html"
            try:
                nav_resp = await page.goto(
                    next_url, wait_until="domcontentloaded", timeout=30000
                )
                await asyncio.sleep(2)
                blocked, reason = await _detect_block(page, nav_resp)
                if blocked:
                    # Not fatal yet — the SPA pager below may still work.
                    block_reason = reason
                    click_only = True
                    logger.warning(
                        "ZP direct navigation to page %d blocked (%s) — "
                        "recovering via the SPA pager", next_page, reason,
                    )
                elif nav_resp and nav_resp.status == 200:
                    navigated = True
            except Exception:
                pass

        # Attempt 2: click the pagination element via data-qa attribute
        if not navigated:
            if block_reason:
                # The blocked navigation replaced the DOM with a challenge page,
                # which has no pager: reload the last good page first. (Verified
                # live: pages 1-9 still load right after a deep-page challenge,
                # so the profile itself is not banned.)
                prev_url = (
                    f"{BASE_URL}{search_filter}"
                    if current_page == 1
                    else f"{BASE_URL}{search_filter}-pagina-{current_page}.html"
                )
                prev_resp = None
                try:
                    prev_resp = await page.goto(
                        prev_url, wait_until="domcontentloaded", timeout=30000
                    )
                    await asyncio.sleep(2)
                except Exception:
                    pass
                still_blocked, still_reason = await _detect_block(page, prev_resp)
                if still_blocked:
                    raise _blocked_error(still_reason)

            clicked = await page.evaluate(f"""() => {{
                const el = document.querySelector('[data-qa="PAGING_{next_page}"]');
                if (el) {{ el.click(); return true; }}
                return false;
            }}""")
            if clicked:
                for _ in range(30):
                    await asyncio.sleep(0.5)
                    if f"pagina-{next_page}" in page.url:
                        navigated = True
                        break

        if not navigated:
            if block_reason:
                # The pager could not recover from the blocked page — a genuine
                # block, not a pagination dead end. Surface it instead of
                # silently truncating the run.
                raise _blocked_error(block_reason)
            logger.warning(
                "ZP pagination failed at page %d — stopping", next_page
            )
            break

        # Wait for new content to load: compare ALL card IDs against previous page
        current_card_ids = prev_card_ids
        for _ in range(20):
            await asyncio.sleep(0.5)
            new_ids = await page.evaluate("""() => {
                return [...document.querySelectorAll('[data-posting-type]')]
                    .map(el => el.getAttribute('data-id') || '')
                    .filter(Boolean);
            }""")
            new_set = set(new_ids)
            if new_set and new_set != current_card_ids:
                break

        prev_card_ids = set(
            c.get("id", "") for c in cards if c.get("id")
        )
        await asyncio.sleep(random.uniform(0.5, 1.0))
        current_page = next_page

    return all_raw, paging_info


# ── Cookie consent ────────────────────────────────────────────────────────────

async def _accept_cookies(page) -> None:
    try:
        btn = await page.query_selector(
            'button:has-text("Acepto"), button:has-text("Aceptar"), '
            '#onetrust-accept-btn-handler, [class*="cookie"] button'
        )
        if btn:
            await btn.click()
    except Exception:
        pass


async def _extract_paging_info(page) -> dict:
    """Extract total pages and total results from Zonaprop's __PRELOADED_STATE__.

    Returns dict with keys: total, totalPages, currentPage, limit.
    Returns empty dict on failure.
    """
    try:
        info = await page.evaluate(r"""() => {
            try {
                const state = window.__PRELOADED_STATE__;
                const paging = state?.listStore?.listPostings?.paging;
                if (paging) {
                    return {
                        total: paging.total || 0,
                        totalPages: paging.totalPages || 0,
                        currentPage: paging.currentPage || 0,
                        limit: paging.limit || 30,
                    };
                }
            } catch(e) {}
            return null;
        }""")
        if info and info.get("totalPages"):
            return info
    except Exception:
        pass

    # Fallback: extract total from <title> tag (e.g. "572 Casas o PH...")
    try:
        title = await page.title()
        m = re.match(r"(\d+)", title)
        if m:
            total = int(m.group(1))
            limit = 30
            return {
                "total": total,
                "totalPages": (total + limit - 1) // limit,
                "currentPage": 1,
                "limit": limit,
            }
    except Exception:
        pass

    return {}


# ── Card extraction (JS, one call per page) ───────────────────────────────────

async def _extract_cards_js(page) -> list:
    try:
        await page.wait_for_selector("[data-posting-type]", timeout=10000)
    except Exception:
        return []

    return await page.evaluate("""() => {
        function isSuggested(card) {
            let el = card.parentElement;
            while (el) {
                if (el.className && typeof el.className === 'string' &&
                    el.className.includes('thin-postings-container')) return true;
                el = el.parentElement;
            }
            return false;
        }
        return [...document.querySelectorAll('[data-posting-type]')]
            .filter(card => !isSuggested(card))
            .map(card => {
            const id       = card.getAttribute('data-id') || '';
            const urlPath  = (card.getAttribute('data-to-posting') || '').split('?')[0];

            const priceEl  = card.querySelector('[data-qa="POSTING_CARD_PRICE"]');
            const expEl    = card.querySelector('[data-qa="expensas"]');
            const featEl   = card.querySelector('[data-qa="POSTING_CARD_FEATURES"]');
            const streetEl = card.querySelector('[class*="location-address"]');
            const locEl    = card.querySelector('[data-qa="POSTING_CARD_LOCATION"]');

            let propType = '';
            let datePosted = '';
            const ld = card.querySelector('script[type="application/ld+json"]');
            if (ld) {
                try {
                    const j = JSON.parse(ld.textContent);
                    propType = j['@type'] || (j.name || '').split('·')[0].trim();
                    datePosted = j['datePosted'] || j['datePublished'] || '';
                } catch(e) {}
            }

            // Dedicated m² icon elements — most reliable source for surface areas
            const cubEl  = card.querySelector('[class*="icon-scubierta"]');
            const totEl  = card.querySelector('[class*="icon-stotal"]');
            const cubText = cubEl ? (cubEl.parentElement || cubEl).textContent.trim() : '';
            const totText = totEl ? (totEl.parentElement || totEl).textContent.trim() : '';

            return {
                id,
                urlPath,
                priceText : priceEl  ? priceEl.textContent.trim()  : '',
                expText   : expEl    ? expEl.textContent.trim()     : '',
                featSpans : featEl   ? [...featEl.querySelectorAll('span')].map(s => s.textContent.trim()) : [],
                street    : streetEl ? streetEl.textContent.trim()  : '',
                location  : locEl    ? locEl.textContent.trim()     : '',
                propType,
                datePosted,
                cubText,
                totText,
            };
        });
    }""")


# ── Card parsing ──────────────────────────────────────────────────────────────

def _parse_card(raw: dict) -> Dict[str, Any]:
    url_path = raw.get("urlPath", "")
    url = f"{BASE_URL}{url_path}" if url_path else ""

    price, currency = _parse_price(raw.get("priceText", ""))
    exp_val, exp_curr = _parse_price(raw.get("expText", ""))

    # Use dedicated icon elements when available — they are unambiguous.
    covered_m2 = _parse_num(raw["cubText"]) if raw.get("cubText") else None
    total_m2   = _parse_num(raw["totText"]) if raw.get("totText") else None

    ambientes = dormitorios = banos = parking = None
    for span in raw.get("featSpans", []):
        s = span.lower()
        if "m²" in s or "m2" in s:
            # Only fall back to span-based m² parsing when the icon approach
            # didn't already provide a value for that specific field.
            val = _parse_num(span)
            if "tot" in s and total_m2 is None:
                total_m2 = val
            elif "cub" in s and covered_m2 is None:
                covered_m2 = val
            elif total_m2 is None and covered_m2 is None:
                total_m2 = val  # bare m² with no label → assume total
        elif "amb" in s:
            ambientes = _parse_int(span)
        elif "dorm" in s:
            dormitorios = _parse_int(span)
        elif "baño" in s or "bano" in s:
            banos = _parse_int(span)
        elif "coch" in s:
            n = _parse_int(span)
            parking = bool(n and n > 0)

    street = raw.get("street", "")
    location = raw.get("location", "")
    address = _clean_address(", ".join(filter(None, [street, location])))

    raw_type = raw.get("propType", "")
    prop_type = _TYPE_MAP.get(raw_type, raw_type) or None
    published_at = raw.get("datePosted") or None

    return {
        "search_engine_id": raw.get("id") or None,
        "published_at": published_at,
        "type": prop_type,
        "ambientes": ambientes,
        "dormitorios": dormitorios,
        "banos": banos,
        "price": price,
        "currency": currency,
        "expenses": exp_val,
        "expenses_currency": exp_curr if exp_val else None,
        "address": address or None,
        "covered_m2": covered_m2,
        "total_m2": total_m2,
        "parking": parking,
        "url": url,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Detail page — BeautifulSoup per-field extractors
# ══════════════════════════════════════════════════════════════════════════════

_GALLERY_FUNC = """() => {
    const imgs = document.querySelectorAll('[class*="imageGrid-module__imgProperty"]');
    const loaded = [...imgs].filter(img => {
        const s = img.getAttribute('src') || '';
        return s.startsWith('http') && !s.endsWith('.svg');
    });
    return loaded.length >= 2;
}"""


async def _wait_selector(page, selector: str, timeout: int) -> None:
    """Wait for a selector, silently swallowing timeouts."""
    try:
        await page.wait_for_selector(selector, timeout=timeout)
    except Exception:
        pass


async def _wait_gallery(page, timeout: int) -> None:
    """Hydration signal for the DOM fallback; the full gallery comes from the inline pictures blob."""
    try:
        await page.wait_for_function(_GALLERY_FUNC, timeout=timeout)
    except Exception:
        try:
            await page.wait_for_selector(
                "#new-gallery-portal, #multimedia-content", timeout=2000
            )
        except Exception:
            pass


async def _scrape_detail(page, url: str) -> Dict[str, Any]:
    """Navigate to a detail page, get rendered HTML, extract all fields.

    Raises ScrapeBlockedError when the portal refuses us, so the caller can
    count blocks instead of silently losing the listing's detail data.
    """
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        # A block status is authoritative and needs no page inspection, so exit
        # before spending the waits below on selectors that can never appear —
        # a fully blocked run of 500 cards wasted ~30 min waiting out here.
        status = getattr(resp, "status", None)
        if status in _BLOCK_STATUSES:
            raise _blocked_error(f"HTTP {status}")

        # Run all three waits concurrently — worst case is max(each), not sum(each).
        # Previously sequential (up to 8+8+8 = 24 s); now up to max(6,6,8) = 8 s.
        await asyncio.gather(
            _wait_selector(page, '[class*="icon-stotal"]', 6000),
            _wait_selector(page, '[class*="publisherData-module__publisher-name"]', 6000),
            _wait_gallery(page, 8000),
        )

        html = ""
        try:
            if resp is not None:
                html = await resp.text()
        except Exception:
            html = ""
        if not html:
            html = await page.content()
        detail = _extract_detail(html)

        # Answered 200 but nothing extractable: either a challenge served at the
        # detail URL or a layout change. Only now do we read the page for markers,
        # so listing text is never matched against them — and on a healthy page
        # the isResults guard short-circuits the inspection entirely.
        if not _is_usable_detail(detail):
            await _raise_if_blocked(page, resp)

        return detail
    except ScrapeBlockedError:
        # Never swallow a block: falling through to `return {}` hides the
        # failure behind a "Listo. N propiedades procesadas." banner with no
        # indication that the data is missing.
        raise
    except Exception as e:
        logger.error("ZP detail error %s: %s: %s", url[-80:], type(e).__name__, e)
        return {}


def _extract_detail(html: str) -> Dict[str, Any]:
    """
    Parse a rendered Zonaprop detail page.
    Each field delegates to its own extractor — easy to test and fix in isolation.
    """
    soup = BeautifulSoup(html, "lxml")
    ld   = _get_ld_json(soup)

    result: Dict[str, Any] = {}

    def _set(key: str, val: Any) -> None:
        if val is not None:
            result[key] = val

    # ── Property type ─────────────────────────────────────────────────────────
    _set("type",              _get_type(soup))

    # ── Surface areas (icon classes are unambiguous) ──────────────────────────
    _set("covered_m2",        _get_covered_m2(soup))
    _set("total_m2",          _get_total_m2(soup))

    # ── Room counts ───────────────────────────────────────────────────────────
    _set("ambientes",         _get_ambientes(soup, ld))
    _set("dormitorios",       _get_dormitorios(soup, ld))
    _set("banos",             _get_banos(soup, ld))
    _set("toilettes",         _get_toilettes(soup))

    # ── Property features ─────────────────────────────────────────────────────
    _set("floor",             _get_floor(soup))
    _set("parking",           _get_parking(soup))
    _set("orientation",       _get_orientation(soup))
    _set("age_years",         _get_age_years(soup))
    _set("condition",         _get_condition(soup))

    # ── Financials ────────────────────────────────────────────────────────────
    exp_val, exp_curr = _get_expenses(soup)
    _set("expenses",          exp_val)
    _set("expenses_currency", exp_curr if exp_val else None)

    # ── Location & content ────────────────────────────────────────────────────
    _set("address",           _get_address(soup, ld))
    _set("description",       _get_description(soup, ld))
    _set("amenities",         _get_amenities(soup))
    _set("images",            _get_images(soup, ld, html))
    coords = extract_zonaprop(html)
    if coords:
        result["lat"], result["lng"] = coords

    # ── Publisher ─────────────────────────────────────────────────────────────
    _set("real_estate",       _get_publisher(soup, ld))
    _set("real_estate_phone", _get_publisher_phone(ld))
    _set("published_at",      _get_published_at(soup, ld))

    return result


# ── Base helpers ──────────────────────────────────────────────────────────────

def _get_ld_json(soup: BeautifulSoup) -> dict:
    """Return the first ld+json block that describes the property itself."""
    PROP_TYPES = {"House", "Apartment", "ApartmentComplex", "SingleFamilyResidence", "Residence"}
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            if isinstance(data, dict) and data.get("@type") in PROP_TYPES:
                return data
        except Exception:
            pass
    return {}


def _icon_container(soup: BeautifulSoup, icon_class: str):
    """Find an element whose class matches icon_class, return its nearest li/span/div ancestor."""
    el = soup.find(class_=re.compile(icon_class, re.I))
    if not el:
        return None
    return el.find_parent(["li", "span", "div"]) or el.parent


def _icon_num(soup: BeautifulSoup, icon_class: str) -> Optional[float]:
    """Extract the first number from the container of the given icon class."""
    container = _icon_container(soup, icon_class)
    if not container:
        return None
    return _parse_num(container.get_text(" ", strip=True))


def _icon_int(soup: BeautifulSoup, icon_class: str) -> Optional[int]:
    val = _icon_num(soup, icon_class)
    return int(val) if val is not None else None


# ── Per-field extractors ──────────────────────────────────────────────────────

_TIPO_RE = re.compile(r"""['"]tipoDePropiedad['"]\s*:\s*['"]([^'"]+)['"]""")

def _get_type(soup: BeautifulSoup) -> Optional[str]:
    """Extract property type from the inline tracking script (dl = { ... }).
    Returns the value as-is — Zonaprop already uses Spanish ('Casa',
    'Departamento', 'PH', 'Local Comercial', 'Oficina', 'Terreno', …).
    """
    for script in soup.find_all("script"):
        text = script.string or ""
        m = _TIPO_RE.search(text)
        if m:
            val = m.group(1).strip()
            return val if val else None
    return None


def _get_covered_m2(soup: BeautifulSoup) -> Optional[float]:
    return _icon_num(soup, r"icon-scubierta")


def _get_total_m2(soup: BeautifulSoup) -> Optional[float]:
    return _icon_num(soup, r"icon-stotal")


def _get_ambientes(soup: BeautifulSoup, ld: dict) -> Optional[int]:
    val = _icon_int(soup, r"icon-ambiente")
    if val is not None:
        return val
    try:
        return int(float(str(ld["numberOfRooms"])))
    except (KeyError, ValueError, TypeError):
        return None


def _get_dormitorios(soup: BeautifulSoup, ld: dict) -> Optional[int]:
    val = _icon_int(soup, r"icon-dormitorio")
    if val is not None:
        return val
    try:
        return int(float(str(ld["numberOfBedrooms"])))
    except (KeyError, ValueError, TypeError):
        return None


def _get_banos(soup: BeautifulSoup, ld: dict) -> Optional[int]:
    val = _icon_int(soup, r"icon-bano")
    if val is not None:
        return val
    try:
        return int(float(str(ld["numberOfBathroomsTotal"])))
    except (KeyError, ValueError, TypeError):
        return None


def _get_toilettes(soup: BeautifulSoup) -> Optional[int]:
    return _icon_int(soup, r"icon-toilet")


def _get_floor(soup: BeautifulSoup) -> Optional[str]:
    val = _icon_num(soup, r"icon-piso")
    if val is not None:
        return str(int(val))
    return None


def _get_parking(soup: BeautifulSoup) -> Optional[bool]:
    val = _icon_num(soup, r"icon-cochera")
    if val is not None:
        return val > 0
    # Icon present but no number (e.g. "Cochera" without count)
    container = _icon_container(soup, r"icon-cochera")
    if container:
        text = container.get_text(" ", strip=True).lower()
        return "no" not in text
    return None


def _get_orientation(soup: BeautifulSoup) -> Optional[str]:
    container = _icon_container(soup, r"icon-orientaci")
    if container:
        text = container.get_text(" ", strip=True)
        m = re.search(r"\b(NE|NO|SE|SO|N|S|E|O)\b", text)
        if m:
            return _ORI_ABBR.get(m.group(1).upper(), m.group(1))
        for word in _ORI_WORDS:
            if word in text.lower():
                return word.capitalize()
    # Body text fallback
    body = soup.get_text(" ")
    for ori in ("Norte", "Sur", "Este", "Oeste", "Noreste", "Noroeste", "Sureste", "Suroeste"):
        if re.search(r"\b" + ori + r"\b", body, re.I):
            return ori
    return None


def _get_age_years(soup: BeautifulSoup) -> Optional[int]:
    container = _icon_container(soup, r"icon-antiguedad")
    if container:
        text = container.get_text(" ", strip=True)
        if re.search(r"estrenar", text, re.I):
            return 0
        val = _parse_num(text)
        if val is not None:
            return int(val)
    return None


def _get_condition(soup: BeautifulSoup) -> Optional[str]:
    # Key-value scan: look for "Estado" label next to a value
    for el in soup.find_all(string=re.compile(r"^estado$", re.I)):
        parent = el.find_parent()
        if parent:
            sibling = parent.find_next_sibling()
            if sibling:
                val = sibling.get_text(" ", strip=True)
                if val and len(val) < 40:
                    return val
    # Known condition strings in body text
    body = soup.get_text(" ")
    for cond in ("A estrenar", "Excelente estado", "Muy buen estado", "Buen estado", "Regular"):
        if re.search(re.escape(cond), body, re.I):
            return cond
    return None


def _get_expenses(soup: BeautifulSoup) -> Tuple[Optional[float], str]:
    el = (
        soup.find(attrs={"data-qa": re.compile(r"expens", re.I)}) or
        soup.find(class_=re.compile(r"expens|expensas", re.I))
    )
    if el:
        return _parse_price(el.get_text(" ", strip=True))
    return None, "ARS"


def _get_address(soup: BeautifulSoup, ld: dict) -> Optional[str]:
    # Primary: dedicated address class
    el = soup.find(class_=re.compile(r"location-address|LocationAddress", re.I))
    if el:
        return _clean_address(el.get_text(" ", strip=True))
    # Fallback: ld+json address object
    addr = ld.get("address")
    if isinstance(addr, dict):
        street_raw = (addr.get("streetAddress") or "").strip().rstrip(".")
        # Case 1 — clean: no commas → use the whole value (e.g. "Brasil al 300").
        # Case 2 — bloated: Zonaprop sometimes stuffs the entire address chain
        #   (postal code, province, country…) into streetAddress separated by
        #   commas (e.g. "Monseñor Larumbe 1059, B1640GXU Martínez, Provincia
        #   de Buenos Aires, Argentina, …").  Take only the first segment.
        street = street_raw.split(",")[0].strip() if "," in street_raw else street_raw

        # addressRegion holds the neighbourhood or municipality (e.g. "Martínez", "San Isidro")
        region = (addr.get("addressRegion") or "").strip()
        parts = [p for p in [street, region] if p]
        if parts:
            return _clean_address(", ".join(parts))
    elif isinstance(addr, str) and addr.strip():
        return _clean_address(addr.strip())
    return None


def _get_description(soup: BeautifulSoup, ld: dict) -> Optional[str]:
    # ld+json is the most complete source
    desc = (ld.get("description") or "").strip()
    if desc:
        return desc[:2000]
    # DOM: classic id, then data-qa
    el = (
        soup.find(id="longDescription") or
        soup.find(attrs={"data-qa": re.compile(r"descrip", re.I)})
    )
    if el:
        return el.get_text(" ", strip=True)[:2000]
    return None


def _get_amenities(soup: BeautifulSoup) -> Optional[List[str]]:
    seen: set = set()
    items: List[str] = []

    # Primary: scan section-main-features li items for non-standard icons.
    # Standard icons (numeric fields) are excluded; the rest are descriptive amenities.
    _STANDARD_ICONS = re.compile(
        r"icon-(stotal|scubierta|ambiente|dormitorio|bano|cochera|"
        r"antiguedad|orientaci|piso|toilete|toilet)",
        re.I,
    )
    features_section = soup.find(class_=re.compile(r"section-main-features", re.I))
    if features_section:
        for li in features_section.find_all("li"):
            icon_els = li.find_all(class_=re.compile(r"icon-", re.I))
            has_standard = any(
                _STANDARD_ICONS.search(" ".join(el.get("class", [])))
                for el in icon_els
            )
            if not has_standard and icon_els:
                t = li.get_text(" ", strip=True)
                if 1 < len(t) < 80 and t.lower() not in seen:
                    seen.add(t.lower())
                    items.append(t)

    # Fallback: look for dedicated amenity/tag elements
    if not items:
        for cls in ["amenity", "tag-item", "pill-item", "service-item"]:
            for el in soup.find_all(class_=re.compile(cls, re.I)):
                t = el.get_text(" ", strip=True)
                if 2 < len(t) < 60 and t.lower() not in seen:
                    seen.add(t.lower())
                    items.append(t)

    return items[:20] if items else None


# ══════════════════════════════════════════════════════════════════════════════
# Gallery extraction — inline `pictures` blob first, then DOM/ld+json
# ══════════════════════════════════════════════════════════════════════════════

_IMAGE_URL_KEYS = (
    "resizeUrl1200x1200",
    "url1200x1200",
    "resizeUrl720x532",
    "url720x532",
    "url730x532",
    "resizeUrl360x266",
    "url360x266",
    "resizeUrl215x159",
    "url215x159",
    "url100x75",
)

_PICTURES_KEY_RE = re.compile(r"""['"]pictures['"]\s*:\s*""")

_NON_PHOTO_RE = re.compile(r"\.(?:svg|gif|mp4|webm|mov|m3u8)(?:[?#]|$)", re.I)


def _is_photo_url(url: Any) -> bool:
    """True for an absolute http(s) photo URL — never an icon, GIF or video."""
    if not isinstance(url, str):
        return False
    if not url.startswith("http"):
        return False
    if _NON_PHOTO_RE.search(url):
        return False
    return True


def _pick_picture_url(item: Dict[str, Any]) -> str:
    """Best stored variant of one pictures entry (largest size first)."""
    if not isinstance(item, dict):
        return ""
    for key in _IMAGE_URL_KEYS:
        url = item.get(key)
        if _is_photo_url(url):
            return url
    for key, url in item.items():
        if "url" in str(key).lower() and _is_photo_url(url):
            return url
    return ""


def _basename_from_url(url: str) -> str:
    if not isinstance(url, str):
        return ""
    # drop query string
    if "?" in url:
        url = url.split("?", 1)[0]
    # normalize resize path to plain path for comparison
    url = url.replace("/avisos/resize/", "/avisos/")
    return url.rstrip("/").split("/")[-1]


def _images_from_pictures(html: str, dom_names: Optional[Set[str]] = None) -> List[str]:
    """Complete gallery from the inline pictures array, selected with DOM overlap."""
    if not html:
        return []

    dom_names = dom_names or set()
    decoder = json.JSONDecoder()
    candidates: List[Dict[str, Any]] = []

    for match in _PICTURES_KEY_RE.finditer(html):
        # require only whitespace between key and '['
        i = match.end()
        while i < len(html) and html[i].isspace():
            i += 1
        if i >= len(html) or html[i] != '[':
            continue
        try:
            items, _ = decoder.raw_decode(html, i)
        except ValueError:
            continue
        if not isinstance(items, list):
            continue
        entries: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            mtype = item.get("multimediaTypeId")
            if mtype is not None and str(mtype) != "2":
                continue
            entries.append(item)
        if not entries:
            continue
        # sort by order only if every entry has an int order
        if all(isinstance(e.get("order"), int) for e in entries):
            entries_sorted = sorted(entries, key=lambda it: it.get("order", 0))
        else:
            entries_sorted = list(entries)
        urls = [url for url in map(_pick_picture_url, entries_sorted) if url]
        if not urls:
            continue
        # overlap with DOM mosaic basenames
        cand_names = {_basename_from_url(u) for u in urls}
        overlap = len(cand_names & dom_names) if dom_names else 0
        candidates.append(
            {
                "urls": urls,
                "overlap": overlap,
                "is_sq": html[match.start() - 1 : match.start() + 1].strip().startswith("'"),
                "start": match.start(),
            }
        )

    if not candidates:
        return []

    def score(c: Dict[str, Any]):
        if dom_names:
            return (c["overlap"], len(c["urls"]), -c["start"])
        # prefer first single-quoted match, then longest
        return (1 if c["is_sq"] else 0, len(c["urls"]), -c["start"])

    best = max(candidates, key=score)
    return _dedupe_images(best["urls"])


def _images_from_dom(soup: BeautifulSoup) -> List[str]:
    collected: List[str] = []
    media_root = soup.find(id="multimedia-content") or soup.find(id="new-gallery-portal")
    if not media_root:
        return collected

    for img in media_root.find_all("img"):
        for attr in ["src", "data-src", "data-lazy-src", "currentSrc"]:
            src = img.get(attr) or ""
            if _is_photo_url(src) and src not in collected:
                collected.append(src)
        for attr in ["srcset", "data-srcset"]:
            srcset = img.get(attr) or ""
            if not srcset:
                continue
            for entry in srcset.split(","):
                parts = entry.strip().split()
                if parts and _is_photo_url(parts[0]) and parts[0] not in collected:
                    collected.append(parts[0])

    for el in media_root.find_all(class_=re.compile(r"imageGrid-module__imgProperty", re.I)):
        style = el.get("style") or ""
        if 'url(' in style:
            try:
                start = style.find('url(') + 4
                if start < len(style) and style[start] in ("'", '"'):
                    start += 1
                end = style.find(")", start)
                if end == -1:
                    continue
                url_cand = style[start:end].strip().strip("'").strip('"')
                if _is_photo_url(url_cand) and url_cand not in collected:
                    collected.append(url_cand)
            except Exception:
                pass
        for attr in ["data-src", "data-url", "data-image"]:
            v = el.get(attr) or ""
            if _is_photo_url(v) and v not in collected:
                collected.append(v)
    return collected


def _images_from_ld(ld: dict) -> List[str]:
    result: List[str] = []
    img_data = ld.get("image") if isinstance(ld, dict) else None
    if isinstance(img_data, str) and _is_photo_url(img_data):
        return [img_data]
    if isinstance(img_data, list):
        for i in img_data:
            if isinstance(i, str) and _is_photo_url(i):
                result.append(i)
            elif isinstance(i, dict):
                for k in ("url", "contentUrl"):
                    u = i.get(k)
                    if isinstance(u, str) and _is_photo_url(u):
                        result.append(u)
                        break
        return result
    return []


def _get_images(soup: BeautifulSoup, ld: dict, html: str = "") -> Optional[List[str]]:
    """Gallery for a detail page, richest source first (pictures -> DOM -> ld+json)."""
    dom_list = _images_from_dom(soup)
    dom_names = {_basename_from_url(u) for u in dom_list}
    sources = (
        ("pictures", _images_from_pictures(html, dom_names)),
        ("dom", dom_list),
        ("ld+json", _images_from_ld(ld)),
    )
    source, images = max(sources, key=lambda pair: len(pair[1]))
    if not images:
        return None
    if source != "pictures":
        logger.debug("ZP gallery: %s supplied the photos (%d)", source, len(images))
    limit = getattr(settings, "max_gallery_images", 60)
    return images[: limit] if limit else images


def _dedupe_images(urls: List[str]) -> List[str]:
    """Deduplicate image URLs, preferring the highest resolution variant."""
    seen: Dict[str, dict] = {}
    for url in urls:
        if not isinstance(url, str):
            continue
        # strip query and normalize resize/plain path for key
        u = url.split("?", 1)[0]
        u = u.replace("/avisos/resize/", "/avisos/")
        key = re.sub(r"/\d{2,4}x\d{2,4}/", "/SIZE/", u)
        size_m = re.search(r"/(\d+)x\d+/", url)
        size = int(size_m.group(1)) if size_m else 0
        # prefer /resize/ variant on size tie
        prefer_resize = "/avisos/resize/" in url
        if key not in seen:
            seen[key] = {"url": url, "size": size, "resize": prefer_resize}
        else:
            old = seen[key]
            if size > old["size"] or (size == old["size"] and prefer_resize and not old["resize"]):
                seen[key] = {"url": url, "size": size, "resize": prefer_resize}
    return [v["url"] for v in seen.values()]


def _get_publisher(soup: BeautifulSoup, ld: dict) -> Optional[str]:
    PLATFORM_NAMES = {"zonaprop", "argenprop", "mercadolibre", "properati"}

    def is_real_agent(name: str) -> bool:
        return bool(name and name.strip().lower() not in PLATFORM_NAMES and len(name.strip()) > 2)

    # Priority 1: ld+json — scan all blocks for an agent/org schema
    AGENT_TYPES = {"RealEstateAgent", "RealEstateAgency", "LocalBusiness", "Person"}
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            if not isinstance(data, dict):
                continue
            if data.get("@type") in AGENT_TYPES and is_real_agent(data.get("name", "")):
                return data["name"].strip()
            for field in ["author", "seller", "publisher", "agent", "broker"]:
                sub = data.get(field)
                if isinstance(sub, dict) and is_real_agent(sub.get("name", "")):
                    return sub["name"].strip()
        except Exception:
            pass

    # Priority 2: publisherData CSS-Module classes — use find(class_=re.compile())
    # because select_one('[class*="..."]') can choke on the hashed suffixes.
    for pattern in [
        r"publisherData-module__publisher-name",  # <h3> exact name element
        r"publisherData-module__name-container",   # wrapper div
        r"publisherData-module__card-columns",     # columns div
        r"publisherData-module__card-info",        # info div
    ]:
        el = soup.find(class_=re.compile(pattern, re.I))
        if el:
            name = el.get_text(" ", strip=True)
            if is_real_agent(name):
                return name

    # Priority 3: other DOM selectors
    for sel in [
        '[class*="react-publisher-card-property"]',
        '[data-qa="linkMicrositioAnunciante"]',
        '[data-qa="publisher-name"]',
        '[data-qa="ANUNCIANTE_NAME"]',
        '[class*="publisher-name"]',
        '[class*="publisherName"]',
        '[class*="real-estate-name"]',
        '[class*="agency-name"]',
    ]:
        el = soup.select_one(sel)
        if el:
            name = el.get_text(" ", strip=True)
            if is_real_agent(name):
                return name

    return None


def _get_publisher_phone(ld: dict) -> Optional[str]:
    raw = str(ld.get("telephone") or "").strip()
    return normalize_phone(raw)


def _get_published_at(soup: BeautifulSoup, ld: dict) -> Optional[str]:
    # ld+json datePosted (from House/Apartment block)
    pub = (ld.get("datePosted") or ld.get("datePublished") or "").strip()
    if pub:
        return pub[:10]
    # Inline script variable: const antiquity = 'Publicado hace X días'
    for script in soup.find_all("script"):
        text = script.string or ""
        m = re.search(r"const\s+antiquity\s*=\s*['\"]([^'\"]+)['\"]", text)
        if m:
            parsed = _parse_pub_date(m.group(1))
            if parsed:
                return parsed
    # Body text fallback (catches other "Publicado" mentions)
    m = re.search(r"Publicado.{0,80}", soup.get_text(" "), re.I)
    return _parse_pub_date(m.group(0)) if m else None


# ── Shared parsers ────────────────────────────────────────────────────────────

def _clean_address(address: str) -> str:
    if not address:
        return address
    address = re.sub(r"\s+al\s+", " ", address)
    parts = [p.strip() for p in address.split(",") if p.strip()]
    deduped = [parts[0]] if parts else []
    for part in parts[1:]:
        if part.lower() != deduped[-1].lower():
            deduped.append(part)
    return ", ".join(deduped)


def _parse_price(text: str) -> Tuple[Optional[float], str]:
    return parse_price(text)


def _parse_num(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r"([\d]+(?:[.,]\d+)?)", text.replace(".", ""))
    if m:
        try:
            return float(m.group(1).replace(",", "."))
        except ValueError:
            pass
    return None


def _parse_int(text: str) -> Optional[int]:
    m = re.search(r"\d+", text)
    return int(m.group()) if m else None


def _parse_pub_date(text: str) -> Optional[str]:
    if not text:
        return None
    text = text.strip()

    m = re.search(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})", text)
    if m:
        try:
            d = datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            return d.isoformat()
        except ValueError:
            pass

    today = datetime.date.today()

    m = re.search(r"hace\s+(\d+)\s+h", text, re.IGNORECASE)
    if m:
        return today.isoformat()

    m = re.search(r"hace\s+(\d+)\s+d", text, re.IGNORECASE)
    if m:
        return (today - datetime.timedelta(days=int(m.group(1)))).isoformat()

    m = re.search(r"hace\s+(\d+)\s+sem", text, re.IGNORECASE)
    if m:
        return (today - datetime.timedelta(weeks=int(m.group(1)))).isoformat()

    m = re.search(r"hace\s+(\d+)\s+mes", text, re.IGNORECASE)
    if m:
        return (today - datetime.timedelta(days=int(m.group(1)) * 30)).isoformat()

    m = re.search(r"hace\s+(?:más\s+de\s+)?(\d+)\s+año", text, re.IGNORECASE)
    if m:
        return (today - datetime.timedelta(days=int(m.group(1)) * 365)).isoformat()

    if re.search(r"más de\s+\d*\s*año", text, re.IGNORECASE):
        return (today - datetime.timedelta(days=365)).isoformat()

    return None
