"""Map endpoint retains cited records even when coordinates are incomplete (#177)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

ROOT = Path(__file__).resolve().parent.parent


def test_map_returns_unmapped_records_and_explicit_review_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_source_builder
) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    boroughs = (
        ("E09000028", "Southwark", [(51.5, -0.1, "unallocated"), (None, None, "allocated_unspent")]),
        ("E09000032", "Wandsworth", [(None, None, "spent_in_year"), (51.4, None, "unverified")]),
        ("E09000022", "Lambeth", [(51.45, -0.11, "allocation_reported")]),
    )
    for code, name, rows in boroughs:
        pots = [
            {
                "funding_stream": "S106",
                "category": "cycling_active_travel",
                "status": status,
                "amount_gbp": 1000,
                "site_address": f"{name} route {i}",
                "description": "Cycling project",
                "lat": lat,
                "lon": lon,
                "citation": {
                    "source_url": "https://example.test/statement.pdf",
                    "page_number": i,
                    "verbatim_row_label": f"{name} route {i}",
                },
            }
            for i, (lat, lon, status) in enumerate(rows, 1)
        ]
        record = {
            "lpa_code": code,
            "lpa_name": name,
            "reporting_year": "2025/26",
            "compliance_status": "published_on_time",
            "publication_date": "2026-10-01",
            "reconciliation_checks": {"needs_human_review": False},
            "transport_and_active_travel_pots": pots,
        }
        verified_source_builder["attach"](record)
        (parsed / f"{code}.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "map.db"
    build_index(parsed, ROOT / "config/london_lpas.csv", ROOT / "config/lcc_danger_hotspots_2026.json", db_path,
                raw_dir=verified_source_builder["raw_dir"])
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    client = TestClient(api_main.app)

    result = client.get("/api/map").json()
    assert result["counts"]["records"] == 3
    assert result["counts"]["geocoded_pots"] == 1
    assert result["counts"]["unmapped_records"] == 2
    assert len(result["records"]) == 3
    assert len(result["pots"]) == 1
    assert all(rec["lat"] is not None and rec["lon"] is not None for rec in result["pots"])
    unmapped = [rec for rec in result["records"] if rec["lat"] is None or rec["lon"] is None]
    assert len(unmapped) == 2
    assert all(rec["status"] not in ("unverified", "allocation_reported") for rec in result["records"])
    assert all(rec["citation"]["source_url"] and rec["citation"]["page_number"] for rec in unmapped)

    review = client.get("/api/map?include_unverified=true").json()
    assert review["counts"]["records"] == 5
    assert review["counts"]["geocoded_pots"] == 2
    assert review["counts"]["unmapped_records"] == 3
    unknown = next(rec for rec in review["records"] if rec["status"] == "unverified")
    assert unknown["lat"] == 51.4 and unknown["lon"] is None
    assert "not been established" in unknown["data_quality_caveat"]

    # Stale index must not surface rows for missing, legacy, or quarantined authorities.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE lpas SET compliance_status = 'missing_2025_26' WHERE lpa_code = 'E09000028'")
        conn.execute("UPDATE lpas SET compliance_status = 'legacy_transition' WHERE lpa_code = 'E09000032'")
    guarded = client.get("/api/map?include_unverified=true").json()
    assert all(rec["lpa_code"] not in {"E09000028", "E09000032"} for rec in guarded["records"])
    assert guarded["counts"]["records"] == 1
