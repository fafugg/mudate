import asyncio
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Set

import httpx
from bs4 import BeautifulSoup

from .portal_coords import extract_mercadolibre
from .base import BaseScraper, UA, coerce_float, coerce_int
from config import settings

logger = logging.getLogger(__name__)

BASE_URL = "https://inmuebles.mercadolibre.com.ar"
ML_PAGE_SIZE = 48  # MercadoLibre shows 48 results per page


async def _extract_paging_info(page) -> dict:
    """Extract total pages and total results from MercadoLibre's __PRELOADED_STATE__.

    Returns dict with keys: total, totalPages.
    Returns empty dict on failure.
    """
    try:
        info = await page.evaluate(r"""() => {
            try {
                const state = window.__PRELOADED_STATE__;
                // ML embeds results count in various places — try common paths
                if (state && state.initialState) {
                    const s = state.initialState;
                    // path1: results dict
                    if (s.results && s.results.paging) {
                        const p = s.results.paging;
                        return { total: p.total || 0, totalPages: Math.ceil((p.total || 0) / (p.limit || 48)) };
                    }
                }
            } catch(e) {}
            return null;
        }""")
        if info and info.get("total"):
            return info
    except Exception:
        pass

    # Fallback: extract from "Resultados: N" text in the page header
    try:
        text = await page.evaluate(r"""() => {
            const el = document.querySelector('[class*="quantity-results"], [class*="results-count"], .ui-search-search-result__quantity-results');
            return el ? el.textContent : '';
        }""")
        if text:
            m = re.search(r"([\d.]+)\s*resultado", text, re.IGNORECASE)
            if m:
                total = int(m.group(1).replace(".", ""))
                return {"total": total, "totalPages": max(1, (total + ML_PAGE_SIZE - 1) // ML_PAGE_SIZE)}
    except Exception:
        pass

    # Fallback: extract from <title> tag (e.g. "1.234 resultados...")
    try:
        title = await page.title()
        m = re.match(r"([\d.]+)", title)
        if m:
            total = int(m.group(1).replace(".", ""))
            if total > 0:
                return {"total": total, "totalPages": max(1, (total + ML_PAGE_SIZE - 1) // ML_PAGE_SIZE)}
    except Exception:
        pass

    return {}


class MercadoLibreScraper(BaseScraper):
    BASE_URL = BASE_URL

    def _page_url(self, search_filter: str, offset: int) -> str:
        base = f"{BASE_URL}{search_filter}"
        if offset <= 0:
            return base
        sep = "&" if "?" in search_filter else "?"
        return f"{base}{sep}_Desde_{offset}_NoIndex_True"

    async def scrape_search(
        self,
        search_filter: str,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        existing_ids: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        seen_ids: set = set()
        total_items = 0
        total_pages = 500  # fallback cap until paging info is extracted
        consecutive_empty = 0

        async with self.launch_browser() as search_page:
            context = search_page.context

            # Phase 1: Navigate to first page
            url = f"{BASE_URL}{search_filter}"
            if progress_callback:
                progress_callback(
                    f"Cargando página 1 — {len(results)} propiedades",
                    len(results),
                    total_items,
                )

            await search_page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2)

            # Extract paging info from first page
            paging_info = await _extract_paging_info(search_page)
            if paging_info:
                total_items = paging_info.get("total", 0)
                total_pages = paging_info.get("totalPages", 500)
                logger.info("ML paging info: %d total results, %d pages", total_items, total_pages)

            # Collect all cards across all pages first (phase 1)
            all_cards: List[Dict[str, Any]] = []
            current_page = 1
            while current_page <= total_pages:
                if cancel_check and cancel_check():
                    break

                card_listings = self._extract_from_json_ld(await search_page.content())
                if not card_listings:
                    break

                page_added = 0
                for card in card_listings:
                    se_id = card.get("search_engine_id") or ""
                    if se_id in seen_ids:
                        continue
                    seen_ids.add(se_id)
                    all_cards.append(card)
                    page_added += 1

                if page_added == 0:
                    consecutive_empty += 1
                    if consecutive_empty >= 2:
                        logger.warning(
                            "ML pagination stopped: %d consecutive pages with no new listings",
                            consecutive_empty,
                        )
                        break
                else:
                    consecutive_empty = 0

                next_clicked = await self._click_next_page(search_page)
                if not next_clicked:
                    next_offset = (current_page) * ML_PAGE_SIZE + 1
                    next_url = self._page_url(search_filter, next_offset)
                    try:
                        nav_resp = await search_page.goto(
                            next_url, wait_until="domcontentloaded", timeout=30000
                        )
                        await asyncio.sleep(2)
                        if nav_resp and nav_resp.status == 200:
                            next_clicked = True
                    except Exception:
                        pass

                if not next_clicked:
                    break

                current_page += 1
                await asyncio.sleep(self.delay)

            if cancel_check and cancel_check():
                self.last_paging_info = {"total": total_items, "totalPages": total_pages} if total_items else {}
                return results

            # Phase 2: visit detail pages — parallel with semaphore, reuse tabs
            total = len(all_cards)
            completed = 0
            sem = asyncio.Semaphore(2)
            headless = True

            async def _process_card(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                nonlocal completed
                if cancel_check and cancel_check():
                    return None
                se_id = card.get("search_engine_id") or ""
                is_known = bool(existing_ids and se_id and se_id in existing_ids)

                if progress_callback:
                    action = "Verificando precio" if is_known else "Descargando detalle"
                    progress_callback(
                        f"{action} {min(completed + 1, total)}/{total}",
                        completed,
                        total,
                    )

                if card.get("url") and not is_known:
                    async with sem:
                        if cancel_check and cancel_check():
                            return None
                        detail_page = await context.new_page()
                        _BLOCK = {"media", "font"}
                        try:
                            await detail_page.route(
                                "**/*",
                                lambda route, req, b=_BLOCK: (
                                    route.abort() if req.resource_type in b else route.continue_()
                                ),
                            )
                        except Exception:
                            pass
                        try:
                            detail = await _scrape_detail(detail_page, card["url"])
                            if detail:
                                card.update({k: v for k, v in detail.items() if v is not None})
                        finally:
                            try:
                                await detail_page.close()
                            except Exception:
                                pass
                # If known, skip detail fetch entirely (price check can be added later if needed)

                card["price_per_m2"] = self.compute_price_per_m2(
                    card.get("price"), card.get("covered_m2") or card.get("total_m2")
                )
                completed += 1
                if progress_callback:
                    action = "Verificando precio" if is_known else "Descargando detalle"
                    progress_callback(
                        f"{action} {completed}/{total}",
                        completed,
                        total,
                    )
                return card

            raw_results = await asyncio.gather(*[_process_card(c) for c in all_cards], return_exceptions=True)
            for r in raw_results:
                if isinstance(r, Exception):
                    logger.error("ML card processing error: %s", r)
                    continue
                if r:
                    results.append(r)

        self.last_paging_info = {"total": total_items, "totalPages": total_pages} if total_items else {}
        return results

    async def _click_next_page(self, page) -> bool:
        """Click the 'Siguiente' (Next) pagination button. Returns True if successful."""
        try:
            # Dismiss any overlays (coach marks, cookie consent)
            await page.evaluate("""() => {
                // Remove coach marks overlay
                document.querySelectorAll('.andes-coach-marks__overlay, .andes-coach-marks').forEach(el => el.remove());
                // Click cookie consent buttons if present
                const cookieBtns = document.querySelectorAll('[class*="cookie-consent"] button, [class*="cookie"] button');
                cookieBtns.forEach(btn => {
                    if (btn.textContent.includes('Aceptar') || btn.textContent.includes('OK') || btn.textContent.includes('Entendido')) {
                        btn.click();
                    }
                });
            }""")
            await asyncio.sleep(0.5)

            # Get current page number
            current_page = await page.evaluate("""() => {
                const el = document.querySelector('.andes-pagination__button--current');
                return el ? parseInt(el.textContent.trim()) : 0;
            }""")

            # Find the next page button by aria-label
            next_btn = await page.query_selector(f'a[aria-label="Ir a la página {current_page + 1}"]')

            if not next_btn:
                # Fallback: find any non-disabled, non-current pagination button
                next_btn = await page.query_selector(
                    'li.andes-pagination__button:not(.andes-pagination__button--disabled):not(.andes-pagination__button--current) a'
                )

            if not next_btn:
                return False

            # Click the next button and wait for navigation
            # Use expect_navigation to handle the page change properly
            try:
                async with page.expect_navigation(timeout=10000):
                    await page.evaluate("(el) => { el.click(); }", next_btn)
            except Exception:
                # Navigation might not always trigger a full page load
                pass

            # Wait for the new page to load
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
            await asyncio.sleep(2)

            # Verify we're on the next page
            new_page = await page.evaluate("""() => {
                const el = document.querySelector('.andes-pagination__button--current');
                return el ? parseInt(el.textContent.trim()) : 0;
            }""")

            return new_page > current_page

        except Exception as e:
            logger.error("ML pagination error: %s: %s", type(e).__name__, e)
            return False

    def _extract_from_json_ld(self, html: str) -> List[Dict[str, Any]]:
        """Extract listings from the JSON-LD script tag and polycard JSON."""
        try:
            # Extract from JSON-LD
            m = re.search(
                r'<script\s+type="application/ld\+json"[^>]*>(.*?)</script>',
                html,
                re.S,
            )
            if not m:
                return []

            data = json.loads(m.group(1))
            graph = data.get("@graph", []) if isinstance(data, dict) else []

            listings = []
            for item in graph:
                if item.get("@type") != "RealEstateListing":
                    continue
                parsed = _parse_json_ld_listing(item)
                if parsed and parsed.get("url"):
                    listings.append(parsed)

            # Extract addresses from polycard JSON
            polycard_addresses = _extract_polycard_addresses(html)

            # Merge polycard addresses into listings (match by position)
            for i, listing in enumerate(listings):
                if i < len(polycard_addresses) and polycard_addresses[i]:
                    listing["address"] = polycard_addresses[i]

            return listings
        except Exception as e:
            logger.error("ML JSON-LD extraction error: %s: %s", type(e).__name__, e)
            return []


def _parse_json_ld_listing(item: dict) -> Optional[Dict[str, Any]]:
    try:
        offers = item.get("offers", {})
        price = offers.get("price")
        currency = (offers.get("priceCurrency") or "USD").upper()
        if currency not in ("USD", "ARS"):
            currency = "USD"

        url = offers.get("url", "")
        se_id = ""
        m = re.search(r"(MLA-\d+)", url)
        if m:
            se_id = m.group(1)

        # Extract property type from URL domain
        # e.g. casa.mercadolibre.com.ar → Casa, departamento.mercadolibre.com.ar → Departamento
        prop_type = None
        url_lower = url.lower()
        type_map = {
            "casa.": "Casa",
            "departamento.": "Departamento",
            "ph.": "PH",
            "terreno.": "Terreno",
            "local.": "Local Comercial",
            "oficina.": "Oficina",
        }
        for domain_prefix, type_name in type_map.items():
            if domain_prefix in url_lower:
                prop_type = type_name
                break

        # Also try from listing name
        name = item.get("name", "")
        if not prop_type and name:
            name_lower = name.lower()
            if "casa" in name_lower or "chalet" in name_lower:
                prop_type = "Casa"
            elif "departamento" in name_lower or "depto" in name_lower or "dúplex" in name_lower or "duplex" in name_lower:
                prop_type = "Departamento"
            elif "ph" in name_lower.split():
                prop_type = "PH"
            elif "local" in name_lower:
                prop_type = "Local Comercial"
            elif "oficina" in name_lower:
                prop_type = "Oficina"

        addr = item.get("address", {})
        locality = addr.get("addressLocality", "")
        region = addr.get("addressRegion", "")
        address = ", ".join(filter(None, [locality, region]))

        floor_size = item.get("floorSize", {})
        # The card's floorSize is the single m² figure ML shows on the
        # polycard, which for houses is the COVERED surface (a 450 m² lot
        # with a 132 m² house shows "132 m²").  Store it as covered_m2 only:
        # persist_listings() merges every non-None card field over the stored
        # record on each run, so a fabricated total_m2 would clobber the
        # correct total extracted from the detail page on the next daily run.
        covered_from_card = (
            coerce_float(floor_size.get("value")) if floor_size.get("unitCode") == "MTK" else None
        )

        seller = item.get("seller", {})
        real_estate = seller.get("name") if isinstance(seller, dict) else None

        published_at = item.get("datePosted")

        image = item.get("image", "")
        images = [image] if image and image.startswith("http") else []

        # Extract dormitorios from name (e.g. "3 dormitorios")
        dormitorios = None
        m = re.search(r"(\d+)\s*dorm", name, re.IGNORECASE)
        if m:
            dormitorios = int(m.group(1))

        return {
            "search_engine_id": se_id,
            "type": prop_type,
            "ambientes": coerce_int(item.get("numberOfRooms")),
            "dormitorios": dormitorios,
            "banos": None,
            "price": coerce_float(price),
            "currency": currency,
            "address": address or None,
            "covered_m2": covered_from_card,
            "total_m2": None,  # only the detail page knows the real total surface
            "real_estate": real_estate,
            "published_at": published_at,
            "url": url,
            "images": images or None,
        }
    except Exception as e:
        logger.error("ML parse error: %s: %s", type(e).__name__, e)
        return None


_IMAGES_READY_JS = """() => {
    const imgs = document.querySelectorAll('img[src*="mlstatic"], img[src*="cdn"]');
    return imgs.length >= 2;
}"""

# MercadoLibre serves two PDP layouts. The legacy one renders
# `img.gallery-image__image` with the full photo in src; the current one renders
# `img.ui-pdp-gallery__figure__image`, whose src is the `-O.webp` preview and
# whose `data-zoom` is the full `-F.webp` photo. Reading only the legacy class
# left every listing on the new layout with no images, so both are collected —
# one URL per img (zoom when present, src otherwise) so a preview is never
# stored next to its own full-size copy.
_OPEN_GALLERY_JS = """() => {
    const candidates = document.querySelectorAll(
        'button, [role="button"], a[class*="gallery"], a[class*="photo"]'
    );
    for (const el of candidates) {
        const rect = el.getBoundingClientRect();
        if (!rect.width || !rect.height) continue;
        const label = `${el.innerText || ''} ${el.getAttribute('aria-label') || ''}`.trim();
        if (/^\\d+\\s*fotos?$/i.test(label) ||
            /ver\\s+(todas\\s+)?(las\\s+)?fotos?/i.test(label) ||
            /\\d+\\s*fotos?/i.test(label)) {
            el.click();
            return true;
        }
    }
    return false;
}"""

_GALLERY_IMAGES_JS = """() => {
    const byPhoto = new Map();
    const push = (u, preferred = false) => {
        if (!u || typeof u !== 'string') return;
        if (!u.startsWith('http')) return;
        if (/\.svg(\?|$)/i.test(u)) return;
        if (u.includes('photo_placeholder')) return;
        if (u.includes('similar')) return;
        if (/recommendation|recomendad/i.test(u)) return;
        const clean = u.split('?')[0];
        const key = clean.replace(/-[OF](?:-[^./?]+)?(?=\.(?:jpe?g|png|webp)$)/i, '');
        const isFull = preferred || /-F(?:-[^./?]+)?\.(?:jpe?g|png|webp)(?:\?|$)/i.test(u);
        const current = byPhoto.get(key);
        if (!current || (isFull && !current.preferred)) {
            byPhoto.set(key, {url: u, preferred: isFull});
        }
    };
    // Prefer the full-size zoom URL over the image's thumbnail src.
    for (const img of document.querySelectorAll('img.ui-pdp-gallery__figure__image')) {
        if (img.matches('[class*="recommend"], [class*="similar"]') ||
            img.closest('[class*="recommend"], [class*="similar"]')) continue;
        const zoom = img.getAttribute('data-zoom');
        push(zoom || img.getAttribute('src'), !!zoom);
    }
    for (const img of document.querySelectorAll('img.gallery-image__image')) {
        if (img.matches('[class*="recommend"], [class*="similar"]') ||
            img.closest('[class*="recommend"], [class*="similar"]')) continue;
        push(img.getAttribute('src'));
    }
    // Expanded gallery/dialog layouts and thumbnail strips.
    for (const img of document.querySelectorAll(
        '.ui-pdp-gallery img, [role="dialog"] img, [class*="gallery"] img, ' +
        '[class*="modal"] img, .slick-slide img'
    )) {
        if (img.matches('[class*="recommend"], [class*="similar"]') ||
            img.closest('[class*="recommend"], [class*="similar"]')) continue;
        const zoom = img.getAttribute('data-zoom');
        push(zoom || img.getAttribute('src') || img.getAttribute('data-src'), !!zoom);
    }
    for (const el of document.querySelectorAll('[class*="gallery"] [style*="background"], .ui-pdp-gallery [style*="background"]')) {
        const style = el.getAttribute('style') || '';
        const m = style.match(/url\((https?:\/\/[^)]+)\)/);
        if (m) push(m[1]);
    }
    // Last-resort lazy/source attributes, excluding unrelated recommendations.
    for (const img of document.querySelectorAll('[class*="gallery"] img, [role="dialog"] img')) {
        if (img.matches('[class*="recommend"], [class*="similar"]') ||
            img.closest('[class*="recommend"], [class*="similar"]')) continue;
        const srcset = img.getAttribute('srcset') || img.getAttribute('data-srcset') || '';
        srcset.split(',').forEach(entry => {
            const parts = entry.trim().split(/\s+/);
            if (parts[0]) push(parts[0]);
        });
    }
    return [...byPhoto.values()].map(item => item.url).slice(0, 80);
}"""

_SCROLL_GALLERY_JS = """() => {
    const roots = [...document.querySelectorAll(
        '[role="dialog"], [class*="gallery"], [class*="modal"]'
    )].filter(el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    });
    const root = roots.sort((a, b) =>
        b.querySelectorAll('img').length - a.querySelectorAll('img').length
    )[0];
    if (!root) return false;
    const scrollable = [...root.querySelectorAll('*'), root].find(el =>
        el.scrollHeight > el.clientHeight + 20
    );
    if (!scrollable) return false;
    const before = scrollable.scrollTop;
    scrollable.scrollTop = Math.min(
        before + Math.max(scrollable.clientHeight * 0.8, 300),
        scrollable.scrollHeight
    );
    return scrollable.scrollTop !== before;
}"""


async def _expand_gallery(page) -> None:
    """Open MercadoLibre's photo-count control and reveal lazy gallery images."""
    try:
        opened = await page.evaluate(_OPEN_GALLERY_JS)
        if not opened:
            return
        await page.wait_for_timeout(600)
        previous_count = 0
        unchanged = 0
        for _ in range(12):
            count = len(await page.evaluate(_GALLERY_IMAGES_JS))
            if count == previous_count:
                unchanged += 1
                if unchanged >= 2:
                    break
            else:
                unchanged = 0
                previous_count = count
            if not await page.evaluate(_SCROLL_GALLERY_JS):
                break
            await page.wait_for_timeout(150)
    except Exception as e:
        logger.debug("ML gallery expansion failed: %s: %s", type(e).__name__, e)


def _merge_gallery_images(*galleries: List[str]) -> List[str]:
    """Deduplicate gallery URLs by photo identity, keeping full-size variants."""
    images: List[str] = []
    positions: Dict[str, int] = {}
    full_variant = re.compile(r"-F(?:-[^./?]+)?\.(?:jpe?g|png|webp)(?:\?|$)", re.I)
    for gallery in galleries:
        for url in gallery:
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            clean = url.split("?", 1)[0]
            key = re.sub(
                r"-[OF](?:-[^./?]+)?(?=\.(?:jpe?g|png|webp)$)",
                "",
                clean,
                flags=re.I,
            )
            if key not in positions:
                positions[key] = len(images)
                images.append(url)
                continue
            index = positions[key]
            if full_variant.search(url) and not full_variant.search(images[index]):
                images[index] = url
    return images


_SPECS_READY_JS = """() => {
    return [...document.querySelectorAll('table th')]
        .some(th => /superficie/i.test(th.textContent || ''));
}"""


async def _wait_ok(page, script: str, timeout: int) -> bool:
    """Wait for a page condition, returning False instead of raising."""
    try:
        await page.wait_for_function(script, timeout=timeout)
        return True
    except Exception:
        return False


def _extract_number(text: str) -> Optional[float]:
    """First number in a value that may carry a unit, e.g. '401 m²' → 401.

    The matched text is handed to coerce_float untouched: it already knows
    Argentine formatting, so '202,4' → 202.4 and '1.234' → 1234.  Pre-swapping
    the comma (as this used to do) made coerce_float read the decimal point as
    a thousands separator, turning '202,4' into 2024.
    """
    m = re.search(r"([\d.,]+)", text)
    if m:
        return coerce_float(m.group(1))
    return None


def _apply_specs(result: Dict[str, Any], specs: Dict[str, str]) -> None:
    """Map ML's label→value spec rows onto house fields, in place.

    Also enforces the surface invariant: the total can never be smaller than
    the covered area.  When a seller fills the two fields inconsistently, the
    covered value is kept (it drives price/m²) and the impossible total is
    dropped instead of persisting a nonsensical pair.
    """
    if "Superficie total" in specs:
        result["total_m2"] = _extract_number(specs["Superficie total"])
    if "Superficie cubierta" in specs:
        result["covered_m2"] = _extract_number(specs["Superficie cubierta"])
    if "Dormitorios" in specs:
        result["dormitorios"] = coerce_int(specs["Dormitorios"])
    if "Baños" in specs:
        result["banos"] = coerce_int(specs["Baños"])
    if "Cocheras" in specs:
        result["parking"] = coerce_int(specs["Cocheras"]) > 0
    if "Antigüedad" in specs:
        m = re.search(r"(\d+)", specs["Antigüedad"])
        if m:
            result["age_years"] = int(m.group(1))
    if "Ambientes" in specs:
        result["ambientes"] = coerce_int(specs["Ambientes"])
    if "Cantidad de pisos" in specs:
        result["floor"] = specs["Cantidad de pisos"]

    total, covered = result.get("total_m2"), result.get("covered_m2")
    if total is not None and covered is not None and total < covered:
        logger.warning(
            "ML specs: total_m2 (%s) < covered_m2 (%s) — dropping total", total, covered
        )
        result["total_m2"] = None


def _specs_from_html(html: str) -> Dict[str, str]:
    """Read the label→value spec rows out of a detail page's HTML tables."""
    soup = BeautifulSoup(html, "lxml")
    specs: Dict[str, str] = {}
    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            th, td = row.find("th"), row.find("td")
            if th and td:
                specs[th.get_text(strip=True)] = td.get_text(strip=True)
    return specs


async def _fetch_specs_http(url: str) -> Dict[str, str]:
    """GET a detail page without a browser and return its spec rows.

    Returns {} on any redirect or non-200 answer: closed listings 302 to a
    search page, and reading surfaces out of an unrelated page would be worse
    than having none.
    """
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=20) as client:
            resp = await client.get(url, headers={
                "User-Agent": UA,
                "Accept-Language": "es-AR,es;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            })
        if resp.status_code != 200:
            return {}
        return _specs_from_html(resp.text)
    except Exception as e:
        logger.error("ML HTTP specs fetch failed %s: %s: %s", url[-60:], type(e).__name__, e)
        return {}


async def _detail_from_http(url: str) -> Dict[str, Any]:
    """Detail fields recoverable for a listing the browser could not open."""
    specs = await _fetch_specs_http(url)
    result: Dict[str, Any] = {}
    if specs:
        _apply_specs(result, specs)
    return result


def _redirected_away(url: str, page_url: str) -> bool:
    """True when a listing URL ended up somewhere else (usually a search page).

    A closed listing serves the search page directly (302) or hydrates the PDP
    and only then soft-navigates to it.  Either way the final page belongs to
    no listing, so its card images, description and surfaces must never be
    written to this record — the search page's first card image is what a
    missed redirect left on the affected listings.

    The fragment must be dropped before matching: ML's redirect to search
    carries the original URL encoded in ``#redirectedFromVip=<encoded url>``,
    so a plain substring test still finds the MLA id on a search page.
    """
    match = re.search(r"(MLA-\d+)", url or "")
    if not match:
        return False
    final = (page_url or "").split("#", 1)[0]
    return match.group(1) not in final


async def _scrape_detail(page, url: str) -> Dict[str, Any]:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        # Finalized (closed) listings answer 302 and land on a search results
        # page.  Extracting from there would mix a results page into this
        # listing's record (wrong images, descriptions, surfaces), so bail out
        # to the HTTP path, which reports the redirect instead of guessing.
        if _redirected_away(url, page.url):
            logger.info(
                "ML detail %s: redirected to %s — falling back to HTTP",
                url[-60:], page.url[:60],
            )
            return await _detail_from_http(url)

        # Gallery images and the specs table render independently, so wait briefly
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    _wait_ok(page, _IMAGES_READY_JS, 3000),
                    _wait_ok(page, _SPECS_READY_JS, 3000),
                ),
                timeout=4,
            )
        except Exception:
            pass

        # A finalized listing can hydrate the PDP and only *then* soft-navigate
        # to a search page
        if _redirected_away(url, page.url):
            logger.info(
                "ML detail %s: navigated to %s after hydration — no data read",
                url[-60:], page.url[:60],
            )
            return await _detail_from_http(url)

        result: Dict[str, Any] = {}

        # Extract JSON-LD from detail page
        ld_data = await page.evaluate(
            """() => {
                const scripts = document.querySelectorAll('script[type="application/ld+json"]');
                for (const s of scripts) {
                    try {
                        const d = JSON.parse(s.textContent);
                        if (d['@type'] === 'Product' || d['@type'] === 'RealEstateListing' || (d['@graph'] && d['@graph'].length)) return d;
                    } catch(e) {}
                }
                return null;
            }"""
        )

        if ld_data:
            detail = _parse_detail_ld(ld_data)
            result.update({k: v for k, v in detail.items() if v is not None})

        # Extract description from #description element
        desc_el = await page.query_selector('#description')
        if desc_el:
            try:
                desc_text = (await desc_el.inner_text()).strip()
                if desc_text.startswith("Descripción"):
                    desc_text = desc_text[len("Descripción"):].strip()
                if desc_text and len(desc_text) > 20:
                    result["description"] = desc_text[:2000]
            except Exception:
                pass

        # Extract technical specifications from tables
        specs_data = await page.evaluate("""() => {
            const tables = document.querySelectorAll('table');
            const allSpecs = {};
            const amenities = [];

            for (const table of tables) {
                const rows = table.querySelectorAll('tr');
                for (const row of rows) {
                    const th = row.querySelector('th');
                    const td = row.querySelector('td');
                    if (th && td) {
                        const label = th.textContent.trim();
                        const value = td.textContent.trim();
                        allSpecs[label] = value;
                        if (value === 'Sí') {
                            amenities.push(label);
                        }
                    }
                }
            }
            return { specs: allSpecs, amenities };
        }""")

        specs = specs_data.get("specs", {})
        amenities_from_tables = specs_data.get("amenities", [])

        _apply_specs(result, specs)

        if "Superficie total" not in specs and "Superficie cubierta" not in specs:
            try:
                http_specs = await _fetch_specs_http(url)
                if http_specs:
                    logger.info("ML detail %s: spec rows recovered over HTTP", url[-60:])
                    _apply_specs(result, http_specs)
            except Exception:
                pass

        if amenities_from_tables:
            result["amenities"] = amenities_from_tables

        try:
            expenses_text = await _safe_text(page, "[class*='expense'], [class*='expensa'], [class*='expensas']")
            if expenses_text:
                val, curr = parse_price(expenses_text)
                if val:
                    result["expenses"] = val
                    result["expenses_currency"] = curr
        except Exception:
            pass

        if not result.get("address") or len(result.get("address", "")) < 20:
            try:
                addr_text = await _safe_text(page, "[class*='location'] address, [class*='address'] address")
                if addr_text and len(addr_text) < 200 and "whatsapp" not in addr_text.lower():
                    result["address"] = addr_text
            except Exception:
                pass

        # Open the photo-count control to expose thumbnails that are absent from
        # the initial PDP, then read the hydrated gallery and full-size URLs.
        try:
            await _expand_gallery(page)
            imgs = await page.evaluate(_GALLERY_IMAGES_JS)
            if imgs:
                existing = result.get("images") or []
                merged = _merge_gallery_images(existing, imgs)
                limit = settings.max_gallery_images
                result["images"] = merged[:limit] if limit else merged
        except Exception:
            pass

        try:
            coords = extract_mercadolibre(await page.content())
            if coords:
                result["lat"], result["lng"] = coords
        except Exception:
            pass

        return result
    except Exception as e:
        logger.error("ML detail error %s: %s: %s", url[-80:], type(e).__name__, e)
        return {}


def _parse_detail_ld(data: dict) -> Dict[str, Any]:
    try:
        if "@graph" in data:
            for item in data["@graph"]:
                if item.get("@type") in ("Product", "RealEstateListing"):
                    data = item
                    break

        result: Dict[str, Any] = {}

        desc = data.get("description", "")
        if desc:
            result["description"] = desc[:2000]

        # Amenities from additionalProperty or similar
        amenities = []
        for prop in data.get("additionalProperty", []):
            name = prop.get("name") or prop.get("value") or ""
            if name:
                amenities.append(name)
        if amenities:
            result["amenities"] = amenities

        # Images - filter out -O.webp (preview) versions, keep only -F-null.webp (full)
        imgs = []
        img_data = data.get("image", [])
        if isinstance(img_data, str):
            img_data = [img_data]
        if isinstance(img_data, list):
            for img in img_data:
                url = ""
                if isinstance(img, str) and img.startswith("http"):
                    url = img
                elif isinstance(img, dict):
                    url = img.get("url", "")
                    if url and not url.startswith("http"):
                        url = ""
                # Skip -O.webp images (preview versions)
                if url and "-O.webp" not in url:
                    imgs.append(url)
        if imgs:
            result["images"] = imgs[:40]

        return result
    except Exception:
        return {}


async def _safe_text(page, selector: str) -> Optional[str]:
    try:
        el = await page.query_selector(selector)
        if el:
            text = (await el.inner_text()).strip()
            return text if text else None
    except Exception:
        pass
    return None


async def _safe_texts(page, selector: str) -> Optional[List[str]]:
    try:
        els = await page.query_selector_all(selector)
        texts = []
        for el in els:
            t = (await el.inner_text()).strip()
            if t and len(t) < 80:
                texts.append(t)
        return texts if texts else None
    except Exception:
        pass
    return None


def _extract_polycard_addresses(html: str) -> List[str]:
    """Extract addresses from the polycard JSON embedded in the HTML.

    Each listing has a location.text field with the full street address.
    Returns a list of addresses in the same order as the listings.
    """
    addresses = []
    try:
        # Find all location.text values in the polycard JSON
        pattern = r'"location"\s*:\s*\{[^}]*"text"\s*:\s*"([^"]+)"'
        matches = re.findall(pattern, html)
        addresses = [m for m in matches if m]
    except Exception as e:
        logger.error("ML polycard address extraction error: %s: %s", type(e).__name__, e)
    return addresses
