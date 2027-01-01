"""API regression, adversarial borough isolation, quarantine & UI contract tests."""

from __future__ import annotations

import copy
import json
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


@pytest.fixture
def status_client(tmp_path: Path) -> TestClient:
    """Exercise status-specific drafts with synthetic pots, independent of live quarantine."""
    record = json.loads((REPO_ROOT / "sample_data" / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    template = record["transport_and_active_travel_pots"][0]
    pots = []
    for status, label in (
        ("spent_in_year", "Example spent project"),
        ("secured_not_received", "Example secured project"),
    ):
        pot = copy.deepcopy(template)
        pot.update(status=status, site_address=label, description=label)
        pot["citation"]["verbatim_row_label"] = label
        pots.append(pot)
    record["transport_and_active_travel_pots"] = pots
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    tmp_db = tmp_path / "status.db"
    build_index(
        parsed_dir, REPO_ROOT / "config" / "london_lpas.csv",
        REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json", tmp_db,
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


def test_quarantine_abstention_croydon_opdc_and_city(client: TestClient) -> None:
    """#81 / #139: Quarantined LPAs abstain explicitly with reconciliation flags."""
    for borough, expected_code in (
        ("Croydon", "E09000008"), ("MDC-OPDC", "MDC-OPDC"), ("City of London", "E09000001")
    ):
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


def test_synthetic_host_and_unverified_opdc_status_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status filters exclude OPDC candidates; fund attribution still needs reconciliation."""
    record = json.loads((REPO_ROOT / "parsed" / "MDC-OPDC.json").read_text(encoding="utf-8"))
    assert record["reconciliation_checks"]["needs_human_review"] is True
    refs = {"SSP 2530", "SSP 2514", "SSP 2510"}
    overlap = [pot for pot in record["transport_and_active_travel_pots"]
               if "fund holder and possible overlap not reconciled" in pot["description"]]
    assert {pot["planning_ref"] for pot in overlap} == refs
    assert all(pot["status"] == "unverified" for pot in overlap)
    record["reconciliation_checks"]["needs_human_review"] = False
    # This deliberately duplicated host row tests filtering, not real fund attribution.
    host = copy.deepcopy(record)
    host["lpa_code"] = "E09000009"
    host["lpa_name"] = "Ealing"
    host["transport_and_active_travel_pots"] = [copy.deepcopy(overlap[0])]
    host["transport_and_active_travel_pots"][0]["status"] = "allocated_unspent"
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    (parsed_dir / "MDC-OPDC.json").write_text(json.dumps(record), encoding="utf-8")
    (parsed_dir / "E09000009.json").write_text(json.dumps(host), encoding="utf-8")
    db_path = tmp_path / "index.db"
    build_index(parsed_dir, REPO_ROOT / "config" / "london_lpas.csv",
                REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json", db_path)
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    with TestClient(api_main.app) as client:
        boroughs = client.get("/api/boroughs").json()["boroughs"]
        opdc = next(b for b in boroughs if b["lpa_code"] == "MDC-OPDC")
        ealing = next(b for b in boroughs if b["lpa_code"] == "E09000009")
        assert opdc["quarantined"] is False
        assert opdc["indexed_unspent_transport_gbp"] == 0
        assert ealing["indexed_unspent_transport_gbp"] == overlap[0]["amount_gbp"]
        search = client.post("/api/search", json={"query": "North Acton Station Contribution", "top_k": 25}).json()
        assert any(result["lpa_code"] == "MDC-OPDC" and result["status"] == "secured_not_received"
                   for result in search["results"])
        assert all(result["status"] != "unverified" for result in search["results"])
        review = client.post("/api/search", json={"query": "OPDC North Acton Park Royal Victoria Road",
                                                   "borough": "OPDC", "status": "unverified", "top_k": 25}).json()
        assert {result["planning_ref"] for result in review["results"]} == refs


def test_councillor_question_draft_spent_secured_and_distance_rounding(status_client: TestClient) -> None:
    """#82 / #140: Spent/secured pots must not ask Cabinet to allocate; distances round consistently."""
    spent = status_client.post(
        "/api/search",
        json={"query": "Example spent project", "borough": "City of London", "status": "spent_in_year"},
    ).json()
    assert len(spent["results"]) >= 1
    assert all(r["status"] == "spent_in_year" for r in spent["results"])
    spent_draft = spent["councillor_question_draft"]
    assert "commit to allocating these funds" not in spent_draft
    assert "spent in 2025/26" in spent_draft

    secured = status_client.post(
        "/api/search",
        json={"query": "Example secured project", "borough": "City of London", "status": "secured_not_received"},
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
