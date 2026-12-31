#!/usr/bin/env python3
"""
Audit-grade Geocoder for London LPA 2025/26 IFS transport & active travel pots.

Two-tier verified enrichment (ZERO fabricated or cross-borough coordinates):
  - Tier 1: Exact UK postcode lookup via https://api.postcodes.io/postcodes/{pc}
  - Tier 2: Site-specific street/station/landmark lookup via Nominatim (bounded to
            Greater London, 1 req/s rate limit) STRICTLY reverse-verified against
            https://api.postcodes.io/postcodes?lon=...&lat=... to confirm the
            admin_district matches the pot's borough (OPDC allows Brent/Ealing/H&F).

Borough-wide / generic pots (e.g. "Highways", "Bike Hangars", "Travel Plans")
are explicitly skipped and left null so they are never pinned to a town hall.
All lookups are cached in data/geocode_cache.json for deterministic re-runs.
"""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "LCC-Developer-Cash-Geocoder/1.0 (https://github.com/ronit-bhattacharyya/london-developer-cash)"
POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b", re.IGNORECASE)

# London bounding box (approx Greater London)
LONDON_LAT_MIN, LONDON_LAT_MAX = 51.28, 51.70
LONDON_LON_MIN, LONDON_LON_MAX = -0.52, 0.34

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
    r"close|place|square|terrace|hill|row|walk|bridge|station|corner|triangle|"
    r"roundabout|junction|crossing|wharf|estate|circus|high\s+street|broadway|"
    r"gateway|basin|canal|towpath|quay|crescent|court|house|yard|market|works|"
    r"school|academy|centre|center|peninsula|village|common|heath|green|end|"
    r"a\d+|m\d+|b\d+)\b",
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
    # Strip leading numbering / £ figures for matching
    t_clean = re.sub(r"^\d+\.\s*(£[\d,.]+\s*)?", "", t).strip()
    for rx in GENERIC_RES:
        if rx.search(t) or rx.search(t_clean):
            return True
    return False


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
    # Reject generic descriptions with no spatial hint when taken from verbatim_row_label
    if not site and not SPATIAL_HINT_RE.search(candidate):
        return None

    # Clean up common noise
    q = candidate
    for rx in CLEAN_RE:
        q = rx.sub(" ", q)
    # Remove trailing generic project suffixes that hurt Nominatim recall
    q = re.sub(
        r"\b(cycle infrastructure|cycle path|contraflow cycle path|cycle route|cycle parking|"
        r"cycling improvements?|active travel project|active travel|healthy streets|"
        r"health streets|pedestrianisation|traffic calming|improvements?|works?|"
        r"renovation|regeneration|contribution|funding|scheme|phase\s*\d+|part\s*\d+|"
        r"programme|project|linear park|liveable neighbourhoods?|footway extension|"
        r"speed humps on|4 bicycle hangers for|cycle hangar|bike hangers?|"
        r"crossing improvements at the|re-design|bike track|lighting|landscaping)\b",
        " ",
        q,
        flags=re.IGNORECASE,
    )
    q = re.sub(r"[(),:;\"/–—]+", " ", q)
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


def _reverse_check_borough(lat: float, lon: float, cache: dict[str, Any]) -> dict[str, Any] | None:
    key = f"rev:{lat:.4f},{lon:.4f}"
    if key in cache:
        return cache[key]
    url = f"https://api.postcodes.io/postcodes?lon={lon}&lat={lat}&limit=1"
    try:
        data = _http_get_json(url)
        res = data.get("result") if data.get("status") == 200 else None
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
        pass
    cache[key] = None
    return None


def _lookup_nominatim(query: str, lpa_code: str, lpa_name: str, cache: dict[str, Any]) -> dict[str, Any] | None:
    full_q = f"{query}, {lpa_name}, London, UK" if lpa_code != "MDC-OPDC" else f"{query}, London, UK"
    key = f"nom:{lpa_code}:{full_q.lower()}"
    if key in cache:
        return cache[key]

    time.sleep(1.05)  # Respect Nominatim 1 req/s usage policy
    params = urllib.parse.urlencode(
        {
            "format": "json",
            "limit": "1",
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
        hit = data[0]
        lat = float(hit["lat"])
        lon = float(hit["lon"])
        if not (LONDON_LAT_MIN <= lat <= LONDON_LAT_MAX and LONDON_LON_MIN <= lon <= LONDON_LON_MAX):
            cache[key] = None
            return None
        rev = _reverse_check_borough(lat, lon, cache)
        if not rev or not _district_matches(lpa_code, lpa_name, rev.get("admin_district")):
            cache[key] = {"rejected": True, "reason": f"district_mismatch:{rev.get('admin_district') if rev else None}", "display_name": hit.get("display_name")}
            return None
        val = {
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "ward": rev.get("ward"),
            "postcode": rev.get("postcode"),
            "admin_district": rev.get("admin_district"),
            "display_name": hit.get("display_name"),
            "source": "nominatim+postcodes.io",
        }
        cache[key] = val
        return val
    except Exception as exc:
        print(f"  WARN nominatim error for '{full_q}': {exc}")
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit-grade geocoder for parsed London IFS JSONs.")
    parser.add_argument("--parsed-dir", default="parsed", type=Path)
    parser.add_argument("--cache", default="data/geocode_cache.json", type=Path)
    args = parser.parse_args()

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
        data = json.loads(fpath.read_text(encoding="utf-8"))
        pots = data.get("transport_and_active_travel_pots") or []
        if not pots:
            continue
        lpa_code = data["lpa_code"]
        lpa_name = data["lpa_name"]
        changed = False

        for pot in pots:
            total_pots += 1
            if pot.get("lat") is not None and pot.get("lon") is not None:
                before_geocoded += 1
                after_geocoded += 1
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
                    print(f"  [T1] {lpa_code} {pc} -> ({res['lat']}, {res['lon']}) [{res.get('ward')}]")
                    continue

            # Tier 2: Named street/station/landmark via Nominatim + reverse borough check
            nq = _build_nominatim_query(pot)
            if not nq:
                skipped_generic += 1
                continue

            res = _lookup_nominatim(nq, lpa_code, lpa_name, cache)
            if res and not res.get("rejected"):
                pot["lat"] = res["lat"]
                pot["lon"] = res["lon"]
                if not pot.get("ward") and res.get("ward"):
                    pot["ward"] = res["ward"]
                # Do not overwrite postcode with a nearest-neighbor postcode from reverse lookup
                tier2_hits += 1
                after_geocoded += 1
                changed = True
                print(f"  [T2] {lpa_code} '{nq}' -> ({res['lat']}, {res['lon']}) [{res.get('admin_district')}/{res.get('ward')}]")
            else:
                rejected += 1
                full_q = f"{nq}, {lpa_name}, London, UK" if lpa_code != "MDC-OPDC" else f"{nq}, London, UK"
                cached = cache.get(f"nom:{lpa_code}:{full_q.lower()}")
                reason = cached.get("reason") if isinstance(cached, dict) else "no_match"
                print(f"  [SKIP] {lpa_code} '{nq}' ({reason})")

        if changed:
            fpath.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            # Checkpoint cache per LPA
            args.cache.parent.mkdir(parents=True, exist_ok=True)
            args.cache.write_text(json.dumps(cache, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

    args.cache.parent.mkdir(parents=True, exist_ok=True)
    args.cache.write_text(json.dumps(cache, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

    print("\n=== Geocoding Summary ===")
    print(f"Total pots:        {total_pots}")
    print(f"Before geocoded:   {before_geocoded}")
    print(f"Tier 1 (postcode): +{tier1_hits}")
    print(f"Tier 2 (Nominatim):+{tier2_hits}")
    print(f"After geocoded:    {after_geocoded}")
    print(f"Skipped generic:   {skipped_generic}")
    print(f"No match/rejected: {rejected}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
