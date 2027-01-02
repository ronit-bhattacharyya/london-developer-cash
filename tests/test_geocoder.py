"""Unit & adversarial regression tests for Story H3 geocoder precision & cache provenance."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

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
        host = urlsplit(url).hostname
        if host == "nominatim.openstreetmap.org":
            return [
                {
                    "lat": "51.525601",
                    "lon": "-0.083665",
                    "class": "shop",
                    "type": "clothes",
                    "display_name": "Janets Uk, 86-90, Paul Street, Shoreditch, Hackney, EC2A 4NE",
                }
            ]
        pytest.fail(f"Unexpected HTTP host: {host}")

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
        request = urlsplit(url)
        if request.hostname == "nominatim.openstreetmap.org":
            assert parse_qs(request.query)["limit"] == ["5"]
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
        assert request.hostname == "api.postcodes.io"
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
        host = urlsplit(url).hostname
        if host == "nominatim.openstreetmap.org":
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
        assert host == "api.postcodes.io"
        return {"status": 200, "result": [{"admin_district": "Wandsworth", "admin_ward": "Tooting Broadway", "postcode": "SW17 8TA"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_http_get_json)
    cache: dict[str, Any] = {}
    res = geocoder._lookup_nominatim("Totterdown Street, Tooting", "E09000032", "Wandsworth", cache, sleep_seconds=0)
    assert res is not None
    assert res["admin_district"] == "Wandsworth"
    assert res["class"] == "highway"


def test_geocoder_cli_keeps_lookup_details_out_of_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    lpa_file = parsed_dir / "E09000028.json"
    lpa_doc = {
        "lpa_code": "E09000028",
        "lpa_name": "Southwark",
        "transport_and_active_travel_pots": [
            {"postcode": "SE1 5GG"},
            {"site_address": "Mandela Way"},
            {"site_address": "Unmatched Street"},
        ],
    }
    lpa_file.write_text(json.dumps(lpa_doc), encoding="utf-8")
    cache_path = tmp_path / "geocode_cache.json"
    cache = {
        "pc:SE15GG": {"lat": 51.4912, "lon": -0.0785, "admin_district": "Southwark"},
        "nom:E09000028:mandela way, southwark, london, uk": {
            "lat": 51.4913,
            "lon": -0.0786,
            "admin_district": "Southwark",
            "class": "highway",
            "validation_rules_version": 2,
        },
    }
    cache_path.write_text(json.dumps(cache), encoding="utf-8")

    def fail_lookup(url: str, timeout: int = 12) -> Any:
        raise OSError("request details")

    monkeypatch.setattr(geocoder, "_http_get_json", fail_lookup)
    monkeypatch.setattr(geocoder.time, "sleep", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["geocode_pots.py", "--parsed-dir", str(parsed_dir), "--cache", str(cache_path)])

    assert geocoder.main() == 0

    captured = capsys.readouterr()
    assert "[T1] E09000028 pot[0]" in captured.out
    assert "[T2] E09000028 pot[1]" in captured.out
    assert "[SKIP] E09000028 pot[2]" in captured.out
    assert "Nominatim lookup failed for E09000028 (OSError)" in captured.out
    for detail in ("SE1 5GG", "51.4912", "-0.0785", "51.4913", "-0.0786", "Mandela Way", "Unmatched Street", "request details"):
        assert detail not in captured.out
        assert detail not in captured.err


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
    assert "51.4912" not in errs_empty[0]
    assert "-0.0785" not in errs_empty[0]

    # 2. Cross-borough district in cache -> mismatch failure
    cache_path.write_text(
        json.dumps({"pc:SE15GG": {"lat": 51.4912, "lon": -0.0785, "admin_district": "Lambeth, Example address"}}),
        encoding="utf-8",
    )
    ok_cross, errs_cross, _ = geocoder.verify_cache_provenance(parsed_dir, cache_path)
    assert ok_cross is False
    assert errs_cross == ["E09000028 pot[0]: coordinate admin district does not match the borough"]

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


def test_bridge_300m_reverse_fallback_and_overpass_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify OSM man_made=bridge + 300m river fallback and Overpass explicit road junctions + provenance."""

    # 1. Wandsworth Bridge (man_made=bridge, 100m postcodes.io empty over river, 300m matches Wandsworth)
    def fake_bridge_http(url: str, timeout: int = 12) -> Any:
        parsed = urlsplit(url)
        if parsed.hostname == "nominatim.openstreetmap.org":
            return [
                {
                    "lat": "51.464894",
                    "lon": "-0.187742",
                    "class": "man_made",
                    "type": "bridge",
                    "display_name": "Wandsworth Bridge, Wandsworth, SW18 1AY",
                }
            ]
        assert parsed.hostname == "api.postcodes.io"
        if "radius=300" not in parsed.query:
            return {"status": 200, "result": None}
        return {"status": 200, "result": [{"admin_district": "Wandsworth", "admin_ward": "Wandsworth Town", "postcode": "SW18 1AY"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_bridge_http)
    b_cache: dict[str, Any] = {}
    b_res = geocoder._lookup_nominatim("Wandsworth Bridge", "E09000032", "Wandsworth", b_cache, sleep_seconds=0)
    assert b_res is not None
    assert b_res["admin_district"] == "Wandsworth"
    assert b_res["class"] == "man_made" and b_res["type"] == "bridge"

    # 2. Explicit road junction via Overpass shared node + verify_cache_provenance
    assert geocoder._extract_junction_roads({"site_address": "Elephant & Castle / Walworth"}) is None
    assert geocoder._extract_junction_roads({"site_address": "Hoxton / Shoreditch crossing"}) is None
    j_pot = {
        "site_address": "Willesden Lane / Cavendish Road / The Avenue junction, NW6",
        "citation": {"verbatim_row_label": "Pedestrian crossing Willesden Lane/Cavendish Road/The Avenue junction NW6"},
    }
    roads = geocoder._extract_junction_roads(j_pot)
    assert roads == ["Willesden Lane", "Cavendish Road", "The Avenue"]

    def fake_overpass_http(url: str, timeout: int = 12) -> Any:
        parsed = urlsplit(url)
        if parsed.hostname == "overpass-api.de":
            return {"elements": [{"type": "node", "id": 2373562, "lat": 51.543077, "lon": -0.208411}]}
        assert parsed.hostname == "api.postcodes.io"
        return {"status": 200, "result": [{"admin_district": "Brent", "admin_ward": "Brondesbury Park", "postcode": "NW6 7YA"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_overpass_http)
    j_cache: dict[str, Any] = {}
    j_res = geocoder._lookup_overpass_junction(roads, "E09000005", "Brent", j_cache, sleep_seconds=0)
    assert j_res is not None
    assert j_res["admin_district"] == "Brent"
    assert j_res["source"] == "overpass+postcodes.io"

    parsed_dir = tmp_path / "parsed_prov"
    parsed_dir.mkdir()
    (parsed_dir / "E09000032.json").write_text(
        json.dumps(
            {
                "lpa_code": "E09000032",
                "lpa_name": "Wandsworth",
                "transport_and_active_travel_pots": [
                    {"site_address": "Wandsworth Bridge", "lat": 51.464894, "lon": -0.187742}
                ],
            }
        ),
        encoding="utf-8",
    )
    (parsed_dir / "E09000005.json").write_text(
        json.dumps(
            {
                "lpa_code": "E09000005",
                "lpa_name": "Brent",
                "transport_and_active_travel_pots": [
                    {**j_pot, "lat": 51.543077, "lon": -0.208411}
                ],
            }
        ),
        encoding="utf-8",
    )
    merged_cache = tmp_path / "merged_cache.json"
    merged_cache.write_text(json.dumps({**b_cache, **j_cache}), encoding="utf-8")
    ok_prov, errs_prov, count_prov = geocoder.verify_cache_provenance(parsed_dir, merged_cache)
    assert ok_prov is True, errs_prov
    assert count_prov == 2

    # 3. Stale/unversioned ovp: cache entry must be rejected by verify_cache_provenance
    stale_j_cache = {k: {**v, "validation_rules_version": 1} if k.startswith("ovp:") else v for k, v in j_cache.items()}
    merged_cache.write_text(json.dumps({**b_cache, **stale_j_cache}), encoding="utf-8")
    ok_stale, errs_stale, _ = geocoder.verify_cache_provenance(parsed_dir, merged_cache)
    assert ok_stale is False
    assert any("no provenance entry" in e for e in errs_stale)

    # 4. Pinned City S106 Crossrail spend exception row is skipped untouched by main()
    city_dir = tmp_path / "city_skip"
    city_dir.mkdir()
    city_pot = {
        "funding_stream": "S106",
        "category": "healthy_streets_public_realm",
        "status": "spent_in_year",
        "amount_gbp": 12796.34,
        "planning_ref": None,
        "site_address": "Moorgate",
        "postcode": None,
        "ward": None,
        "lat": None,
        "lon": None,
        "description": "S106 expenditure on Crossrail Moorgate urban integration; not an unspent balance.",
        "citation": {
            "source_url": "https://www.cityoflondon.gov.uk/assets/Services-Environment/infrastructure-funding-statement-2025-26.pdf",
            "page_number": 27,
            "table_ref": "Table 6 – Details of S106 spend in 2025-26",
            "verbatim_row_label": "L5-Crossrail Moorgate Urban Integration",
        },
    }
    (city_dir / "E09000001.json").write_text(
        json.dumps({"lpa_code": "E09000001", "lpa_name": "City of London", "transport_and_active_travel_pots": [city_pot]}),
        encoding="utf-8",
    )
    city_cache = tmp_path / "city_cache.json"
    city_cache.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(geocoder, "_http_get_json", lambda *a, **kw: pytest.fail("pinned City S106 exception must be skipped"))
    monkeypatch.setattr(sys, "argv", ["geocode_pots.py", "--parsed-dir", str(city_dir), "--cache", str(city_cache)])
    assert geocoder.main() == 0
    saved_city = json.loads((city_dir / "E09000001.json").read_text(encoding="utf-8"))["transport_and_active_travel_pots"][0]
    assert saved_city["lat"] is None and saved_city["lon"] is None and saved_city["ward"] is None


def test_query_normalizations_dual_streets_and_offline_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Named stations/bridges/areas/dual-streets normalize cleanly and --check-sync detects unapplied cache hits."""
    assert geocoder._build_nominatim_query({"site_address": "Leyton Underground Station"}) == "Leyton Station"
    assert geocoder._build_nominatim_query({"site_address": "Fleet Street Area"}) == "Fleet Street"
    assert geocoder._build_nominatim_query({"site_address": "Mandela Way (off Old Kent Road)"}) == "Mandela Way"
    assert geocoder._build_nominatim_query({"citation": {"verbatim_row_label": "Golden Jubilee Footbridge Improvements"}}) == "Golden Jubilee Bridge"
    assert geocoder._extract_junction_roads({"citation": {"verbatim_row_label": "Sackville Street and Vigo Street Public Realm"}}) == ["Sackville Street", "Vigo Street"]
    assert geocoder._extract_junction_roads({"site_address": "Church End and Roundwood"}) is None

    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    doc = {"lpa_code": "E09000028", "lpa_name": "Southwark", "transport_and_active_travel_pots": [{"site_address": "Mandela Way (off Old Kent Road)", "lat": None, "lon": None}]}
    (parsed_dir / "E09000028.json").write_text(json.dumps(doc), encoding="utf-8")
    cache_path = tmp_path / "geocode_cache.json"
    cache_path.write_text(json.dumps({
        "nom:E09000028:mandela way, southwark, london, uk": {
            "lat": 51.492173, "lon": -0.079788, "admin_district": "Southwark",
            "ward": "Old Kent Road", "class": "highway", "type": "tertiary", "validation_rules_version": 2,
        }
    }), encoding="utf-8")
    ok_before, errs_before, _ = geocoder.check_cache_sync(parsed_dir, cache_path)
    assert ok_before is False and any("not applied" in e for e in errs_before)

    monkeypatch.setattr(geocoder, "_http_get_json", lambda *a, **kw: pytest.fail("offline-only must not call network"))
    monkeypatch.setattr(sys, "argv", ["geocode_pots.py", "--parsed-dir", str(parsed_dir), "--cache", str(cache_path), "--offline-only"])
    assert geocoder.main() == 0
    ok_after, errs_after, checked = geocoder.check_cache_sync(parsed_dir, cache_path)
    assert ok_after is True and not errs_after and checked == 1


