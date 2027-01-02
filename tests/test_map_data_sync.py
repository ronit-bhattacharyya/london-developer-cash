"""Regression guards ensuring map data, geocode cache, boundaries, and search index stay in sync."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
import scripts.daily_sync as daily_sync
import scripts.geocode_pots as geocoder
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

ROOT = Path(__file__).resolve().parent.parent


def test_parsed_and_geocode_cache_are_in_sync() -> None:
    """Fail if any verified cached coordinate is missing from parsed/*.json or provenance is broken."""
    ok, errors, checked = geocoder.check_cache_sync(ROOT / "parsed", ROOT / "data" / "geocode_cache.json")
    assert ok is True, f"Map coordinates out of sync ({len(errors)} errors across {checked} pots): {errors}"


def test_daily_sync_refreshes_cached_map_coordinates_into_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_source_builder
) -> None:
    """daily_sync applies cached coordinates in Stage 2.1b so staged DB and /api/map never lag behind cache."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = {
        "lpa_code": "E09000028",
        "lpa_name": "Southwark",
        "reporting_year": "2025/26",
        "compliance_status": "published_on_time",
        "publication_date": "2026-10-01",
        "reconciliation_checks": {"needs_human_review": False},
        "transport_and_active_travel_pots": [
            {
                "funding_stream": "S106",
                "category": "cycling_active_travel",
                "status": "allocated_unspent",
                "amount_gbp": 249900,
                "site_address": "Mandela Way (off Old Kent Road)",
                "lat": None,
                "lon": None,
                "description": "Mandela Way cycle infrastructure",
                "citation": {
                    "source_url": "https://example.test/southwark.pdf",
                    "page_number": 1,
                    "verbatim_row_label": "Mandela Way cycle infrastructure",
                },
            }
        ],
    }
    verified_source_builder["attach"](record)
    (parsed_dir / "E09000028.json").write_text(json.dumps(record), encoding="utf-8")

    cache_path = tmp_path / "geocode_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "nom:E09000028:mandela way, southwark, london, uk": {
                    "lat": 51.492173,
                    "lon": -0.079788,
                    "admin_district": "Southwark",
                    "ward": "Old Kent Road",
                    "class": "highway",
                    "type": "tertiary",
                    "validation_rules_version": 2,
                }
            }
        ),
        encoding="utf-8",
    )

    # Confirm drift is detected before sync
    ok_before, errs_before, _ = geocoder.check_cache_sync(parsed_dir, cache_path)
    assert ok_before is False and any("not applied" in e for e in errs_before)

    # Confirm combined --verify-cache --check-sync rejects BOTH unapplied cache entries AND uncached provenance
    monkeypatch.setattr(
        "sys.argv",
        ["geocode_pots.py", "--parsed-dir", str(parsed_dir), "--cache", str(cache_path), "--verify-cache", "--check-sync"],
    )
    assert geocoder.main() == 1
    bad_dir = tmp_path / "bad_prov"
    bad_dir.mkdir()
    bad_rec = json.loads((parsed_dir / "E09000028.json").read_text(encoding="utf-8"))
    bad_rec["transport_and_active_travel_pots"][0].update(lat=51.5, lon=-0.08)
    (bad_dir / "E09000028.json").write_text(json.dumps(bad_rec), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["geocode_pots.py", "--parsed-dir", str(bad_dir), "--cache", str(cache_path), "--verify-cache", "--check-sync"],
    )
    assert geocoder.main() == 1

    # Confirm Stage 2.2b enforces both --verify-cache and --check-sync
    steps = daily_sync.build_stage2_validation_commands(parsed_dir, verified_source_builder["raw_dir"], cache_path)
    assert "--verify-cache" in steps[1][0] and "--check-sync" in steps[1][0]

    # Run the offline-only sync step + build index, then verify /api/map matches 100%
    monkeypatch.setattr(geocoder, "_http_get_json", lambda *a, **kw: pytest.fail("offline sync must not call network"))
    monkeypatch.setattr(
        "sys.argv",
        ["geocode_pots.py", "--parsed-dir", str(parsed_dir), "--cache", str(cache_path), "--offline-only"],
    )
    assert geocoder.main() == 0
    ok_after, errs_after, checked = geocoder.check_cache_sync(parsed_dir, cache_path)
    assert ok_after is True and not errs_after and checked == 1

    db_path = tmp_path / "synced.db"
    build_index(
        parsed_dir,
        ROOT / "config" / "london_lpas.csv",
        ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path,
        raw_dir=verified_source_builder["raw_dir"],
    )
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT lat, lon FROM pots WHERE lpa_code = 'E09000028'").fetchone()
    assert row == (51.492173, -0.079788)

    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    res = TestClient(api_main.app).get("/api/map").json()
    assert res["counts"]["geocoded_pots"] == 1
    assert res["pots"][0]["lat"] == 51.492173 and res["pots"][0]["lon"] == -0.079788


def test_verify_map_boundaries_sync_fails_on_missing_or_extra_lpa(tmp_path: Path) -> None:
    """verify_map_boundaries_sync fails closed when boundaries omit an active LPA or add an unknown code."""
    lpas_csv = tmp_path / "lpas.csv"
    lpas_csv.write_text(
        "lpa_code,lpa_name,status\n"
        "E09000001,City of London,active\n"
        "MDC-OPDC,OPDC,active\n"
        "MDC-LLDC,LLDC,legacy_transition\n",
        encoding="utf-8",
    )
    bnd = tmp_path / "boundaries.geojson"
    bnd.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"lpa_code": "E09000001"}, "geometry": {"type": "Polygon", "coordinates": []}},
                    {"type": "Feature", "properties": {"lpa_code": "MDC-OPDC"}, "geometry": {"type": "Polygon", "coordinates": []}},
                ],
            }
        ),
        encoding="utf-8",
    )
    daily_sync.verify_map_boundaries_sync(bnd, lpas_csv)

    # Dropping MDC-OPDC must fail closed
    bnd.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"lpa_code": "E09000001"}, "geometry": {"type": "Polygon", "coordinates": []}},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="missing=\\['MDC-OPDC'\\]"):
        daily_sync.verify_map_boundaries_sync(bnd, lpas_csv)

    # Malformed feature (empty lpa_code) must fail closed
    bnd.write_text(
        json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"lpa_code": ""}, "geometry": {"type": "Polygon", "coordinates": []}}]}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Missing or empty lpa_code"):
        daily_sync.verify_map_boundaries_sync(bnd, lpas_csv)

    # Repo must bundle london_lpa_boundaries.geojson matching all active LPAs
    repo_bnd = ROOT / "config" / "london_lpa_boundaries.geojson"
    assert repo_bnd.is_file()
    daily_sync.verify_map_boundaries_sync(repo_bnd, ROOT / "config" / "london_lpas.csv")
