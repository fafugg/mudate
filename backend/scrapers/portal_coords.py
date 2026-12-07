"""Pure extractors for the coordinates each portal embeds in a detail page.

Every function takes the page HTML and returns ``(lat, lng)`` or ``None``.
They are stdlib-only so they stay trivially testable against saved pages.
"""

import base64
import binascii
import json
import re
from typing import Any, Optional, Tuple

Coords = Tuple[float, float]

# Rough Argentina bounding box, used only to reject garbage such as 0,0 or a
# swapped lat/lng. The per-search province check lives in location_scope.
_LAT_RANGE = (-56.0, -21.0)
_LNG_RANGE = (-74.0, -53.0)


def to_coords(lat: Any, lng: Any) -> Optional[Coords]:
    try:
        if isinstance(lat, str):
            lat = lat.replace(",", ".")
        if isinstance(lng, str):
            lng = lng.replace(",", ".")
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if not (_LAT_RANGE[0] <= lat <= _LAT_RANGE[1] and _LNG_RANGE[0] <= lng <= _LNG_RANGE[1]):
        return None
    return round(lat, 7), round(lng, 7)


def extract_mercadolibre(html: str) -> Optional[Coords]:
    match = re.search(
        r'"map_info"\s*:\s*\{.{0,400}?"latitude"\s*:\s*"?(-?\d+\.?\d*)"?\s*,\s*"longitude"\s*:\s*"?(-?\d+\.?\d*)"?',
        html, re.S,
    )
    if match:
        found = to_coords(match.group(1), match.group(2))
        if found:
            return found
    match = re.search(r"staticmap[^\"']*?center=(-?\d+\.\d+)(?:%2C|,)(-?\d+\.\d+)", html)
    return to_coords(match.group(1), match.group(2)) if match else None


def _b64(value: str) -> Optional[str]:
    try:
        return base64.b64decode(value).decode("ascii")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


def extract_zonaprop(html: str) -> Optional[Coords]:
    lat = re.search(r'\bmapLatOf\s*=\s*"([^"]+)"', html)
    lng = re.search(r'\bmapLngOf\s*=\s*"([^"]+)"', html)
    if not (lat and lng):
        return None
    return to_coords(_b64(lat.group(1)), _b64(lng.group(1)))


def _find_listing_location(node: Any) -> Optional[Coords]:
    """First dict that is a listing (has ``totalRooms``) with a Point location.

    The page also embeds the agent's office as a Point, so the match must be
    anchored on a listing-only key instead of taking the first ``location``.
    """
    if isinstance(node, dict):
        loc = node.get("location")
        if "totalRooms" in node and isinstance(loc, dict) and loc.get("type") == "Point":
            coords = loc.get("coordinates") or []
            if len(coords) == 2:
                return to_coords(coords[1], coords[0])
        for value in node.values():
            found = _find_listing_location(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_listing_location(value)
            if found:
                return found
    return None


def extract_remax(html: str) -> Optional[Coords]:
    match = re.search(r'<script[^>]*id="ng-state"[^>]*>(.*?)</script>', html, re.S)
    if match:
        try:
            found = _find_listing_location(json.loads(match.group(1)))
            if found:
                return found
        except ValueError:
            pass
    match = re.search(
        r'"location"\s*:\s*\{\s*"type"\s*:\s*"Point"\s*,\s*"coordinates"\s*:\s*\[\s*(-?\d+\.?\d*)\s*,\s*(-?\d+\.?\d*)\s*\]\s*\}\s*,\s*"totalRooms"',
        html,
    )
    return to_coords(match.group(2), match.group(1)) if match else None


def extract_argenprop(html: str) -> Optional[Coords]:
    match = re.search(
        r'data-latitude\s*=\s*["\'](-?[\d.,]+)["\'][^>]*?data-longitude\s*=\s*["\'](-?[\d.,]+)["\']', html, re.S)
    if match:
        return to_coords(match.group(1), match.group(2))
    match = re.search(
        r'data-longitude\s*=\s*["\'](-?[\d.,]+)["\'][^>]*?data-latitude\s*=\s*["\'](-?[\d.,]+)["\']', html, re.S)
    if match:
        return to_coords(match.group(2), match.group(1))
    match = re.search(r'"?latitud[e]?"?\s*[:=]\s*"?(-?\d+[.,]\d+)"?\s*,\s*"?longitud[e]?"?\s*[:=]\s*"?(-?\d+[.,]\d+)', html, re.I)
    return to_coords(match.group(1), match.group(2)) if match else None


EXTRACTORS = {
    "mercadolibre": extract_mercadolibre,
    "zonaprop": extract_zonaprop,
    "remax": extract_remax,
    "argenprop": extract_argenprop,
}


def extract(engine: str, html: str) -> Optional[Coords]:
    fn = EXTRACTORS.get(engine)
    return fn(html) if fn and html else None
