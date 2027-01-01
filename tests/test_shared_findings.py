"""Stable public finding links never resolve by an unstable index ordinal."""
import json
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def index(tmp_path, monkeypatch):
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    record = json.loads((ROOT / "parsed/E09000028.json").read_text(encoding="utf-8"))
    template = record["transport_and_active_travel_pots"][0]
    record["transport_and_active_travel_pots"] = []
    for number in range(15):
        pot = dict(template)
        pot["citation"] = dict(template["citation"], verbatim_row_label=f"Project {number} & St John's")
        pot["site_address"] = f"Street {number} & St John's"
        pot["description"] = f"Evidence for project {number}"
        pot["amount_gbp"] = float(100 + number)
        record["transport_and_active_travel_pots"].append(pot)
    (parsed / "E09000028.json").write_text(json.dumps(record), encoding="utf-8")
    db = tmp_path / "index.db"
    build_index(parsed, ROOT / "config/london_lpas.csv", ROOT / "config/lcc_danger_hotspots_2026.json", db)
    monkeypatch.setattr(api_main, "DB_PATH", db)
    return TestClient(api_main.app), db


def link(hit):
    return f"/api/findings/{hit['share_identity']}", {
        "revision": hit["share_revision"], "authority": hit["lpa_code"],
        "stream": hit["funding_stream"], "year": hit["reporting_year"],
    }


def test_finding_beyond_first_ten_survives_index_ordinal_reordering(index):
    client, db = index
    params = {"query": "", "borough": "Southwark"}
    first_ten = client.post("/api/search", json={**params, "top_k": 10}).json()["results"]
    all_hits = client.post("/api/search", json={**params, "top_k": 25}).json()["results"]
    hit = all_hits[-1]
    assert hit["pot_id"] not in {item["pot_id"] for item in first_ten}
    url, query = link(hit)
    original = client.get(url, params=query)
    assert original.status_code == 200
    assert original.json()["result"]["site_address"] == hit["site_address"]
    with sqlite3.connect(db) as conn:
        other = first_ten[0]["pot_id"]
        conn.execute("UPDATE pots SET pot_id = 'temporary' WHERE pot_id = ?", (hit["pot_id"],))
        conn.execute("UPDATE pots SET pot_id = ? WHERE pot_id = ?", (hit["pot_id"], other))
        conn.execute("UPDATE pots SET pot_id = ? WHERE pot_id = 'temporary'", (other,))
    reordered = client.get(url, params=query)
    assert reordered.status_code == 200
    assert reordered.json()["result"]["site_address"] == hit["site_address"]
    assert reordered.json()["result"]["pot_id"] == other


def test_changed_missing_withheld_and_invalid_links_fail_closed(index):
    client, db = index
    hit = client.post("/api/search", json={"query": "", "borough": "Southwark"}).json()["results"][0]
    url, query = link(hit)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE pots SET description = 'Changed evidence' WHERE pot_id = ?", (hit["pot_id"],))
    changed = client.get(url, params=query)
    assert changed.status_code == 409 and "changed" in changed.json()["detail"]
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE pots SET source_url = 'https://example.test/new' WHERE pot_id = ?", (hit["pot_id"],))
    missing = client.get(url, params=query)
    assert missing.status_code == 404 and "changed" in missing.json()["detail"]
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE lpas SET needs_human_review = 1, quarantined_funding_streams_json = ? WHERE lpa_code = ?", (json.dumps([hit["funding_stream"]]), hit["lpa_code"]))
    withheld = client.get(url, params=query)
    assert withheld.status_code == 410 and "withheld" in withheld.json()["detail"]
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE lpas SET compliance_status = 'missing_2025_26' WHERE lpa_code = ?", (hit["lpa_code"],))
    no_report = client.get(url, params=query)
    assert no_report.status_code == 410 and "not verified" in no_report.json()["detail"]
    assert client.get("/api/findings/not-a-valid-id", params=query).status_code == 422


def test_older_index_without_reporting_year_handles_blank_and_specific_year(index):
    client, db = index
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE pots DROP COLUMN reporting_year")
    hit = client.post("/api/search", json={"query": "", "borough": "Southwark"}).json()["results"][0]
    assert hit["reporting_year"] is None
    url, query = link(hit)
    query["year"] = ""
    assert client.get(url, params=query).status_code == 200
    query["year"] = "2025/26"
    unavailable = client.get(url, params=query)
    assert unavailable.status_code == 410
    assert "does not record reporting years" in unavailable.json()["detail"]


def test_stale_scoped_quarantine_blocks_search_map_and_shared_findings(index):
    client, db = index
    hit = client.post("/api/search", json={"query": "", "borough": "Southwark"}).json()["results"][0]
    url, query = link(hit)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE lpas SET needs_human_review = 1, quarantined_funding_streams_json = ? WHERE lpa_code = ?", (json.dumps(["Borough_CIL"]), hit["lpa_code"]))
    assert client.post("/api/search", json={"query": "cycling", "borough": "Southwark"}).json()["abstained"]
    assert client.get(url, params=query).status_code == 410
    assert not any(row["lpa_code"] == hit["lpa_code"] for row in client.get("/api/map?include_unverified=true").json()["records"])
    summary = next(row for row in client.get("/api/boroughs").json()["boroughs"] if row["lpa_code"] == hit["lpa_code"])
    assert summary["indexed_transport_pots"] == 0 and summary["indexed_unspent_transport_gbp"] is None
