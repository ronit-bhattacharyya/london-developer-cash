"""Stable public finding links never resolve by an unstable index ordinal (#175)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_source_builder):
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    record = json.loads((ROOT / "sample_data/parsed/E09000028.json").read_text(encoding="utf-8"))
    template = record["transport_and_active_travel_pots"][0]
    record["transport_and_active_travel_pots"] = []
    for number in range(15):
        pot = dict(template)
        pot["citation"] = dict(template["citation"], verbatim_row_label=f"Project {number} & St John's")
        pot["site_address"] = f"Street {number} & St John's"
        pot["description"] = f"Evidence for project {number}"
        pot["amount_gbp"] = float(100 + number)
        record["transport_and_active_travel_pots"].append(pot)
    verified_source_builder["attach"](record)
    (parsed / "E09000028.json").write_text(json.dumps(record), encoding="utf-8")
    db = tmp_path / "index.db"
    build_index(parsed, ROOT / "config/london_lpas.csv", ROOT / "config/lcc_danger_hotspots_2026.json", db,
                raw_dir=verified_source_builder["raw_dir"])
    monkeypatch.setattr(api_main, "DB_PATH", db)
    return TestClient(api_main.app), db


def _link(hit: dict) -> tuple[str, dict[str, str]]:
    return f"/api/findings/{hit['share_identity']}", {
        "revision": hit["share_revision"],
        "authority": hit["lpa_code"],
        "stream": hit["funding_stream"],
    }


def test_finding_beyond_first_ten_survives_index_ordinal_reordering(index):
    client, db = index
    params = {"query": "Evidence", "borough": "Southwark"}
    first_ten = client.post("/api/search", json={**params, "top_k": 10}).json()["results"]
    all_hits = client.post("/api/search", json={**params, "top_k": 25}).json()["results"]
    hit = all_hits[-1]
    assert hit["pot_id"] not in {item["pot_id"] for item in first_ten}

    url, query = _link(hit)
    original = client.get(url, params=query)
    assert original.status_code == 200
    assert original.json()["result"]["site_address"] == hit["site_address"]

    # Swap pot_id with the first record to prove resolution does not depend on pot_id/rank.
    with sqlite3.connect(db) as conn:
        other = first_ten[0]["pot_id"]
        conn.execute("UPDATE pots SET pot_id = 'temporary' WHERE pot_id = ?", (hit["pot_id"],))
        conn.execute("UPDATE pots_fts SET pot_id = 'temporary' WHERE pot_id = ?", (hit["pot_id"],))
        conn.execute("UPDATE pots SET pot_id = ? WHERE pot_id = ?", (hit["pot_id"], other))
        conn.execute("UPDATE pots_fts SET pot_id = ? WHERE pot_id = ?", (hit["pot_id"], other))
        conn.execute("UPDATE pots SET pot_id = ? WHERE pot_id = 'temporary'", (other,))
        conn.execute("UPDATE pots_fts SET pot_id = ? WHERE pot_id = 'temporary'", (other,))

    reordered = client.get(url, params=query)
    assert reordered.status_code == 200
    assert reordered.json()["result"]["site_address"] == hit["site_address"]
    assert reordered.json()["result"]["pot_id"] == other


def test_changed_missing_withheld_and_invalid_links_fail_closed(index):
    client, db = index
    hit = client.post("/api/search", json={"query": "Evidence", "borough": "Southwark"}).json()["results"][0]
    url, query = _link(hit)

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE pots SET description = 'Changed evidence' WHERE pot_id = ?", (hit["pot_id"],))
        conn.execute("UPDATE pots_fts SET description = 'Changed evidence' WHERE pot_id = ?", (hit["pot_id"],))
    changed = client.get(url, params=query)
    assert changed.status_code == 409 and "changed" in changed.json()["detail"]

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE pots SET source_url = 'https://example.test/new' WHERE pot_id = ?", (hit["pot_id"],))
    missing = client.get(url, params=query)
    assert missing.status_code == 404 and "changed" in missing.json()["detail"]

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE lpas SET needs_human_review = 1 WHERE lpa_code = ?", (hit["lpa_code"],))
    withheld = client.get(url, params=query)
    assert withheld.status_code == 410 and "withheld" in withheld.json()["detail"]

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE lpas SET compliance_status = 'missing_2025_26' WHERE lpa_code = ?", (hit["lpa_code"],))
    no_report = client.get(url, params=query)
    assert no_report.status_code == 410 and "not verified" in no_report.json()["detail"]

    assert client.get("/api/findings/not-a-valid-id", params=query).status_code == 422
    assert client.get(f"/api/findings/{'a' * 64}", params={**query, "revision": "bad"}).status_code == 422
