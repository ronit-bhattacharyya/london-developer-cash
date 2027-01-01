"""API regression, adversarial borough isolation, quarantine & UI contract tests."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> TestClient:
    """Build an isolated SQLite index in a temp dir so data/lcc_search.db is never mutated."""
    tmp_db = tmp_path_factory.mktemp("lcc_api_test") / "lcc_search.test.db"
    build_index(
        parsed_dir=REPO_ROOT / "parsed",
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=tmp_db,
    )
    orig_db_path = api_main.DB_PATH
    api_main.DB_PATH = tmp_db
    try:
        yield TestClient(api_main.app)
    finally:
        api_main.DB_PATH = orig_db_path


def test_standalone_ui_and_security_headers(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "LCC Borough Developer Cash Search" in resp.text
    assert "/favicon.ico" in resp.text
    assert "h.quarantined_lpas" in resp.text
    assert "run.run_at_utc" in resp.text
    assert "run.parsed_source" in resp.text
    assert "diff.new_pots_count" in resp.text
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert resp.headers.get("permissions-policy") is not None


def test_favicon(client: TestClient) -> None:
    resp = client.get("/favicon.ico")
    assert resp.status_code == 200
    assert "image/svg+xml" in resp.headers.get("content-type", "")
    assert resp.headers.get("cache-control") == "public, max-age=86400"


def test_health(client: TestClient) -> None:
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    data = resp.json()
    assert data["status"] == "ok"
    assert data["pots_indexed"] > 0
    assert data["skipped_mcil"] == 0
    assert "quarantined_lpas" in data
    assert data["quarantined_lpas"] >= 2


def test_boroughs_scorecard_and_reconciliation_flags(client: TestClient) -> None:
    resp = client.get("/api/boroughs")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    data = resp.json()
    assert data["count"] == 35
    assert len(data["boroughs"]) == 35

    by_code = {b["lpa_code"]: b for b in data["boroughs"]}
    for b in data["boroughs"]:
        assert isinstance(b.get("reconciliation_flags"), list)
        assert isinstance(b.get("quarantined"), bool)

    # #81 / #139: Croydon & OPDC must expose quarantine status, flags, and caveat
    for q_code in ("E09000008", "MDC-OPDC"):
        qb = by_code[q_code]
        assert qb["quarantined"] is True
        assert qb["needs_human_review"] == 1
        assert len(qb["reconciliation_flags"]) >= 1
        assert "Quarantined" in qb.get("quarantine_caveat", "")
        assert qb["indexed_unspent_transport_gbp"] == 0.0


def test_map_endpoint(client: TestClient) -> None:
    resp = client.get("/api/map")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    data = resp.json()
    assert data["counts"]["hotspots"] == 10
    assert data["counts"]["geocoded_pots"] > 0
    for pot in data["pots"]:
        assert pot["status"] != "unverified"
        assert pot["lpa_code"] not in {"E09000002", "E09000004", "E09000008", "E09000013", "E09000021", "MDC-OPDC"}
        cit = pot["citation"]
        assert cit["source_url"]
        assert cit["page_number"] not in (None, "")
        assert cit["verbatim_row_label"]


def test_search_southwark_and_councillor_draft(client: TestClient) -> None:
    resp = client.post(
        "/api/search",
        json={"query": "Mandela Way cycle infrastructure Old Kent Road S106", "borough": "Southwark"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["abstained"] is False
    assert data["results"][0]["pot_id"] == "E09000028-POT-001"
    cit = data["results"][0]["citation"]
    assert cit["source_url"] and cit["page_number"] not in (None, "") and cit["verbatim_row_label"]
    draft = data.get("councillor_question_draft", "")
    assert draft and "at None" not in draft
    assert "commit to allocating these funds" in draft


def test_search_abstention_missing_lpas(client: TestClient) -> None:
    for borough in ("Ealing", "Camden"):
        resp = client.post(
            "/api/search",
            json={"query": f"unspent cycling S106 and CIL in {borough}", "borough": borough},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["abstained"] is True
        assert data["results"] == []


def test_adversarial_borough_isolation_opdc_lldc_and_unknown(client: TestClient) -> None:
    """#36 / #138: MDC acronyms and invalid borough filters must NEVER leak cross-borough pots."""
    opdc = client.post("/api/search", json={"query": "cycling S106", "borough": "OPDC"}).json()
    assert opdc["lpa_code"] == "MDC-OPDC"
    assert opdc["abstained"] is True
    assert opdc["quarantined"] is True
    assert opdc["results"] == []

    lldc = client.post("/api/search", json={"query": "cycling S106", "borough": "LLDC"}).json()
    assert lldc["lpa_code"] == "MDC-LLDC"
    assert lldc["compliance_status"] == "legacy_transition"
    assert lldc["results"] == []

    city = client.post("/api/search", json={"query": "New Bridge Street cycling", "borough": "city"}).json()
    assert city["lpa_code"] == "E09000001"
    assert all(r["lpa_code"] == "E09000001" for r in city["results"])

    rbg = client.post("/api/search", json={"query": "Greenwich Neighbourhood Growth Fund", "borough": "RBG"}).json()
    assert rbg["lpa_code"] == "E09000011"
    assert all(r["lpa_code"] == "E09000011" for r in rbg["results"])

    unknown = client.post("/api/search", json={"query": "cycling S106", "borough": "NonExistentBorough"}).json()
    assert unknown["borough_unresolved"] is True
    assert unknown["lpa_code"] is None
    assert unknown["results"] == []


def test_quarantine_abstention_croydon_and_opdc(client: TestClient) -> None:
    """#81 / #139: Quarantined LPAs abstain explicitly with reconciliation flags."""
    for borough, expected_code in (("Croydon", "E09000008"), ("MDC-OPDC", "MDC-OPDC")):
        resp = client.post("/api/search", json={"query": "unspent S106 transport", "borough": borough})
        assert resp.status_code == 200
        body = resp.json()
        assert body["lpa_code"] == expected_code
        assert body["abstained"] is True
        assert body["quarantined"] is True
        assert body["results"] == []
        assert len(body.get("reconciliation_flags") or []) >= 1
        assert "quarantined" in body["message"].lower()


def test_ambiguous_borough_filter_fails_closed(client: TestClient) -> None:
    resp = client.post("/api/search", json={"query": "cycling S106", "borough": "ham"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["borough_unresolved"] is True
    assert body["results"] == []


def test_unverified_pots_are_hidden_by_default_and_labeled_when_requested(client: TestClient) -> None:
    default = client.post(
        "/api/search",
        json={"query": "Transport Greenwich Peninsula", "borough": "Greenwich"},
    ).json()
    assert all(result["status"] != "unverified" for result in default["results"])

    unscoped = client.post("/api/search", json={"query": "unspent cycling S106"}).json()
    assert not any(result["lpa_code"] in {"E09000002", "E09000004", "E09000008", "E09000013", "E09000021", "MDC-OPDC"} for result in unscoped["results"])

    explicit = client.post(
        "/api/search",
        json={"query": "Transport Greenwich Peninsula", "borough": "Greenwich", "status": "unverified"},
    ).json()
    assert explicit["results"]
    assert all(result.get("data_quality_caveat") for result in explicit["results"])


def test_councillor_question_draft_spent_secured_and_distance_rounding(client: TestClient) -> None:
    """#82 / #140: Spent/secured pots must not ask Cabinet to allocate; distances round consistently."""
    spent = client.post(
        "/api/search",
        json={"query": "Aldgate Square highways CIL", "borough": "City of London", "status": "spent_in_year"},
    ).json()
    assert len(spent["results"]) >= 1
    assert all(r["status"] == "spent_in_year" for r in spent["results"])
    spent_draft = spent["councillor_question_draft"]
    assert "commit to allocating these funds" not in spent_draft
    assert "spent in 2025/26" in spent_draft

    secured = client.post(
        "/api/search",
        json={"query": "Fleet Street cycle parking S106", "borough": "City of London", "status": "secured_not_received"},
    ).json()
    assert len(secured["results"]) >= 1
    secured_draft = secured["councillor_question_draft"]
    assert "commit to allocating these funds" not in secured_draft
    assert "not yet received" in secured_draft

    # Verify preference for unspent hit over higher-ranked spent hit + 306.6m -> 307m rounding
    mixed_hits = [
        {
            "lpa_name": "Wandsworth",
            "funding_stream": "Borough_CIL",
            "status": "spent_in_year",
            "amount_gbp": 999999.0,
            "site_address": "Burntwood Lane",
            "ward": None,
            "clawback_expiry_date": None,
            "nearest_hotspot": None,
            "citation": {"page_number": "9", "verbatim_row_label": "Burntwood Lane Corridor"},
        },
        {
            "lpa_name": "Wandsworth",
            "funding_stream": "Borough_CIL",
            "status": "allocated_unspent",
            "amount_gbp": 43000.0,
            "site_address": "Totterdown Street, Tooting",
            "ward": "Tooting Broadway",
            "clawback_expiry_date": None,
            "nearest_hotspot": {"id": "HS-04", "name": "Upper Tooting Rd / Ansell Rd", "distance_m": 306.6},
            "citation": {"page_number": "5", "verbatim_row_label": "Totterdown Street pedestrianisation"},
        },
    ]
    draft = api_main.build_councillor_question_draft(mixed_hits)
    assert draft is not None
    assert "Totterdown Street" in draft
    assert "307m" in draft
    assert "306m" not in draft
    assert "commit to allocating these funds" in draft


def test_foi_endpoint_and_404(client: TestClient) -> None:
    ok = client.get("/api/boroughs/E09000009/foi")
    assert ok.status_code == 200
    data = ok.json()
    assert data["lpa_code"] == "E09000009"
    assert "Regulation 121A" in data["foi_draft"]
    assert "Ealing" in data["foi_draft"]

    # Acronym resolution works on FOI endpoint too
    opdc_foi = client.get("/api/boroughs/OPDC/foi")
    assert opdc_foi.status_code == 200
    assert opdc_foi.json()["lpa_code"] == "MDC-OPDC"

    missing = client.get("/api/boroughs/INVALID/foi")
    assert missing.status_code == 404


def test_changes_endpoint_matches_ui_keys(client: TestClient) -> None:
    resp = client.get("/api/changes")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    runs = resp.json()["runs"]
    assert isinstance(runs, list)
    if runs:
        top = runs[0]
        assert "run_at_utc" in top
        assert "parsed_source" in top
        assert "gates_passed" in top
        assert "diff" in top
        assert "new_pots_count" in top["diff"]


def test_request_engines_are_closed_on_success_and_error(client, monkeypatch):
    real_get_engine = api_main._get_engine
    created = []
    def tracked_engine():
        engine = real_get_engine()
        assert engine.conn.in_transaction
        closed = []
        real_close = engine.close
        def close():
            closed.append(True)
            real_close()
        engine.close = close
        created.append(closed)
        return engine
    monkeypatch.setattr(api_main, "_get_engine", tracked_engine)
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/boroughs").status_code == 200
    assert client.get("/api/map").status_code == 200
    assert client.post("/api/search", json={"query": "cycling", "borough": "Southwark"}).status_code == 200
    assert client.get("/api/boroughs/UNKNOWN/foi").status_code == 404
    assert len(created) == 5 and all(row == [True] for row in created)


def test_uninitialized_index_returns_503(tmp_path, monkeypatch):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    monkeypatch.setattr(api_main, "DB_PATH", db)
    response = TestClient(api_main.app).get("/api/health")
    assert response.status_code == 503 and "not yet initialized" in response.json()["detail"]


def test_failed_change_feed_entry_exposes_nullable_compatibility_counts(tmp_path, monkeypatch):
    import scripts.daily_sync as sync
    path = tmp_path / "data" / "daily_changelog.json"
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    def fail_refresh():
        raise RuntimeError("simulated refresh failure")
    monkeypatch.setattr(sync, "_run_daily_refresh", fail_refresh)
    assert sync.main_recording_failures() == 1
    monkeypatch.setattr(api_main, "CHANGELOG_PATH", path)
    runs = TestClient(api_main.app).get("/api/changes").json()["runs"]
    assert runs[0]["outcome"] == "failed"
    assert runs[0]["diff"]["new_pots_count"] is None
    assert runs[0]["diff"]["removed_pots_count"] is None
    assert runs[0]["diff"]["events"] == []
    assert json.loads(path.read_text(encoding="utf-8"))[0]["diff"]["new_pot_ids"] == []


@pytest.mark.parametrize("bad_metadata", [False, True])
def test_partial_index_or_bad_metadata_returns_503(tmp_path, monkeypatch, bad_metadata):
    db = tmp_path / "partial.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('idf_json', ?)", ("not-json" if bad_metadata else "{}",))
    conn.commit()
    conn.close()
    monkeypatch.setattr(api_main, "DB_PATH", db)
    response = TestClient(api_main.app).get("/api/health")
    assert response.status_code == 503


def test_index_with_non_numeric_scoring_metadata_returns_503(tmp_path, monkeypatch):
    db = tmp_path / "bad-idf.db"
    conn = sqlite3.connect(db)
    conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                       "CREATE TABLE lpas (lpa_code TEXT); CREATE TABLE pots (pot_id TEXT);"
                       "CREATE TABLE hotspots (id TEXT); CREATE TABLE pots_fts (value TEXT);")
    conn.execute("INSERT INTO meta VALUES ('idf_json', ?)", ('{"cycling": "invalid"}',))
    conn.commit()
    conn.close()
    monkeypatch.setattr(api_main, "DB_PATH", db)
    assert TestClient(api_main.app).get("/api/health").status_code == 503


@pytest.mark.parametrize("defect", ["missing_column", "non_fts", "missing_idf", "null_idf"])
def test_named_but_invalid_index_returns_503(tmp_path, monkeypatch, defect):
    db = tmp_path / "invalid.db"
    build_index(REPO_ROOT / "sample_data/parsed", REPO_ROOT / "config/london_lpas.csv",
                REPO_ROOT / "config/lcc_danger_hotspots_2026.json", db)
    conn = sqlite3.connect(db)
    try:
        if defect == "missing_column":
            conn.execute("ALTER TABLE pots DROP COLUMN description")
        elif defect == "non_fts":
            conn.execute("DROP TABLE pots_fts")
            conn.execute("CREATE TABLE pots_fts (pot_id TEXT, lpa_code TEXT, lpa_name TEXT, ward TEXT, site_address TEXT, postcode TEXT, category TEXT, funding_stream TEXT, nearest_hotspot_name TEXT, description TEXT, verbatim_row_label TEXT)")
        elif defect == "missing_idf":
            conn.execute("DELETE FROM meta WHERE key='idf_json'")
        else:
            conn.execute("ALTER TABLE meta RENAME TO old_meta")
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta SELECT key, value FROM old_meta")
            conn.execute("UPDATE meta SET value=NULL WHERE key='idf_json'")
            conn.execute("DROP TABLE old_meta")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(api_main, "DB_PATH", db)
    assert TestClient(api_main.app).get("/api/health").status_code == 503


def test_bundled_legacy_index_without_optional_flags_remains_usable(tmp_path, monkeypatch):
    bundled = REPO_ROOT / "data/lcc_search.db"
    db = tmp_path / "bundled.db"
    shutil.copyfile(bundled, db)
    monkeypatch.setattr(api_main, "DB_PATH", db)
    client = TestClient(api_main.app)
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/map").status_code == 200
