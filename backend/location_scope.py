"""Province normalization and offline, fail-closed coordinate validation.

Boundaries are the bundled IGN/Georef province polygons (see data/README.md).
They validate province membership, not whether a pin is the right address.
"""

import json
import math
import os
import re
import unicodedata
from functools import lru_cache

_DATA = os.path.join(os.path.dirname(__file__), "data", "argentina-provinces.geojson")


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "").lower())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in value if not unicodedata.combining(c))))


@lru_cache(maxsize=1)
def _provinces():
    with open(_DATA, encoding="utf-8") as file:
        data = json.load(file)
    result = {}
    for feature in data["features"]:
        name = feature["properties"]["nombre"]
        geometry = feature["geometry"]
        polygons = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
        prepared = []
        for polygon in polygons:
            outer = polygon[0]
            xs, ys = zip(*[(p[0], p[1]) for p in outer])
            prepared.append((min(xs), min(ys), max(xs), max(ys), polygon))
        result[normalize(name)] = (name, prepared)
    return result


def resolve_scope(country: str, province: str):
    """Return canonical country/province or None when not supported.

    User inputs remain text. This first version only has vetted boundaries for
    Argentina; unsupported country/province inputs must never fall back to it.
    """
    if normalize(country) not in {"argentina", "republica argentina", "argentine republic", "ar"}:
        return None
    key = normalize(province)
    aliases = {
        "caba": "ciudad autonoma de buenos aires",
        "capital federal": "ciudad autonoma de buenos aires",
        "ciudad de buenos aires": "ciudad autonoma de buenos aires",
        "provincia de buenos aires": "buenos aires",
        "bs as": "buenos aires",
    }
    key = aliases.get(key, key)
    try:
        province_data = _provinces().get(key)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return None
    return ("Argentina", province_data[0]) if province_data else None


def _in_ring(x, y, ring):
    inside = False
    x1, y1 = ring[-1][:2]
    for point in ring:
        x2, y2 = point[:2]
        # A boundary point is deliberately not treated as safely inside.
        cross = (x - x1) * (y2 - y1) - (y - y1) * (x2 - x1)
        if abs(cross) < 1e-10 and min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2):
            return None
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
        x1, y1 = x2, y2
    return inside


@lru_cache(maxsize=20000)
def _contains(canonical_province, lat, lng):
    for minx, miny, maxx, maxy, polygon in _provinces()[normalize(canonical_province)][1]:
        if not (minx <= lng <= maxx and miny <= lat <= maxy):
            continue
        outer = _in_ring(lng, lat, polygon[0])
        if outer is None:
            return False
        if not outer:
            continue
        holes = [_in_ring(lng, lat, hole) for hole in polygon[1:]]
        if not any(h is None or h for h in holes):
            return True
    return False


def coordinate_status(lat, lng, country, province):
    if lat is None or lng is None:
        return "missing"
    scope = resolve_scope(country, province)
    if scope is None:
        return "unverified"
    try:
        lat, lng = float(lat), float(lng)
        if not math.isfinite(lat) or not math.isfinite(lng):
            return "unverified"
        return "verified" if _contains(scope[1], lat, lng) else "outside"
    except (ValueError, TypeError, KeyError, OSError, IndexError, AttributeError):
        return "unverified"


def scoped_house(house: dict, country: str, province: str, *, hide_unsafe=True) -> dict:
    """Return a presentation copy; never mutate storage's shared cached dict."""
    result = dict(house)
    status = coordinate_status(house.get("lat"), house.get("lng"), country, province)
    result["geocode_scope_status"] = status
    if hide_unsafe and status in {"outside", "unverified"}:
        result["lat"] = result["lng"] = None
    return result
