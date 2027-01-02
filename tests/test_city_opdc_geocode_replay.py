"""Regression coverage for the source-backed City and OPDC locations."""

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import scripts.geocode_pots as geocoder

ROOT = Path(__file__).resolve().parents[1]


def test_city_and_opdc_cached_replay_does_not_add_unsupported_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    refs = {
        "E09000001": {"22/00748/FULMAJ"},
        "MDC-OPDC": {"SSP 2433", "SSP 2407A"},
    }
    for code, wanted in refs.items():
        record = json.loads((ROOT / "parsed" / f"{code}.json").read_text(encoding="utf-8"))
        record["transport_and_active_travel_pots"] = [
            p for p in record["transport_and_active_travel_pots"] if p.get("planning_ref") in wanted
        ]
        assert len(record["transport_and_active_travel_pots"]) == len(wanted)
        if code == "E09000001":
            city = record["transport_and_active_travel_pots"][0]
            assert (city["lat"], city["lon"], city["ward"]) == (51.51339, -0.10375, "Farringdon Within")
            city.update(lat=None, lon=None, ward=None)
        (parsed_dir / f"{code}.json").write_text(json.dumps(record), encoding="utf-8")

    cache = tmp_path / "geocode_cache.json"
    cache.write_bytes((ROOT / "data" / "geocode_cache.json").read_bytes())
    monkeypatch.setattr(sys, "argv", ["geocode_pots.py", "--parsed-dir", str(parsed_dir), "--cache", str(cache)])

    no_network = Mock(side_effect=AssertionError("geocoder replay must use the recorded cache"))
    lookups = []
    lookup = geocoder._lookup_nominatim

    def record_lookup(query: str, lpa_code: str, lpa_name: str, cache_obj: dict[str, Any], **kwargs: Any) -> Any:
        result = lookup(query, lpa_code, lpa_name, cache_obj, **kwargs)
        lookups.append((query, lpa_code, result))
        return result

    monkeypatch.setattr(geocoder, "_http_get_json", no_network)
    monkeypatch.setattr(geocoder, "_lookup_nominatim", record_lookup)
    assert geocoder.main() == 0
    no_network.assert_not_called()

    city = json.loads((parsed_dir / "E09000001.json").read_text(encoding="utf-8"))["transport_and_active_travel_pots"][0]
    assert (city["lat"], city["lon"], city["ward"], city["postcode"]) == (51.51339, -0.10375, "Farringdon Within", None)
    opdc = json.loads((parsed_dir / "MDC-OPDC.json").read_text(encoding="utf-8"))["transport_and_active_travel_pots"]
    assert {p["planning_ref"] for p in opdc} == refs["MDC-OPDC"]
    assert all(p["lat"] is None and p["lon"] is None and p["ward"] is None for p in opdc)
    assert [(q, code, result) for q, code, result in lookups if code == "MDC-OPDC"] == [
        ("North Acton", "MDC-OPDC", None), ("North Acton", "MDC-OPDC", None)
    ]
    assert json.loads(cache.read_text(encoding="utf-8"))["nom:MDC-OPDC:north acton, london, uk"]["rejected"] is True


def test_cold_cache_rejects_station_for_area_wide_query_but_allows_station_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_http_get_json(url: str, timeout: int = 12) -> Any:
        host = urlsplit(url).hostname
        if host == "nominatim.openstreetmap.org":
            return [
                {
                    "lat": "51.523577",
                    "lon": "-0.259782",
                    "class": "railway",
                    "type": "station",
                    "display_name": "North Acton, Victoria Road, Park Royal, London Borough of Ealing, W3 6UP",
                }
            ]
        assert host == "api.postcodes.io"
        return {"status": 200, "result": [{"admin_district": "Ealing", "admin_ward": "North Acton", "postcode": "W3 6UP"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_http_get_json)
    cache: dict[str, Any] = {}
    assert geocoder._lookup_nominatim("North Acton", "MDC-OPDC", "OPDC", cache, sleep_seconds=0) is None
    entry = cache["nom:MDC-OPDC:north acton, london, uk"]
    assert entry["rejected"] is True
    assert entry["reason"] == "location_scope_mismatch:station_not_area_wide"

    res = geocoder._lookup_nominatim("North Acton Station", "MDC-OPDC", "OPDC", {}, sleep_seconds=0)
    assert res is not None and res["admin_district"] == "Ealing"
