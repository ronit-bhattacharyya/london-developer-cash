"""Unit & adversarial regression tests for Story H3 geocoder precision & cache provenance."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import scripts.geocode_pots as geocoder


def test_h3_2_rejects_multi_neighbourhood_slash_queries_and_allows_junctions() -> None:
    """#37 / #136: 'Hoxton / Shoreditch' must be skipped; explicit road junctions remain eligible."""
    slash_pot = {
        "site_address": "Hoxton / Shoreditch",
        "description": "Civic partnership scheme",
        "citation": {"verbatim_row_label": "Hoxton Civic Partnership"},
    }
    assert geocoder._build_nominatim_query(slash_pot) is None

    junction_pot = {
        "site_address": "Willesden Lane / Cavendish Road junction",
        "description": "Pedestrian crossing",
        "citation": {"verbatim_row_label": "Pedestrian crossing"},
    }
    q = geocoder._build_nominatim_query(junction_pot)
    assert q is not None and "willesden lane" in q.lower()


def test_h3_2_rejects_commercial_shop_poi_janets_uk(monkeypatch: pytest.MonkeyPatch) -> None:
    """#37 / #136: Commercial shop/office/amenity/tourism Nominatim hits are rejected & recorded."""

    def fake_http_get_json(url: str, timeout: int = 12) -> Any:
        if "nominatim.openstreetmap.org" in url:
            return [
                {
                    "lat": "51.525601",
                    "lon": "-0.083665",
                    "class": "shop",
                    "type": "clothes",
                    "display_name": "Janets Uk, 86-90, Paul Street, Shoreditch, Hackney, EC2A 4NE",
                }
            ]
        return {"status": 200, "result": [{"admin_district": "Hackney", "admin_ward": "Hoxton", "postcode": "EC2A 4NE"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_http_get_json)
    cache: dict[str, Any] = {}
    res = geocoder._lookup_nominatim("Paul Street store", "E09000012", "Hackney", cache, sleep_seconds=0)
    assert res is None
    key = "nom:E09000012:paul street store, hackney, london, uk"
    assert cache[key]["rejected"] is True
    assert cache[key]["class"] == "shop"
    assert "rejected_osm_poi:shop" in cache[key]["reason"]


def test_h3_1_rejects_intra_borough_ambiguous_streets_over_500m(monkeypatch: pytest.MonkeyPatch) -> None:
    """#38 / #135: Havering 'North Street' (Romford vs Hornchurch, 3.14km apart) is rejected as ambiguous."""

    def fake_http_get_json(url: str, timeout: int = 12) -> Any:
        if "nominatim.openstreetmap.org" in url:
            assert "limit=5" in url
            return [
                {
                    "lat": "51.565096",
                    "lon": "0.220137",
                    "class": "highway",
                    "type": "secondary",
                    "display_name": "North Street, Hornchurch, London Borough of Havering",
                },
                {
                    "lat": "51.579137",
                    "lon": "0.179862",
                    "class": "highway",
                    "type": "secondary",
                    "display_name": "North Street, Romford, London Borough of Havering",
                },
            ]
        return {"status": 200, "result": [{"admin_district": "Havering", "admin_ward": "Romford", "postcode": "RM1 1BP"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_http_get_json)
    cache: dict[str, Any] = {}
    res = geocoder._lookup_nominatim("North Street", "E09000016", "Havering", cache, sleep_seconds=0)
    assert res is None
    key = "nom:E09000016:north street, havering, london, uk"
    assert cache[key]["rejected"] is True
    assert cache[key]["reason"] == "ambiguous_intra_borough_match"
    assert cache[key]["max_spread_m"] > 2500.0


def test_h3_1_allows_unambiguous_single_street_segments_under_500m(monkeypatch: pytest.MonkeyPatch) -> None:
    """#135: Two adjacent segments of Totterdown Street (<150m apart) in Wandsworth succeed."""

    def fake_http_get_json(url: str, timeout: int = 12) -> Any:
        if "nominatim.openstreetmap.org" in url:
            return [
                {
                    "lat": "51.42810",
                    "lon": "-0.16650",
                    "class": "highway",
                    "type": "residential",
                    "display_name": "Totterdown Street, Tooting, London Borough of Wandsworth",
                },
                {
                    "lat": "51.42825",
                    "lon": "-0.16560",
                    "class": "highway",
                    "type": "residential",
                    "display_name": "Totterdown Street, Tooting, London Borough of Wandsworth",
                },
            ]
        return {"status": 200, "result": [{"admin_district": "Wandsworth", "admin_ward": "Tooting Broadway", "postcode": "SW17 8TA"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_http_get_json)
    cache: dict[str, Any] = {}
    res = geocoder._lookup_nominatim("Totterdown Street, Tooting", "E09000032", "Wandsworth", cache, sleep_seconds=0)
    assert res is not None
    assert res["admin_district"] == "Wandsworth"
    assert res["class"] == "highway"


def test_h3_3_verify_cache_provenance_detects_uncached_and_cross_borough(tmp_path: Path) -> None:
    """#137: --verify-cache passes when cached in-borough and fails on uncached or cross-borough coords."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    cache_path = tmp_path / "geocode_cache.json"

    lpa_doc = {
        "lpa_code": "E09000028",
        "lpa_name": "Southwark",
        "transport_and_active_travel_pots": [
            {
                "site_address": "Mandela Way, SE1 5GG",
                "postcode": "SE1 5GG",
                "lat": 51.4912,
                "lon": -0.0785,
            }
        ],
    }
    lpa_file = parsed_dir / "E09000028.json"
    lpa_file.write_text(json.dumps(lpa_doc), encoding="utf-8")

    # 1. Empty cache -> uncached failure
    cache_path.write_text("{}", encoding="utf-8")
    ok_empty, errs_empty, checked = geocoder.verify_cache_provenance(parsed_dir, cache_path)
    assert ok_empty is False
    assert checked == 1
    assert any("no provenance entry" in e for e in errs_empty)

    # 2. Cross-borough district in cache -> mismatch failure
    cache_path.write_text(
        json.dumps({"pc:SE15GG": {"lat": 51.4912, "lon": -0.0785, "admin_district": "Lambeth"}}),
        encoding="utf-8",
    )
    ok_cross, errs_cross, _ = geocoder.verify_cache_provenance(parsed_dir, cache_path)
    assert ok_cross is False
    assert any("does not match Southwark" in e for e in errs_cross)

    # 3. Verified in-borough cache entry -> passes
    cache_path.write_text(
        json.dumps({"pc:SE15GG": {"lat": 51.4912, "lon": -0.0785, "admin_district": "Southwark"}}),
        encoding="utf-8",
    )
    ok_good, errs_good, _ = geocoder.verify_cache_provenance(parsed_dir, cache_path)
    assert ok_good is True, errs_good

    # A nearby but unrelated successful geocode is not provenance for this pot.
    cache_path.write_text(
        json.dumps({"nom:E09000028:unrelated street, southwark, london, uk": {
            "lat": 51.4912, "lon": -0.0785, "admin_district": "Southwark"
        }}),
        encoding="utf-8",
    )
    ok_nearby, errs_nearby, _ = geocoder.verify_cache_provenance(parsed_dir, cache_path)
    assert ok_nearby is False
    assert any("no provenance entry" in e for e in errs_nearby)
