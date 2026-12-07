#!/usr/bin/env python3
"""Back-fill houses with the coordinates their portal publishes.

Portal coordinates win over geocoded ones, so houses that already hold a
geocoded point are refreshed too. Houses whose coordinates already came from
the portal are skipped unless --force is given.

MercadoLibre, Zonaprop and Remax are read over plain HTTP; Argenprop sits
behind an AWS WAF challenge, so it is opened in Playwright.

Usage:
    python backfill_portal_coords.py                    # every engine
    python backfill_portal_coords.py --engine zonaprop  # one engine
    python backfill_portal_coords.py --limit 10 --dry-run
    python backfill_portal_coords.py --include-removed --force
"""

import os
import sys

_THIS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_VENV_PREFIX = os.path.join(_THIS, "backend", ".venv")
_VENV_PYTHON = os.path.join(_VENV_PREFIX, "bin", "python")

if os.path.realpath(sys.prefix) != os.path.realpath(_VENV_PREFIX) and os.path.isfile(_VENV_PYTHON):
    os.execv(_VENV_PYTHON, [_VENV_PYTHON] + sys.argv)

import argparse
import asyncio
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.join(_THIS, "backend"))

import httpx

from config import settings
from house_fields import apply_portal_coords
from scrapers.portal_coords import extract
from storage import atomic_update, read_db

UA = settings.user_agent
HTTP_ENGINES = {"mercadolibre", "zonaprop", "remax"}


async def fetch_http(client: httpx.AsyncClient, url: str) -> Optional[str]:
    resp = await client.get(url, headers={
        "User-Agent": UA,
        "Accept-Language": "es-AR,es;q=0.9",
        "Accept": "text/html,application/xhtml+xml",
    })
    return resp.text if resp.status_code == 200 else None


def _countries(db: dict) -> Dict[str, Optional[str]]:
    out: Dict[str, Optional[str]] = {}
    for user in db.get("users", {}).values():
        for session in user.get("sessions", {}).values():
            for hid in session.get("house_ids", []):
                out.setdefault(hid, user.get("country"))
    return out


def _flush(batch: List[Tuple[str, Tuple[float, float]]], countries: Dict[str, Optional[str]]) -> int:
    applied = 0

    def update(db: dict) -> None:
        nonlocal applied
        for hid, (lat, lng) in batch:
            house = db["houses"].get(hid)
            if house and apply_portal_coords(house, {"lat": lat, "lng": lng},
                                             countries.get(hid), house.get("province")):
                applied += 1

    atomic_update(update)
    return applied


async def _wait_past_waf(page, timeout_s: int = 30) -> str:
    """The AWS WAF challenge solves itself after a few seconds, then reloads."""
    html = ""
    for _ in range(timeout_s // 2):
        await page.wait_for_timeout(2000)
        html = await page.content()
        if "confirm you are human" not in html and "AwsWafIntegration" not in html:
            return html
    return ""


async def main() -> None:
    parser = argparse.ArgumentParser(description="Back-fill portal coordinates")
    parser.add_argument("--engine", choices=["zonaprop", "argenprop", "mercadolibre", "remax"])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="Also re-read houses already portal-sourced")
    parser.add_argument("--include-removed", action="store_true")
    parser.add_argument("--batch", type=int, default=50)
    parser.add_argument("--concurrency", type=int, default=3)
    args = parser.parse_args()

    db = read_db()
    countries = _countries(db)
    targets: List[Tuple[str, dict]] = []
    for hid, h in db.get("houses", {}).items():
        if args.engine and h.get("search_engine") != args.engine:
            continue
        if not h.get("url") or h.get("search_engine") not in {*HTTP_ENGINES, "argenprop"}:
            continue
        if not args.include_removed and h.get("status") == "removed":
            continue
        if h.get("geocode_provider") == "portal" and not args.force:
            continue
        targets.append((hid, h))
    if args.limit > 0:
        targets = targets[:args.limit]

    print(f"{len(targets)} houses to process")
    if args.dry_run or not targets:
        for hid, h in targets:
            print(f"  {hid} [{h['search_engine']}] {h['url']}")
        return

    sem = asyncio.Semaphore(args.concurrency)
    browser_ctx = None
    pw = None
    if any(h["search_engine"] == "argenprop" for _, h in targets):
        from playwright.async_api import async_playwright
        pw = await async_playwright().start()
        browser = await pw.chromium.launch(headless=True)
        browser_ctx = await browser.new_context(user_agent=UA, locale="es-AR",
                                                viewport={"width": 1280, "height": 900})
        await browser_ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")

    async with httpx.AsyncClient(follow_redirects=False, timeout=25) as client:
        async def one(hid: str, h: dict):
            engine, url = h["search_engine"], h["url"]
            async with sem:
                try:
                    if engine == "argenprop":
                        page = await browser_ctx.new_page()
                        try:
                            await page.goto(url, wait_until="domcontentloaded", timeout=40000)
                            html = await _wait_past_waf(page)
                        finally:
                            await page.close()
                    else:
                        html = await fetch_http(client, url)
                        await asyncio.sleep(0.5)
                except Exception as exc:
                    return hid, f"error: {type(exc).__name__}", None
            if not html:
                return hid, "blocked-or-no-page", None
            coords = extract(engine, html)
            return hid, ("ok" if coords else "no-coords"), coords

        batch: List[Tuple[str, Tuple[float, float]]] = []
        applied = 0
        counts: Dict[str, int] = {}
        for i, coro in enumerate(asyncio.as_completed([one(hid, h) for hid, h in targets])):
            hid, status, coords = await coro
            counts[status.split(":")[0]] = counts.get(status.split(":")[0], 0) + 1
            if coords:
                batch.append((hid, coords))
            print(f"  [{i + 1}/{len(targets)}] {hid[:8]} → {status}", flush=True)
            if len(batch) >= args.batch:
                applied += _flush(batch, countries)
                batch.clear()
        if batch:
            applied += _flush(batch, countries)

    if pw:
        await pw.stop()
    print(f"Done: {applied} houses updated. Results: {counts}")


if __name__ == "__main__":
    asyncio.run(main())
