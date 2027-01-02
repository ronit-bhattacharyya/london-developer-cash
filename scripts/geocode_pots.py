#!/usr/bin/env python3
"""
Audit-grade Geocoder for London LPA 2025/26 IFS transport & active travel pots.

Two-tier + junction OpenStreetMap verified enrichment (ZERO fabricated or cross-borough coordinates):
  - Tier 1: Exact UK postcode lookup via https://api.postcodes.io/postcodes/{pc}
  - Tier 2a: Site-specific street/station/bridge/landmark lookup via OpenStreetMap Nominatim
             (limit=5, bounded to Greater London, 1 req/s rate limit, OSM class/type allowlist,
             intra-borough >500m ambiguity rejection) STRICTLY reverse-verified against
             https://api.postcodes.io/postcodes (100m primary, 300m fallback for river bridges/parks).
  - Tier 2b: Explicit road-junction intersection lookup ("Road A / Road B junction") via OpenStreetMap
             Overpass shared highway node query, reverse-verified via postcodes.io with >500m spread rejection.

Borough-wide / generic pots (e.g. "Highways", "Bike Hangars", "Travel Plans")
and multi-neighbourhood slash queries ("A / B") are explicitly skipped and left null.
All lookups are cached in data/geocode_cache.json for deterministic re-runs and
100% provenance verification via `--verify-cache`.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    from .city_s106_exception import is_cited_city_s106_spend
except ImportError:
    from city_s106_exception import is_cited_city_s106_spend

USER_AGENT = "LCC-Developer-Cash-Geocoder/1.0 (https://github.com/ronit-bhattacharyya/london-developer-cash)"
POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b", re.IGNORECASE)

# London bounding box (approx Greater London)
LONDON_LAT_MIN, LONDON_LAT_MAX = 51.28, 51.70
LONDON_LON_MIN, LONDON_LON_MAX = -0.52, 0.34

# H3.1: Maximum allowed spread (meters) among multiple in-borough Nominatim candidates
MAX_INTRA_BOROUGH_SPREAD_M = 500.0

# H3.2: OSM class/type allowlist & commercial POI denylist
DENIED_OSM_CLASSES = {"shop", "amenity", "office", "craft", "tourism", "club"}
ALLOWED_DIRECT_OSM_CLASSES = {"highway", "railway", "public_transport", "bridge", "waterway"}
ALLOWED_LEISURE_TYPES = {
    "park",
    "garden",
    "track",
    "nature_reserve",
    "common",
    "recreation_ground",
    "pitch",
    "playground",
    "cycleway",
    "",
}
ALLOWED_PLACE_TYPES = {"square", "quarter", "neighbourhood", "suburb", "locality", "plot", "islet"}
LONDON_OUTWARD_POSTCODE_RE = re.compile(
    r"\b(?:EC|WC|NW|NE|SE|SW|BR|CR|DA|EN|HA|IG|KT|RM|SM|TW|UB|E|N|W)\d{1,2}[A-Z]?\b",
    re.IGNORECASE,
)
BUILDING_QUALIFIER_RE = re.compile(
    r"(\b\d+[a-z]?\b|\b(?:house|hall|station|bridge|wharf|estate|court|works|centre|center|school|academy|market)\b)",
    re.IGNORECASE,
)

# H3.2: Multi-neighbourhood slash pattern ("A / B") without an explicit junction/crossing word
MULTI_AREA_SLASH_RE = re.compile(r"[A-Za-z]{2,}\s*/\s*[A-Za-z]{2,}")
JUNCTION_QUALIFIER_RE = re.compile(r"\b(junction|crossing|corner|roundabout|gyratory)\b", re.IGNORECASE)

# Generic / borough-wide labels that MUST remain ungeocoded (null lat/lon)
GENERIC_PATTERNS = (
    r"^highways?$",
    r"^public transport$",
    r"^travel plans?$",
    r"^car clubs?$",
    r"^transport\s*[—\-–]\s*(allocated|unallocated)$",
    r"^public realm(?:/env imps)?\s*[—\-–]\s*(allocated|unallocated)$",
    r"^highways\s*&\s*transport\s*[—\-–]\s*(allocated|unallocated)$",
    r"^transport and public realm$",
    r"^highways\s*[–\-—]\s*transport and public realm$",
    r"^highways\s*[—\-–]\s*2025/26",
    r"^bikeability training$",
    r"^bike hangars?$",
    r"^bike hangers?\s*\(scil\)$",
    r"^priority cycle lanes?$",
    r"^priority cycle route \d+$",
    r"^pavement pledge$",
    r"^better streets improvements$",
    r"^cycling provision$",
    r"^sustainable transport$",
    r"^cycle and pedestrian infrastructure",
    r"^cycle contributions",
    r"^cycling improvements to cycling facilities",
    r"^traffic orders 2025/26",
    r"^highways resurfacing",
    r"^highways capital works",
    r"^traffic and road safety improvement schemes$",
    r"^primary school cycle",
    r"^fourth tranche neighbourhood cil",
    r"^neighbourhood cil",
    r"^gngf",
    r"^s106 funds contributed .* cycle hangars",
    r"^public realm$",
    r"^park bridges backlog repairs$",
    r"^town centres? streetscape",
    r"^erith regeneration programme$",
    r"^borough-wide",
)
GENERIC_RES = [re.compile(p, re.IGNORECASE) for p in GENERIC_PATTERNS]

# Spatial hints required when site_address is missing and we inspect verbatim_row_label
SPATIAL_HINT_RE = re.compile(
    r"\b(road|rd|street|st|lane|avenue|ave|way|drive|grove|gardens|park|parkway|"
    r"close|place|square|terrace|hill|row|walk|bridge|footbridge|station|underground|"
    r"corner|triangle|roundabout|junction|crossing|wharf|estate|circus|high\s+street|"
    r"broadway|gateway|basin|canal|towpath|footpath|quay|crescent|court|house|yard|"
    r"market|works|school|academy|centre|center|peninsula|village|common|heath|green|"
    r"end|a\d+|m\d+|b\d+)\b",
    re.IGNORECASE,
)

OPDC_ALLOWED_DISTRICTS = {"brent", "ealing", "hammersmith and fulham"}

# Suffixes/prefixes to strip from verbatim labels before querying Nominatim
CLEAN_RE = [
    re.compile(r"^\s*\d+\.\s*£[\d,.]+\s*", re.IGNORECASE),
    re.compile(r"^\s*[A-Z]{2,4}\d+(?:\s*\([A-Z]+\))?\s+Highways and Transport:\s*", re.IGNORECASE),
    re.compile(r"^\s*Highways\s*&\s*Transport:\s*", re.IGNORECASE),
    re.compile(r"^\s*(Transport|Public Realm|Cycling|Healthy Streets)\s*[—\-–:]\s*", re.IGNORECASE),
    re.compile(r"^\s*\d{2}/\d{2,4}/[A-Z0-9]+\s*[-–—:]?\s*", re.IGNORECASE),
    re.compile(r"\s*\(S106\)\s*$", re.IGNORECASE),
    re.compile(r"\s*\(SCIL\)\s*$", re.IGNORECASE),
    re.compile(r"\s*\(NCIL\)\s*$", re.IGNORECASE),
    re.compile(r"\s*\(CIL\)\s*$", re.IGNORECASE),
    re.compile(r"\s*[-–—]\s*Allocated.*$", re.IGNORECASE),
    re.compile(r"\s*[-–—]\s*Unallocated.*$", re.IGNORECASE),
    re.compile(r"\s*£[\d,.]+.*$", re.IGNORECASE),
    re.compile(r"\bP/\d{4}/\d+\b", re.IGNORECASE),
    re.compile(r"\b[A-Z]{2}\d{1,2}\s+\d[A-Z]{2}\b", re.IGNORECASE),
]


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _norm_district(name: str | None) -> str:
    if not name:
        return ""
    s = name.lower().strip()
    s = s.replace("&", "and")
    s = re.sub(r"^royal borough of\s+", "", s)
    s = re.sub(r"^london borough of\s+", "", s)
    s = re.sub(r"\s+council$", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


def _district_matches(lpa_code: str, lpa_name: str, admin_district: str | None) -> bool:
    if not admin_district:
        return False
    norm_adm = _norm_district(admin_district)
    if lpa_code == "MDC-OPDC":
        return norm_adm in OPDC_ALLOWED_DISTRICTS
    norm_lpa = _norm_district(lpa_name)
    return norm_adm == norm_lpa


def _http_get_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _is_generic(text: str) -> bool:
    t = re.sub(r"\s+", " ", (text or "").strip())
    if not t:
        return True
    t_clean = re.sub(r"^\d+\.\s*(£[\d,.]+\s*)?", "", t).strip()
    for rx in GENERIC_RES:
        if rx.search(t) or rx.search(t_clean):
            return True
    return False


def _is_multi_neighbourhood_slash_query(candidate: str) -> bool:
    """Reject 'A / B' multi-area slash strings (e.g. 'Hoxton / Shoreditch') unless an explicit junction."""
    # Strip planning refs and fiscal years before testing for 'A / B'
    cleaned = re.sub(r"\b(?:20)?\d{2}/(?:20)?\d{2}\b", " ", candidate)
    cleaned = re.sub(r"\bP/\d{4}/\d+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b\d{2}/\d{2,4}/[A-Z0-9]+\b", " ", cleaned, flags=re.IGNORECASE)
    if not MULTI_AREA_SLASH_RE.search(cleaned):
        return False
    if JUNCTION_QUALIFIER_RE.search(cleaned):
        return False
    return True


def _is_allowed_nominatim_hit(hit: dict[str, Any], query: str) -> tuple[bool, str]:
    """Allowlist civic/street/transport OSM classes and reject commercial POIs (H3.2)."""
    osm_class = str(hit.get("class") or hit.get("category") or "").lower().strip()
    osm_type = str(hit.get("type") or "").lower().strip()

    if osm_class in DENIED_OSM_CLASSES:
        return False, f"rejected_osm_poi:{osm_class}:{osm_type}"

    if osm_class == "railway" and osm_type in {"station", "halt", "tram_stop", "subway_entrance"}:
        if re.search(r"\b(?:station|underground|tube|overground|dlr|rail(?:way)?|metro|tram)\b", query, re.IGNORECASE):
            return True, "ok"
        return False, f"location_scope_mismatch:{osm_type}_not_area_wide"

    if osm_class in ALLOWED_DIRECT_OSM_CLASSES:
        return True, "ok"

    if osm_class == "man_made" and osm_type == "bridge":
        return True, "ok"

    if osm_class == "leisure":
        if osm_type in ALLOWED_LEISURE_TYPES:
            return True, "ok"
        return False, f"rejected_osm_leisure:{osm_type}"

    if osm_class == "place":
        if osm_type in ALLOWED_PLACE_TYPES:
            return True, "ok"
        return False, f"rejected_osm_place:{osm_type}"

    if osm_class == "building":
        if BUILDING_QUALIFIER_RE.search(query):
            return True, "ok"
        return False, f"rejected_osm_building:{osm_type}"

    return False, f"disallowed_osm_class:{osm_class}:{osm_type}"


def _extract_postcode(pot: dict[str, Any]) -> str | None:
    if pot.get("postcode"):
        m = POSTCODE_RE.search(str(pot["postcode"]))
        if m:
            return re.sub(r"\s+", " ", m.group(1).upper().strip())
    for field in (
        pot.get("site_address") or "",
        (pot.get("citation") or {}).get("verbatim_row_label") or "",
        pot.get("description") or "",
    ):
        m = POSTCODE_RE.search(field)
        if m:
            return re.sub(r"\s+", " ", m.group(1).upper().strip())
    return None


def _build_nominatim_query(pot: dict[str, Any]) -> str | None:
    site = (pot.get("site_address") or "").strip()
    label = ((pot.get("citation") or {}).get("verbatim_row_label") or "").strip()
    candidate = site if site else label
    if not candidate:
        return None
    if _is_generic(candidate):
        return None
    if _is_multi_neighbourhood_slash_query(candidate):
        return None
    if not site and not SPATIAL_HINT_RE.search(candidate):
        return None

    q = candidate
    for rx in CLEAN_RE:
        q = rx.sub(" ", q)
    q = re.sub(r"\s*\(off\s+[^)]+\)", " ", q, flags=re.IGNORECASE)
    q = re.sub(r"\bunderground\s+station\b", "Station", q, flags=re.IGNORECASE)
    q = re.sub(r"\bfootbridge\b", "Bridge", q, flags=re.IGNORECASE)
    q = re.sub(
        r"\b(cycle infrastructure|cycle path|contraflow cycle path|cycle route|cycle parking|"
        r"cycling improvements?|active travel project|active travel|healthy streets|"
        r"health streets|pedestrianisation|pedestrian safety|replacement paths?|public realm|"
        r"traffic calming|improvements?|works?|footpath|greening|hostile vehicle mitigation|"
        r"road safety\s*(?:&|and)\s*cycle provision|connectivity study|"
        r"highways?\s+(?:works?|strengthening|renegeration|regeneration)|"
        r"renovation|regeneration|contribution|funding|scheme|phase\s*\d+|part\s*\d+|"
        r"programme|project|linear park|liveable neighbourhoods?|footway extension|"
        r"speed humps on|4 bicycle hangers for|cycle hangar|bike hangers?|"
        r"crossing improvements at the|re-design|bike track|lighting|landscaping|pond)\b",
        " ",
        q,
        flags=re.IGNORECASE,
    )
    q = re.sub(r"[(),:;\"/–—]+", " ", q)
    q = re.sub(r"\s+", " ", q).strip(" -.")
    q = re.sub(r"^(?:(?:to|in|at|for|of)\s+(?:the\s+)?)+", "", q, flags=re.IGNORECASE)
    q = re.sub(r"\s+area$", "", q, flags=re.IGNORECASE)
    q = re.sub(r"\s+", " ", q).strip(" -.")
    if len(q) < 4:
        return None
    if _is_generic(q):
        return None
    return q


def _lookup_postcode(pc: str, cache: dict[str, Any]) -> dict[str, Any] | None:
    key = f"pc:{pc.upper().replace(' ', '')}"
    if key in cache:
        return cache[key]
    url = f"https://api.postcodes.io/postcodes/{urllib.parse.quote(pc)}"
    try:
        data = _http_get_json(url)
        r = data.get("result") if data.get("status") == 200 else None
        if r and r.get("latitude") is not None and r.get("longitude") is not None:
            val = {
                "lat": round(float(r["latitude"]), 6),
                "lon": round(float(r["longitude"]), 6),
                "postcode": r.get("postcode"),
                "ward": r.get("admin_ward"),
                "admin_district": r.get("admin_district"),
                "source": "postcodes.io",
            }
            cache[key] = val
            return val
    except Exception:
        pass
    cache[key] = None
    return None


# Strict road-name suffix allowlist for explicit junction extraction (excludes neighbourhood/park/area names)
JUNCTION_ROAD_HINT_RE = re.compile(
    r"\b(road|rd|street|st|lane|avenue|ave|way|drive|grove|close|place|terrace|hill|row|walk|broadway|crescent|high\s+street|parkway)\b",
    re.IGNORECASE,
)
SAFE_OVERPASS_ROAD_RE = re.compile(r"^[A-Za-z0-9 '&.\-]+$")


def _extract_junction_roads(pot: dict[str, Any]) -> list[str] | None:
    """Extract >=2 named roads from an explicit road junction or dual-street label."""
    site = (pot.get("site_address") or "").strip()
    label = ((pot.get("citation") or {}).get("verbatim_row_label") or "").strip()
    candidate = site if site else label
    if not candidate:
        return None
    is_slash = "/" in candidate and bool(JUNCTION_QUALIFIER_RE.search(candidate))
    is_and = not is_slash and bool(re.search(r"\band\b", candidate, re.IGNORECASE))
    if not is_slash and not is_and:
        return None
    cleaned = candidate
    for rx in CLEAN_RE:
        cleaned = rx.sub(" ", cleaned)
    cleaned = LONDON_OUTWARD_POSTCODE_RE.sub(" ", cleaned)
    cleaned = re.sub(
        r"\b(?:pedestrian\s+crossing(?:\s+at(?:\s+the)?)?|crossing\s+improvements?\s+at(?:\s+the)?|"
        r"feasibility\s+study\s+for|4\s+bicycle\s+hangers?\s+for|public\s+realm|improvements?|"
        r"highways?\s+strengthening|junction|crossing|corner|roundabout|gyratory|at\s+the)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    raw_parts = cleaned.split("/") if is_slash else re.split(r"\s*,\s*|\s+\band\b\s+", cleaned, flags=re.IGNORECASE)
    non_empty = [re.sub(r"\s+", " ", re.sub(r"[(),:;\"–—\[\]{}|]+", " ", p)).strip(" -.,") for p in raw_parts]
    non_empty = [p for p in non_empty if p]
    if is_and and len(non_empty) < 2:
        return None
    roads: list[str] = []
    for rd in non_empty:
        if (
            len(rd) >= 3
            and SAFE_OVERPASS_ROAD_RE.fullmatch(rd)
            and (JUNCTION_ROAD_HINT_RE.search(rd) or re.fullmatch(r"[AB]\d{1,4}", rd, re.IGNORECASE))
        ):
            if rd not in roads:
                roads.append(rd)
        elif is_and:
            return None
    return roads if len(roads) >= 2 else None


def _reverse_check_borough(
    lat: float, lon: float, cache: dict[str, Any], *, refresh_null: bool = False
) -> dict[str, Any] | None:
    key = f"rev:{lat:.4f},{lon:.4f}"
    if key in cache and not (refresh_null and cache[key] is None):
        return cache[key]
    had_ok_response = False
    for url in (
        f"https://api.postcodes.io/postcodes?lon={lon}&lat={lat}&limit=1",
        f"https://api.postcodes.io/postcodes?lon={lon}&lat={lat}&radius=300&limit=1",
    ):
        try:
            data = _http_get_json(url)
            if isinstance(data, dict) and data.get("status") == 200:
                had_ok_response = True
                res = data.get("result")
                if res and isinstance(res, list) and res[0]:
                    r = res[0]
                    val = {
                        "admin_district": r.get("admin_district"),
                        "ward": r.get("admin_ward"),
                        "postcode": r.get("postcode"),
                    }
                    cache[key] = val
                    return val
        except Exception:
            continue
    if had_ok_response:
        cache[key] = None
    return None


def _lookup_nominatim(
    query: str,
    lpa_code: str,
    lpa_name: str,
    cache: dict[str, Any],
    *,
    sleep_seconds: float = 1.05,
    refresh_negative: bool = False,
) -> dict[str, Any] | None:
    full_q = f"{query}, {lpa_name}, London, UK" if lpa_code != "MDC-OPDC" else f"{query}, London, UK"
    key = f"nom:{lpa_code}:{full_q.lower()}"
    if key in cache:
        cached = cache[key]
        if cached is None:
            if not refresh_negative:
                return None
        elif isinstance(cached, dict) and cached.get("rejected"):
            stale_rev_none = cached.get("reason") == "district_mismatch:None" and cached.get("validation_rules_version") != 2
            if not (refresh_negative and stale_rev_none):
                return None
        elif isinstance(cached, dict) and cached.get("validation_rules_version") == 2:
            allowed, _ = _is_allowed_nominatim_hit(cached, query)
            in_bounds = (
                LONDON_LAT_MIN <= float(cached.get("lat", 0)) <= LONDON_LAT_MAX
                and LONDON_LON_MIN <= float(cached.get("lon", 0)) <= LONDON_LON_MAX
            )
            if allowed and in_bounds and _district_matches(lpa_code, lpa_name, cached.get("admin_district")):
                return cached
            cache[key] = {"rejected": True, "reason": "cached_result_failed_current_validation_rules", "validation_rules_version": 2}
            return None
        # Older positive cache entries predate the current OSM allowlist and
        # ambiguity check. Re-query so they pass both checks before reuse.

    if sleep_seconds > 0:
        time.sleep(sleep_seconds)  # Respect Nominatim 1 req/s usage policy
    params = urllib.parse.urlencode(
        {
            "format": "json",
            "limit": "5",
            "countrycodes": "gb",
            "bounded": "1",
            "viewbox": f"{LONDON_LON_MIN},{LONDON_LAT_MAX},{LONDON_LON_MAX},{LONDON_LAT_MIN}",
            "q": full_q,
        }
    )
    url = f"https://nominatim.openstreetmap.org/search?{params}"
    try:
        data = _http_get_json(url, timeout=15)
        if not data or not isinstance(data, list):
            cache[key] = None
            return None

        valid_in_borough: list[dict[str, Any]] = []
        rejected_reasons: list[tuple[str, str, str, str | None]] = []

        for hit in data[:5]:
            lat = float(hit["lat"])
            lon = float(hit["lon"])
            osm_class = str(hit.get("class") or hit.get("category") or "").lower().strip()
            osm_type = str(hit.get("type") or "").lower().strip()

            if not (LONDON_LAT_MIN <= lat <= LONDON_LAT_MAX and LONDON_LON_MIN <= lon <= LONDON_LON_MAX):
                continue

            allowed, allow_reason = _is_allowed_nominatim_hit(hit, query)
            if not allowed:
                rejected_reasons.append((osm_class, osm_type, allow_reason, hit.get("display_name")))
                continue

            rev = _reverse_check_borough(lat, lon, cache, refresh_null=refresh_negative)
            if not rev or not _district_matches(lpa_code, lpa_name, rev.get("admin_district")):
                rejected_reasons.append(
                    (
                        osm_class,
                        osm_type,
                        f"district_mismatch:{rev.get('admin_district') if rev else None}",
                        hit.get("display_name"),
                    )
                )
                continue

            valid_in_borough.append(
                {
                    "lat": lat,
                    "lon": lon,
                    "rev": rev,
                    "hit": hit,
                    "class": osm_class,
                    "type": osm_type,
                }
            )

        if not valid_in_borough:
            if rejected_reasons:
                cls0, typ0, rsn0, disp0 = rejected_reasons[0]
                cache[key] = {
                    "rejected": True,
                    "reason": rsn0,
                    "class": cls0,
                    "type": typ0,
                    "display_name": disp0,
                    "validation_rules_version": 2,
                }
            else:
                cache[key] = None
            return None

        # H3.1: Reject intra-borough ambiguous street matches when >=2 candidates are >500m apart
        if len(valid_in_borough) >= 2:
            max_spread_m = 0.0
            for i in range(len(valid_in_borough)):
                for j in range(i + 1, len(valid_in_borough)):
                    d_m = _haversine_m(
                        valid_in_borough[i]["lat"],
                        valid_in_borough[i]["lon"],
                        valid_in_borough[j]["lat"],
                        valid_in_borough[j]["lon"],
                    )
                    if d_m > max_spread_m:
                        max_spread_m = d_m
            if max_spread_m > MAX_INTRA_BOROUGH_SPREAD_M:
                first = valid_in_borough[0]
                cache[key] = {
                    "rejected": True,
                    "reason": "ambiguous_intra_borough_match",
                    "max_spread_m": round(max_spread_m, 1),
                    "candidate_count": len(valid_in_borough),
                    "class": first["class"],
                    "type": first["type"],
                    "display_name": first["hit"].get("display_name"),
                }
                return None

        best = valid_in_borough[0]
        rev = best["rev"]
        val = {
            "lat": round(best["lat"], 6),
            "lon": round(best["lon"], 6),
            "ward": rev.get("ward"),
            "postcode": rev.get("postcode"),
            "admin_district": rev.get("admin_district"),
            "display_name": best["hit"].get("display_name"),
            "class": best["class"],
            "type": best["type"],
            "source": "nominatim+postcodes.io",
            "validation_rules_version": 2,
        }
        cache[key] = val
        return val
    except Exception as exc:
        print(f"  WARN Nominatim lookup failed for {lpa_code} ({type(exc).__name__})")
        return None


def _lookup_overpass_junction(
    roads: list[str],
    lpa_code: str,
    lpa_name: str,
    cache: dict[str, Any],
    *,
    sleep_seconds: float = 1.05,
    refresh_negative: bool = False,
) -> dict[str, Any] | None:
    """Resolve an explicit named road junction via shared OSM highway intersection node(s)."""
    norm_roads = [r.strip() for r in roads if r.strip()]
    if len(norm_roads) < 2:
        return None
    key = f"ovp:{lpa_code}:{'|'.join(r.lower() for r in norm_roads[:3])}"
    if key in cache:
        cached = cache[key]
        if cached is None:
            if not refresh_negative:
                return None
        elif isinstance(cached, dict) and cached.get("rejected"):
            if not (refresh_negative and cached.get("validation_rules_version") != 2):
                return None
        elif isinstance(cached, dict) and cached.get("validation_rules_version") == 2:
            in_bounds = (
                LONDON_LAT_MIN <= float(cached.get("lat", 0)) <= LONDON_LAT_MAX
                and LONDON_LON_MIN <= float(cached.get("lon", 0)) <= LONDON_LON_MAX
            )
            if in_bounds and _district_matches(lpa_code, lpa_name, cached.get("admin_district")):
                return cached
            cache[key] = {"rejected": True, "reason": "cached_result_failed_current_validation_rules", "validation_rules_version": 2}
            return None

    if sleep_seconds > 0:
        time.sleep(sleep_seconds)
    bbox = f"{LONDON_LAT_MIN},{LONDON_LON_MIN},{LONDON_LAT_MAX},{LONDON_LON_MAX}"
    r0 = norm_roads[0]
    r1 = norm_roads[1]
    if not (SAFE_OVERPASS_ROAD_RE.fullmatch(r0) and SAFE_OVERPASS_ROAD_RE.fullmatch(r1)):
        return None
    ql = (
        f'[out:json][timeout:15];'
        f'way["highway"]["name"="{r0}"]({bbox})->.w0;'
        f'way["highway"]["name"="{r1}"]({bbox})->.w1;'
        f'node(w.w0)(w.w1);out;'
    )
    url = "https://overpass-api.de/api/interpreter?data=" + urllib.parse.quote(ql)
    try:
        data = _http_get_json(url, timeout=18)
        elements = data.get("elements") if isinstance(data, dict) else None
        if not elements or not isinstance(elements, list):
            cache[key] = None
            return None

        valid_nodes: list[dict[str, Any]] = []
        for elem in elements[:10]:
            if elem.get("type") != "node" or elem.get("lat") is None or elem.get("lon") is None:
                continue
            lat = float(elem["lat"])
            lon = float(elem["lon"])
            if not (LONDON_LAT_MIN <= lat <= LONDON_LAT_MAX and LONDON_LON_MIN <= lon <= LONDON_LON_MAX):
                continue
            rev = _reverse_check_borough(lat, lon, cache, refresh_null=refresh_negative)
            if rev and _district_matches(lpa_code, lpa_name, rev.get("admin_district")):
                valid_nodes.append({"lat": lat, "lon": lon, "rev": rev, "node_id": elem.get("id")})

        if not valid_nodes:
            cache[key] = {"rejected": True, "reason": "no_in_borough_intersection_node"}
            return None

        if len(valid_nodes) >= 2:
            max_spread_m = 0.0
            for i in range(len(valid_nodes)):
                for j in range(i + 1, len(valid_nodes)):
                    d_m = _haversine_m(
                        valid_nodes[i]["lat"], valid_nodes[i]["lon"], valid_nodes[j]["lat"], valid_nodes[j]["lon"]
                    )
                    if d_m > max_spread_m:
                        max_spread_m = d_m
            if max_spread_m > MAX_INTRA_BOROUGH_SPREAD_M:
                cache[key] = {
                    "rejected": True,
                    "reason": "ambiguous_intra_borough_junction",
                    "max_spread_m": round(max_spread_m, 1),
                    "candidate_count": len(valid_nodes),
                }
                return None

        best = valid_nodes[0]
        rev = best["rev"]
        val = {
            "lat": round(best["lat"], 6),
            "lon": round(best["lon"], 6),
            "ward": rev.get("ward"),
            "postcode": rev.get("postcode"),
            "admin_district": rev.get("admin_district"),
            "display_name": f"{' / '.join(norm_roads[:3])} junction ({lpa_name})",
            "osm_node_id": best["node_id"],
            "class": "highway",
            "type": "junction",
            "source": "overpass+postcodes.io",
            "validation_rules_version": 2,
        }
        cache[key] = val
        return val
    except Exception as exc:
        print(f"  WARN Overpass junction lookup failed for {lpa_code} ({type(exc).__name__})")
        return None


def verify_cache_provenance(parsed_dir: Path, cache_path: Path) -> tuple[bool, list[str], int]:
    """
    H3.3: Verify every non-null (lat, lon) across parsed/*.json has a matching,
    non-rejected provenance entry in data/geocode_cache.json with verified admin_district.
    """
    errors: list[str] = []
    if not cache_path.exists():
        return False, [f"Geocode cache not found at {cache_path}"], 0

    cache: dict[str, Any] = json.loads(cache_path.read_text(encoding="utf-8"))
    checked = 0
    for fpath in sorted(parsed_dir.glob("*.json")):
        data = json.loads(fpath.read_text(encoding="utf-8"))
        lpa_code = str(data.get("lpa_code") or "")
        lpa_name = str(data.get("lpa_name") or "")
        pots = data.get("transport_and_active_travel_pots") or []

        for idx, pot in enumerate(pots):
            if pot.get("lat") is None and pot.get("lon") is None:
                continue
            checked += 1
            if pot.get("lat") is None or pot.get("lon") is None:
                errors.append(f"{lpa_code} pot[{idx}]: partial coordinate (lat={pot.get('lat')}, lon={pot.get('lon')})")
                continue

            lat = float(pot["lat"])
            lon = float(pot["lon"])
            if not (LONDON_LAT_MIN <= lat <= LONDON_LAT_MAX and LONDON_LON_MIN <= lon <= LONDON_LON_MAX):
                errors.append(f"{lpa_code} pot[{idx}]: coordinate ({lat}, {lon}) outside Greater London bounds")
                continue

            matched_entries: list[tuple[str, dict[str, Any]]] = []

            # Match the exact query that produced the coordinate. Nearby cache
            # entries and reverse-geocode keys do not prove pot provenance.
            pc = _extract_postcode(pot)
            if pc:
                pc_key = f"pc:{pc.upper().replace(' ', '')}"
                pc_val = cache.get(pc_key)
                if isinstance(pc_val, dict) and not pc_val.get("rejected"):
                    matched_entries.append((pc_key, pc_val))
            else:
                query = _build_nominatim_query(pot)
                if query:
                    full_q = f"{query}, {lpa_name}, London, UK" if lpa_code != "MDC-OPDC" else f"{query}, London, UK"
                    nom_key = f"nom:{lpa_code}:{full_q.lower()}"
                    nom_val = cache.get(nom_key)
                    if isinstance(nom_val, dict) and not nom_val.get("rejected"):
                        matched_entries.append((nom_key, nom_val))

            # Allow original postcodes that have no postcodes.io row to use the
            # exact normalized Nominatim or Overpass junction query cache key instead.
            if not matched_entries:
                query = _build_nominatim_query(pot)
                if query:
                    full_q = f"{query}, {lpa_name}, London, UK" if lpa_code != "MDC-OPDC" else f"{query}, London, UK"
                    nom_key = f"nom:{lpa_code}:{full_q.lower()}"
                    nom_val = cache.get(nom_key)
                    if isinstance(nom_val, dict) and not nom_val.get("rejected"):
                        matched_entries.append((nom_key, nom_val))

            if not matched_entries:
                j_roads = _extract_junction_roads(pot)
                if j_roads:
                    ovp_key = f"ovp:{lpa_code}:{'|'.join(r.lower() for r in j_roads[:3])}"
                    ovp_val = cache.get(ovp_key)
                    if (
                        isinstance(ovp_val, dict)
                        and not ovp_val.get("rejected")
                        and ovp_val.get("validation_rules_version") == 2
                        and ovp_val.get("lat") is not None
                        and ovp_val.get("lon") is not None
                        and LONDON_LAT_MIN <= float(ovp_val["lat"]) <= LONDON_LAT_MAX
                        and LONDON_LON_MIN <= float(ovp_val["lon"]) <= LONDON_LON_MAX
                    ):
                        matched_entries.append((ovp_key, ovp_val))

            if not matched_entries:
                errors.append(
                    f"{lpa_code} pot[{idx}]: coordinate has no provenance entry in {cache_path.name}"
                )
                continue

            if not any(
                entry.get("lat") is not None
                and entry.get("lon") is not None
                and abs(float(entry["lat"]) - lat) <= 0.00002
                and abs(float(entry["lon"]) - lon) <= 0.00002
                for _, entry in matched_entries
            ):
                errors.append(f"{lpa_code} pot[{idx}]: coordinate does not match its exact postcode or Nominatim query entry")
                continue

            if not any(_district_matches(lpa_code, lpa_name, e.get("admin_district")) for _, e in matched_entries):
                errors.append(f"{lpa_code} pot[{idx}]: coordinate admin district does not match the borough")

    return len(errors) == 0, errors, checked


def _lookup_cached_only(pot: dict[str, Any], lpa_code: str, lpa_name: str, cache: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Resolve an un-geocoded pot strictly from verified in-borough cache entries (no network)."""
    pc = _extract_postcode(pot)
    if pc:
        val = cache.get(f"pc:{pc.upper().replace(' ', '')}")
        if (
            isinstance(val, dict)
            and not val.get("rejected")
            and val.get("lat") is not None
            and val.get("lon") is not None
            and LONDON_LAT_MIN <= float(val["lat"]) <= LONDON_LAT_MAX
            and LONDON_LON_MIN <= float(val["lon"]) <= LONDON_LON_MAX
            and _district_matches(lpa_code, lpa_name, val.get("admin_district"))
        ):
            return "T1", val
    nq = _build_nominatim_query(pot)
    if nq:
        full_q = f"{nq}, {lpa_name}, London, UK" if lpa_code != "MDC-OPDC" else f"{nq}, London, UK"
        val = cache.get(f"nom:{lpa_code}:{full_q.lower()}")
        if (
            isinstance(val, dict)
            and not val.get("rejected")
            and val.get("validation_rules_version") == 2
            and val.get("lat") is not None
            and val.get("lon") is not None
            and LONDON_LAT_MIN <= float(val["lat"]) <= LONDON_LAT_MAX
            and LONDON_LON_MIN <= float(val["lon"]) <= LONDON_LON_MAX
            and _is_allowed_nominatim_hit(val, nq)[0]
            and _district_matches(lpa_code, lpa_name, val.get("admin_district"))
        ):
            return "T2", val
    j_roads = _extract_junction_roads(pot)
    if j_roads:
        val = cache.get(f"ovp:{lpa_code}:{'|'.join(r.lower() for r in j_roads[:3])}")
        if (
            isinstance(val, dict)
            and not val.get("rejected")
            and val.get("validation_rules_version") == 2
            and val.get("lat") is not None
            and val.get("lon") is not None
            and LONDON_LAT_MIN <= float(val["lat"]) <= LONDON_LAT_MAX
            and LONDON_LON_MIN <= float(val["lon"]) <= LONDON_LON_MAX
            and _district_matches(lpa_code, lpa_name, val.get("admin_district"))
        ):
            return "T2", val
    return None


def check_cache_sync(parsed_dir: Path, cache_path: Path) -> tuple[bool, list[str], int]:
    """Fail if provenance is broken OR any un-geocoded pot has an unapplied verified cache entry."""
    ok, errors, checked = verify_cache_provenance(parsed_dir, cache_path)
    if not cache_path.exists():
        return ok, errors, checked
    cache: dict[str, Any] = json.loads(cache_path.read_text(encoding="utf-8"))
    for fpath in sorted(parsed_dir.glob("*.json")):
        data = json.loads(fpath.read_text(encoding="utf-8"))
        lpa_code = str(data.get("lpa_code") or "")
        lpa_name = str(data.get("lpa_name") or "")
        for idx, pot in enumerate(data.get("transport_and_active_travel_pots") or []):
            if is_cited_city_s106_spend(lpa_code, pot):
                continue
            if pot.get("lat") is not None or pot.get("lon") is not None:
                continue
            if _lookup_cached_only(pot, lpa_code, lpa_name, cache) is not None:
                errors.append(f"{lpa_code} pot[{idx}]: verified cached coordinate is not applied to parsed record")
    return len(errors) == 0, errors, checked


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit-grade geocoder for parsed London IFS JSONs.")
    parser.add_argument("--parsed-dir", default="parsed", type=Path)
    parser.add_argument("--cache", default="data/geocode_cache.json", type=Path)
    parser.add_argument(
        "--verify-cache",
        action="store_true",
        help="Verify 100%% coordinate provenance in geocode_cache.json without issuing network calls",
    )
    parser.add_argument(
        "--check-sync",
        action="store_true",
        help="Verify 100%% provenance AND fail if any un-geocoded pot has an unapplied verified cache entry",
    )
    parser.add_argument(
        "--offline-only",
        action="store_true",
        help="Apply verified cached coordinates from geocode_cache.json without issuing network calls",
    )
    parser.add_argument(
        "--refresh-negative",
        action="store_true",
        help="Re-check stale null / district_mismatch:None cache entries with current validation rules",
    )
    args = parser.parse_args()

    if args.verify_cache or args.check_sync:
        if args.verify_cache:
            ok, errors, checked = verify_cache_provenance(args.parsed_dir, args.cache)
            if not ok:
                print(f"[FAIL] Geocode cache provenance failed ({len(errors)} error(s) across {checked} geocoded pots):", file=sys.stderr)
                for err in errors:
                    print(f"  ERROR: {err}", file=sys.stderr)
                return 1
            print(f"[PASS] Verified 100% geocode cache provenance across {checked} geocoded pots.")
        if args.check_sync:
            ok, errors, checked = check_cache_sync(args.parsed_dir, args.cache)
            if not ok:
                print(f"[FAIL] Geocode sync check failed ({len(errors)} error(s) across {checked} geocoded pots):", file=sys.stderr)
                for err in errors:
                    print(f"  ERROR: {err}", file=sys.stderr)
                return 1
            print(f"[PASS] Geocode cache and parsed records are 100% in sync ({checked} geocoded pots).")
        return 0

    cache: dict[str, Any] = {}
    if args.cache.exists():
        cache = json.loads(args.cache.read_text(encoding="utf-8"))

    before_geocoded = 0
    after_geocoded = 0
    tier1_hits = 0
    tier2_hits = 0
    skipped_generic = 0
    rejected = 0
    total_pots = 0

    for fpath in sorted(args.parsed_dir.glob("*.json")):
        raw_bytes = fpath.read_bytes()
        newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
        data = json.loads(raw_bytes.decode("utf-8"))
        pots = data.get("transport_and_active_travel_pots") or []
        if not pots:
            continue
        lpa_code = data["lpa_code"]
        lpa_name = data["lpa_name"]
        changed = False

        for idx, pot in enumerate(pots):
            total_pots += 1
            if is_cited_city_s106_spend(lpa_code, pot):
                skipped_generic += 1
                continue
            if pot.get("lat") is not None and pot.get("lon") is not None:
                before_geocoded += 1
                after_geocoded += 1
                continue

            if args.offline_only:
                hit = _lookup_cached_only(pot, lpa_code, lpa_name, cache)
                if hit:
                    tier, cached_res = hit
                    pot["lat"], pot["lon"] = cached_res["lat"], cached_res["lon"]
                    if tier == "T1" and not pot.get("postcode") and cached_res.get("postcode"):
                        pot["postcode"] = cached_res["postcode"]
                    if not pot.get("ward") and cached_res.get("ward"):
                        pot["ward"] = cached_res["ward"]
                    if tier == "T1":
                        tier1_hits += 1
                    else:
                        tier2_hits += 1
                    after_geocoded += 1
                    changed = True
                else:
                    skipped_generic += 1
                continue

            # Tier 1: Exact UK postcode
            pc = _extract_postcode(pot)
            if pc:
                res = _lookup_postcode(pc, cache)
                if res and _district_matches(lpa_code, lpa_name, res.get("admin_district")):
                    pot["lat"] = res["lat"]
                    pot["lon"] = res["lon"]
                    if not pot.get("postcode") and res.get("postcode"):
                        pot["postcode"] = res["postcode"]
                    if not pot.get("ward") and res.get("ward"):
                        pot["ward"] = res["ward"]
                    tier1_hits += 1
                    after_geocoded += 1
                    changed = True
                    print(f"  [T1] {lpa_code} pot[{idx}]: matched postcode")
                    continue

            # Tier 2: Named street/station/landmark via Nominatim + reverse borough check
            nq = _build_nominatim_query(pot)
            j_roads = _extract_junction_roads(pot)
            if not nq and not j_roads:
                skipped_generic += 1
                continue

            res = (
                _lookup_nominatim(nq, lpa_code, lpa_name, cache, refresh_negative=args.refresh_negative)
                if nq
                else None
            )
            if not (res and not res.get("rejected")) and j_roads:
                res = _lookup_overpass_junction(j_roads, lpa_code, lpa_name, cache, refresh_negative=args.refresh_negative)
            if res and not res.get("rejected"):
                pot["lat"] = res["lat"]
                pot["lon"] = res["lon"]
                if not pot.get("ward") and res.get("ward"):
                    pot["ward"] = res["ward"]
                tier2_hits += 1
                after_geocoded += 1
                changed = True
                print(f"  [T2] {lpa_code} pot[{idx}]: matched Nominatim result")
            else:
                rejected += 1
                print(f"  [SKIP] {lpa_code} pot[{idx}]: no eligible Nominatim result")

        if changed:
            payload = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").replace("\n", newline)
            fpath.write_bytes(payload.encode("utf-8"))
            if not args.offline_only:
                args.cache.parent.mkdir(parents=True, exist_ok=True)
                args.cache.write_text(json.dumps(cache, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

    if not args.offline_only:
        args.cache.parent.mkdir(parents=True, exist_ok=True)
        args.cache.write_text(json.dumps(cache, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

    print("\n=== Geocoding Summary ===")
    print(f"Total pots:        {total_pots}")
    print(f"Before geocoded:   {before_geocoded}")
    print(f"Tier 1 (postcode): +{tier1_hits}")
    print(f"Tier 2 (OSM):      +{tier2_hits}")
    print(f"After geocoded:    {after_geocoded}")
    print(f"Skipped generic:   {skipped_generic}")
    print(f"No match/rejected: {rejected}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
