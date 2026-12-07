"""Database persistence for scraped listings.

Handles merging new listings into the database, deduplication across sessions,
price history tracking, and marking removed properties.
"""

import logging
import uuid
from typing import Any, Dict, List

from house_fields import (
    advance_first_published,
    apply_portal_coords,
    backfill_publish_fields,
    bump_republish,
    remember_price,
    sync_mutable_fields,
)
from storage import atomic_update, _now

logger = logging.getLogger(__name__)


def persist_listings(
    listings: List[Dict[str, Any]],
    session: dict,
    username: str,
) -> None:
    """Merge scraped listings into the database.

    For each listing:
    - If a house with the same search_engine_id or URL exists in ANY of the
      user's sessions, update it in-place (preserving review, notes, geocoords).
    - If it's new, create a fresh house record.
    - Houses that were in this session but absent from the current scrape
      are marked as "removed".
    """
    now = _now()
    session_id = session["id"]

    engines: set = {s["engine"] for s in session.get("search_sources", [])}

    def update(db: dict):
        # ── Build lookup index ────────────────────────────────────────────────
        # Search across ALL of the user's houses for these search engines, not
        # just the current session.  This means a property already scraped (and
        # geocoded / reviewed) in another session is reused rather than
        # duplicated — preserving lat/lng, notes, and price history.
        by_se_id: Dict[str, str] = {}  # search_engine_id → hid
        by_url: Dict[str, str] = {}    # url → hid

        # Pre-build a set of hids owned by this user for O(1) lookup.
        user_hids: set = set()
        for s in db["users"].get(username, {}).get("sessions", {}).values():
            user_hids.update(s.get("house_ids", []))

        for hid in user_hids:
            house = db["houses"].get(hid)
            if not house or house.get("search_engine") not in engines:
                continue
            if house.get("search_engine_id"):
                by_se_id[house["search_engine_id"]] = hid
            if house.get("url"):
                by_url[house["url"]] = hid

        # The "removed" check only applies to houses that were previously part
        # of THIS session — not every house the user has ever scraped.
        current_session_hids: set = set(
            db["users"][username]["sessions"][session_id].get("house_ids", [])
        )

        country = db["users"][username].get("country")
        session_province = db["users"][username]["sessions"][session_id].get("province")

        new_ids: List[str] = []
        matched_hids: set = set()

        for listing in listings:
            url = listing.get("url", "")
            if not url:
                continue

            se_id = listing.get("search_engine_id", "")

            # Prefer search_engine_id match, fall back to URL match
            hid = (by_se_id.get(se_id) if se_id else None) or by_url.get(url)

            if hid:
                house = db["houses"][hid]
                # A house that reappears after being marked removed was
                # re-published by the agent → count it.
                was_removed = house.get("status") == "removed"
                _merge(house, listing, now, country, session_province)
                if was_removed:
                    bump_republish(house)
                house["status"] = "active"
                house["removed_at"] = None
                matched_hids.add(hid)
                new_ids.append(hid)
            else:
                hid = str(uuid.uuid4())
                db["houses"][hid] = _new_house(hid, listing, session_id, listing.get("search_engine", ""), now, session_province, country)
                matched_hids.add(hid)
                new_ids.append(hid)

        # Houses that were in THIS session but not seen in this run → removed.
        # We deliberately do NOT touch houses from other sessions here.
        #
        # SAFEGUARD: If the scraper returned far fewer listings than the session
        # previously had, this likely indicates a partial scrape (e.g. Cloudflare
        # blocked pagination).  In that case, skip marking houses as removed to
        # avoid mass data loss — only add new listings and update matched ones.
        previous_active_count = sum(
            1 for hid in current_session_hids
            if hid in db["houses"] and db["houses"][hid].get("status") == "active"
        )
        matched_count = len(matched_hids)
        if previous_active_count > 0 and matched_count < previous_active_count * 0.5:
            logger.warning(
                "Partial scrape detected for session %s: got %d listings but "
                "session had %d active houses. Skipping removal of %d houses "
                "to prevent data loss.",
                session_id, matched_count, previous_active_count,
                previous_active_count - matched_count,
            )
            # Still add previously-active houses to the ID list so they
            # remain associated with the session.
            for hid in current_session_hids:
                if hid not in matched_hids and hid in db["houses"]:
                    new_ids.append(hid)
        else:
            for hid in current_session_hids:
                if hid not in matched_hids and hid in db["houses"]:
                    db["houses"][hid]["status"] = "removed"
                    db["houses"][hid]["removed_at"] = now
                    new_ids.append(hid)

        db["users"][username]["sessions"][session_id]["last_executed"] = now
        # Deduplicate while preserving order (matched first, removed last)
        seen: set = set()
        unique_ids: List[str] = []
        for hid in new_ids:
            if hid not in seen:
                seen.add(hid)
                unique_ids.append(hid)
        db["users"][username]["sessions"][session_id]["house_ids"] = unique_ids

    atomic_update(update)


def _merge(house: dict, listing: dict, now: str, country: str = None, province: str = None) -> None:
    """Update a house record's mutable fields from a fresh listing.

    Does NOT touch user-set fields (review, notes, manual_address); lat/lng
    change only when the portal published coordinates (they beat geocoding).
    nor the publish-tracking fields (first_published_at, republish_count).
    """
    remember_price(house, listing.get("price"), now)
    # Advance the original date while the house still holds its own values;
    # sync_mutable_fields() below overwrites ``published_at`` with the new one.
    advance_first_published(house, listing.get("published_at"))
    sync_mutable_fields(house, listing)
    apply_portal_coords(house, listing, country, house.get("province") or province)
    if listing.get("_entity_id"):
        house["remax_entity_id"] = str(listing["_entity_id"])
    house["last_updated"] = now


def _new_house(hid: str, listing: dict, session_id: str, engine: str, now: str, province: str = None, country: str = None) -> dict:
    """Create a new house record from a scraped listing."""
    house = {
        "internal_id": hid,
        "search_engine_id": listing.get("search_engine_id"),
        "search_engine": engine,
        "session_id": session_id,
        "type": listing.get("type"),
        "ambientes": listing.get("ambientes"),
        "dormitorios": listing.get("dormitorios"),
        "banos": listing.get("banos"),
        "toilettes": listing.get("toilettes"),
        "price": listing.get("price"),
        "currency": listing.get("currency", "USD"),
        "price_per_m2": listing.get("price_per_m2"),
        "expenses": listing.get("expenses"),
        "expenses_currency": listing.get("expenses_currency"),
        "address": listing.get("address"),
        "province": province,
        "covered_m2": listing.get("covered_m2"),
        "total_m2": listing.get("total_m2"),
        "floor": listing.get("floor"),
        "parking": listing.get("parking"),
        "amenities": listing.get("amenities", []),
        "orientation": listing.get("orientation"),
        "age_years": listing.get("age_years"),
        "condition": listing.get("condition"),
        "real_estate": listing.get("real_estate"),
        "real_estate_phone": listing.get("real_estate_phone"),
        "published_at": listing.get("published_at"),
        "images": listing.get("images", []),
        "description": listing.get("description"),
        "created_at": now,
        "last_updated": now,
        "previous_prices": [],
        "url": listing.get("url", ""),
        "status": "active",
        "removed_at": None,
        "review": None,
        "notes": None,
        "manual_address": None,
        "lat": None,
        "lng": None,
        "geocode_failed": False,
    }
    apply_portal_coords(house, listing, country, province)
    if engine == "remax" and listing.get("_entity_id"):
        house["remax_entity_id"] = str(listing["_entity_id"])
    # Sets first_published_at (portal date, else now) and republish_count = 0.
    backfill_publish_fields(house)
    return house
