"""API regression, adversarial borough isolation, quarantine & UI contract tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import LCCRetrievalEngine, build_index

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
    assert "London IFS Tracker" in resp.text
    assert "londonifs.org.uk" in resp.text
    assert "Reg 121A" in resp.text
    assert 'href="https://www.met.police.uk/"' in resp.text
    assert "Not an incident-reporting tool" in resp.text
    assert "Compare boroughs" in resp.text
    assert "independently verified streams remain searchable" in resp.text
    assert "does not independently verify every differently labelled pass-through" in resp.text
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


def test_borough_only_browsing_is_scoped_and_preserves_abstention(client: TestClient) -> None:
    response = client.post("/api/search", json={"query": "", "borough": "Southwark", "top_k": 25})
    assert response.status_code == 200
    body = response.json()
    assert body["results"]
    assert all(hit["lpa_name"] == "Southwark" and hit["status"] != "unverified" for hit in body["results"])
    assert all(hit["citation"]["source_url"] and hit["citation"]["page_number"] for hit in body["results"])
    filtered = client.post("/api/search", json={"query": " ", "borough": "Southwark", "funding_stream": "S106"}).json()
    assert all(hit["funding_stream"] == "S106" for hit in filtered["results"])
    for borough in ("Ealing", "Croydon", "not a borough"):
        result = client.post("/api/search", json={"query": "", "borough": borough}).json()
        assert result["results"] == []
        assert result.get("abstained") or result.get("borough_unresolved")
    assert client.post("/api/search", json={"query": " "}).status_code == 422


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
    assert by_code["E09000002"]["unspent_borough_cil_gbp"] is None
    assert by_code["E09000002"]["quarantined_funding_streams"] == []
    assert by_code["E09000002"]["unspent_borough_cil_withheld"] is True
    assert by_code["E09000007"]["indexed_unspent_transport_gbp"] is None
    assert by_code["E09000007"]["indexed_unspent_transport_not_reported"] is True

    # #81 / #139: Croydon & OPDC must expose quarantine status, flags, and caveat
    for q_code in ("E09000008", "MDC-OPDC"):
        qb = by_code[q_code]
        assert qb["quarantined"] is True
        assert qb["needs_human_review"] == 1
        assert len(qb["reconciliation_flags"]) >= 1
        assert "Quarantined" in qb.get("quarantine_caveat", "")
        assert qb["indexed_unspent_transport_gbp"] is None


def test_coverage_register_and_quarantined_search_exclusion(client: TestClient) -> None:
    coverage = client.get("/api/boroughs").json()
    rows = {row["lpa_code"]: row for row in coverage["boroughs"]}
    assert len(rows) == 35
    assert {"E09000008", "MDC-OPDC"} <= {code for code, row in rows.items() if row["needs_human_review"]}
    assert all(rows[code]["indexed_transport_pots"] == 0 for code in ("E09000008", "MDC-OPDC"))
    assert sum(row["indexed_transport_pots"] for row in rows.values()) == client.get("/api/health").json()["pots_indexed"]
    for code in ("E09000008", "MDC-OPDC"):
        search = client.post(
            "/api/search",
            json={"query": "cycling transport", "borough": rows[code]["lpa_name"]},
        ).json()
        assert search["lpa_code"] == code
        assert search["results"] == []


def test_map_endpoint(client: TestClient) -> None:
    resp = client.get("/api/map")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    data = resp.json()
    assert data["counts"]["hotspots"] == 10
    assert data["counts"]["geocoded_pots"] > 0
    for pot in data["pots"]:
        assert pot["status"] != "unverified"
        assert pot["lpa_code"] not in {"E09000002", "E09000004", "E09000008", "E09000013", "MDC-OPDC"}
        assert not (pot["lpa_code"] == "E09000021" and pot["funding_stream"] in {"Borough_CIL", "Neighbourhood_CIL"})
        cit = pot["citation"]
        assert cit["source_url"]
        assert cit["page_number"] not in (None, "")
        assert cit["verbatim_row_label"]
    assert data["withheld_funding_streams_by_lpa"]["E09000021"] == ["Borough_CIL", "Neighbourhood_CIL"]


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
    draft = data["results"][0].get("councillor_question_draft", "")
    assert draft and "at None" not in draft
    assert "When is delivery planned" in draft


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
    assert lldc["abstained"] is True
    assert lldc["foi_recommended"] is True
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


def test_stream_scoped_quarantine_preserves_only_independently_verified_s106(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    scoped = json.loads((REPO_ROOT / "parsed" / "E09000021.json").read_text(encoding="utf-8"))
    assert scoped["reconciliation_checks"]["quarantined_funding_streams"] == ["Borough_CIL", "Neighbourhood_CIL"]
    (parsed_dir / "E09000021.json").write_text(json.dumps(scoped), encoding="utf-8")
    db_path = tmp_path / "stream_scoped.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    client = TestClient(api_main.app)

    s106 = client.post(
        "/api/search",
        json={"query": "Canbury Park Road Contraflow Cycle Path", "borough": "Kingston upon Thames", "funding_stream": "S106"},
    ).json()
    assert s106["lpa_code"] == "E09000021"
    assert s106["abstained"] is False
    assert s106["results"]
    assert s106["results"][0]["pot_id"] == "E09000021-POT-001"

    london_wide = client.post("/api/search", json={"query": "Canbury Park Road Contraflow Cycle Path S106"}).json()
    assert london_wide["abstained"] is False
    assert "E09000021-POT-001" in {result["pot_id"] for result in london_wide["results"]}
    assert london_wide["withheld_funding_streams_by_lpa"]["E09000021"] == ["Borough_CIL", "Neighbourhood_CIL"]

    cil = client.post(
        "/api/search",
        json={
            "query": "unspent CIL cycling",
            "borough": "Kingston upon Thames",
            "funding_stream": "Borough_CIL",
        },
    ).json()
    assert cil["abstained"] is True
    assert cil["quarantined"] is True


def test_reported_allocation_is_retrievable_but_not_called_unspent(client: TestClient) -> None:
    reported = client.post(
        "/api/search",
        json={"query": "Wandsworth Bridge Cycleways funding", "borough": "Wandsworth"},
    ).json()
    by_id = {result["pot_id"]: result for result in reported["results"]}
    assert "E09000032-POT-002" in by_id
    assert by_id["E09000032-POT-002"]["status"] == "allocation_reported"
    draft = api_main.build_councillor_question_draft(by_id["E09000032-POT-002"])
    assert draft is not None
    assert "does not state whether it remained unspent" in draft
    assert "year end" in by_id["E09000032-POT-002"]["data_quality_caveat"]

    unspent = client.post(
        "/api/search",
        json={"query": "unspent Wandsworth Bridge Cycleways", "borough": "Wandsworth"},
    ).json()
    assert "E09000032-POT-002" not in {result["pot_id"] for result in unspent["results"]}
    still_to_spend = client.post(
        "/api/search",
        json={"query": "Wandsworth Bridge Cycleways funding still to spend", "borough": "Wandsworth"},
    ).json()
    assert "E09000032-POT-002" not in {result["pot_id"] for result in still_to_spend["results"]}
    money_left = client.post(
        "/api/search",
        json={"query": "How much money is left for Wandsworth Bridge Cycleways?", "borough": "Wandsworth"},
    ).json()
    assert "E09000032-POT-002" not in {result["pot_id"] for result in money_left["results"]}

    for phrase, pot_id in (
        ("unspent Wandsworth Bridge Cycleways", "E09000032-POT-002"),
        ("unspent Totterdown Street pedestrianisation", "E09000032-POT-006"),
    ):
        explicitly_reported = client.post(
            "/api/search",
            json={"query": phrase, "borough": "Wandsworth", "status": "allocation_reported"},
        ).json()
        assert pot_id not in {result["pot_id"] for result in explicitly_reported["results"]}


def test_ambiguous_borough_filter_fails_closed(client: TestClient) -> None:
    resp = client.post("/api/search", json={"query": "cycling S106", "borough": "ham"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["borough_unresolved"] is True
    assert body["results"] == []


def test_same_planning_reference_is_ambiguous_for_london_wide_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    refs = {"E09000001": "23/00002/FUL", "E09000002": "22/00001/FUL", "E09000004": "22-00001-FUL"}
    for code, planning_ref in refs.items():
        record = json.loads((REPO_ROOT / "parsed" / f"{code}.json").read_text(encoding="utf-8"))
        record["reconciliation_checks"].update({"needs_human_review": False, "quarantined_funding_streams": []})
        pot = dict(record["transport_and_active_travel_pots"][0])
        pot["planning_ref"] = planning_ref
        record["transport_and_active_travel_pots"] = [pot]
        (parsed_dir / f"{code}.json").write_text(json.dumps(record), encoding="utf-8")

    db_path = tmp_path / "ambiguous_refs.db"
    result = build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    assert result["lpas_total"] == 35
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    search = TestClient(api_main.app).post(
        "/api/search", json={"query": "23/00002/FUL then 22/00001/FUL"}
    ).json()
    assert search["abstained"] is True
    assert search["ambiguous_planning_reference"] == "22/00001/FUL"
    assert search["ambiguous_planning_references"] == ["22/00001/FUL"]
    assert set(search["matching_lpa_codes"]) == {"E09000002", "E09000004"}
    assert search["results"] == []


def test_existing_index_gets_quarantine_column_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "existing_index.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE lpas (lpa_code TEXT PRIMARY KEY, needs_human_review INTEGER NOT NULL DEFAULT 0)")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO lpas (lpa_code) VALUES ('E09000001')")
    conn.execute("INSERT INTO meta (key, value) VALUES ('idf_json', '{}')")
    conn.commit()
    conn.close()

    engine = LCCRetrievalEngine(db_path)
    try:
        columns = {row[1] for row in engine.conn.execute("PRAGMA table_info(lpas)").fetchall()}
        row = engine.conn.execute("SELECT quarantined_funding_streams_json FROM lpas").fetchone()
        assert "quarantined_funding_streams_json" in columns
        assert row[0] == "[]"
    finally:
        engine.close()

    second_engine = LCCRetrievalEngine(db_path)
    try:
        assert second_engine.conn.execute("SELECT quarantined_funding_streams_json FROM lpas").fetchone()[0] == "[]"
    finally:
        second_engine.close()


def test_scorecard_quarantine_is_funding_stream_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    scoped = json.loads((REPO_ROOT / "parsed" / "E09000021.json").read_text(encoding="utf-8"))
    scoped["reconciliation_checks"].update(
        {"needs_human_review": True, "quarantined_funding_streams": ["S106"], "flags": []}
    )
    scoped["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 12345.0
    scoped["s106_schedule_2_para_3"].setdefault("para_3i_total_retained_end_of_year", {})["amount_gbp"] = 67890.0
    (parsed_dir / "E09000021.json").write_text(json.dumps(scoped), encoding="utf-8")

    global_record = json.loads((REPO_ROOT / "parsed" / "E09000004.json").read_text(encoding="utf-8"))
    global_record["reconciliation_checks"].update(
        {"needs_human_review": True, "quarantined_funding_streams": [], "flags": []}
    )
    global_record["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 23456.0
    global_record["s106_schedule_2_para_3"].setdefault("para_3i_total_retained_end_of_year", {})["amount_gbp"] = 78901.0
    (parsed_dir / "E09000004.json").write_text(json.dumps(global_record), encoding="utf-8")

    flag_only = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    flag_only["reconciliation_checks"].update(
        {
            "needs_human_review": False,
            "quarantined_funding_streams": [],
            "flags": ["UNVERIFIED_HEADLINE_SCALAR_WITHHELD: total_unspent_borough_cil_gbp has no field-level source citation"],
        }
    )
    flag_only["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 34567.0
    (parsed_dir / "E09000001.json").write_text(json.dumps(flag_only), encoding="utf-8")

    db_path = tmp_path / "scorecard.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    rows = {row["lpa_code"]: row for row in api_main.list_boroughs()["boroughs"]}

    assert rows["E09000021"]["unspent_borough_cil_gbp"] == 12345.0
    assert rows["E09000021"]["unspent_borough_cil_withheld"] is False
    assert rows["E09000021"]["retained_s106_gbp"] is None
    assert rows["E09000021"]["retained_s106_withheld"] is True
    assert rows["E09000021"]["retained_s106_not_reported"] is False
    assert rows["E09000004"]["unspent_borough_cil_gbp"] is None
    assert rows["E09000004"]["unspent_borough_cil_withheld"] is True
    assert rows["E09000004"]["retained_s106_gbp"] is None
    assert rows["E09000004"]["retained_s106_withheld"] is True
    assert rows["E09000001"]["unspent_borough_cil_gbp"] is None
    assert rows["E09000001"]["unspent_borough_cil_withheld"] is True
    assert rows["E09000021"]["retained_s106_gbp"] is None
    assert rows["E09000021"]["retained_s106_withheld"] is True


def test_unverified_pots_are_hidden_by_default_and_labeled_when_requested(client: TestClient) -> None:
    default = client.post(
        "/api/search",
        json={"query": "Transport Greenwich Peninsula", "borough": "Greenwich"},
    ).json()
    assert all(result["status"] != "unverified" for result in default["results"])

    unscoped = client.post("/api/search", json={"query": "unspent cycling S106"}).json()
    withheld = unscoped["withheld_funding_streams_by_lpa"]
    for result in unscoped["results"]:
        streams = withheld.get(result["lpa_code"], [])
        assert "ALL_FUNDING_STREAMS" not in streams
        assert result["funding_stream"] not in streams

    explicit = client.post(
        "/api/search",
        json={"query": "Transport Greenwich Peninsula", "borough": "Greenwich", "status": "unverified"},
    ).json()
    assert explicit["results"]
    assert all(result.get("data_quality_caveat") for result in explicit["results"])


def test_councillor_question_draft_spent_and_secured(client: TestClient) -> None:
    """Spent and secured records ask about delivery and collection respectively."""
    spent = client.post(
        "/api/search",
        json={"query": "Aldgate Square highways CIL", "borough": "City of London", "status": "spent_in_year"},
    ).json()
    assert len(spent["results"]) >= 1
    assert all(r["status"] == "spent_in_year" for r in spent["results"])
    spent_draft = spent["results"][0]["councillor_question_draft"]
    assert "commit to allocating these funds" not in spent_draft
    assert "for 2025/26" in spent_draft
    assert "reported as spent" in spent_draft
    assert "What was delivered" in spent_draft

    secured = client.post(
        "/api/search",
        json={"query": "Fleet Street cycle parking S106", "borough": "City of London", "status": "secured_not_received"},
    ).json()
    assert len(secured["results"]) >= 1
    secured_draft = secured["results"][0]["councillor_question_draft"]
    assert "commit to allocating these funds" not in secured_draft
    assert "not yet received" in secured_draft
    assert "collect this contribution" in secured_draft


@pytest.mark.parametrize(
    ("status", "reported", "question"),
    [
        ("allocated_unspent", "allocated but unspent", "When is delivery planned"),
        ("unallocated", "reported as unallocated", "What uses, if any, are eligible"),
        ("spent_in_year", "reported as spent", "What was delivered"),
        ("secured_not_received", "secured but not yet received", "collect this contribution"),
        ("allocation_reported", "does not state whether it remained unspent", "current status"),
        ("unverified", "remaining balance have not been verified", "reconcile any remaining balance"),
    ],
)
def test_councillor_question_uses_record_status_and_evidence(status: str, reported: str, question: str) -> None:
    record = {
        "lpa_name": "Wandsworth", "reporting_year": "2022/23", "funding_stream": "Borough_CIL",
        "status": status, "amount_gbp": 43000.50, "site_address": "Wandsworth Bridge",
        "citation": {"source_url": "https://council.example/statement.pdf", "page_number": "5", "verbatim_row_label": "Bridge works"},
    }
    draft = api_main.build_councillor_question_draft(record)
    assert draft is not None
    for text in ("Wandsworth", "2022/23", "£43,000.50", "Wandsworth Bridge", "https://council.example/statement.pdf", "page 5", "row: Bridge works", reported, question):
        assert text in draft
    for unsupported in ("currently unallocated", "currently allocated", "March", "LTN 1/20", "2025/26"):
        assert unsupported not in draft
    if status == "allocated_unspent":
        assert "does the commitment remain" in draft
        assert "commit to allocating" not in draft


def test_councillor_question_handles_missing_amount_and_citation() -> None:
    record = {
        "lpa_name": "Wandsworth", "status": "allocation_reported", "amount_gbp": None,
        "citation": {"source_url": "https://council.example/statement.pdf", "page_number": "8", "verbatim_row_label": "Bridge works"},
    }
    draft = api_main.build_councillor_question_draft(record)
    assert draft is not None and "£" not in draft and "2025/26" not in draft
    assert "does not state whether it remained unspent" in draft
    record["citation"]["source_url"] = ""
    assert api_main.build_councillor_question_draft(record) is None


def test_each_search_result_has_its_own_councillor_question(client: TestClient) -> None:
    data = client.post("/api/search", json={"query": "cycling", "borough": "Southwark", "top_k": 10}).json()
    assert len(data["results"]) >= 2
    first, second = data["results"][:2]
    assert first["councillor_question_draft"] != second["councillor_question_draft"]
    for result in (first, second):
        draft = result["councillor_question_draft"]
        citation = result["citation"]
        assert result["lpa_name"] in draft
        assert result["reporting_year"] in draft
        assert (result["site_address"] or result["ward"] or citation["verbatim_row_label"]) in draft
        assert citation["source_url"] in draft
        assert f"page {citation['page_number']}" in draft
        assert citation["verbatim_row_label"] in draft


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
