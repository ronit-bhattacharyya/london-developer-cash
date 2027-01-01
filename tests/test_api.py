"""API regression, adversarial borough isolation, quarantine & UI contract tests."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import (
    LCCRetrievalEngine,
    _borough_cil_headline_citation_complete,
    _retained_s106_citation_complete,
    build_index,
)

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
    assert "<code>londonifs.org.uk</code>" in resp.text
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


def test_independent_release_registry_allows_only_pinned_kingston_s106_pots(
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
    assert "E09000021-POT-001" in {result["pot_id"] for result in s106["results"]}
    assert all(result["pot_id"] in {"E09000021-POT-001", "E09000021-POT-002", "E09000021-POT-003"} for result in s106["results"])
    scorecard = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000021")
    assert scorecard["retained_s106_gbp"] is None
    assert scorecard["retained_s106_withheld"] is True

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

    unverified = json.loads(json.dumps(scoped))
    unverified["reconciliation_checks"].pop("verified_funding_streams", None)
    unverified_dir = tmp_path / "unverified_parsed"
    unverified_dir.mkdir()
    (unverified_dir / "E09000021.json").write_text(json.dumps(unverified), encoding="utf-8")
    unverified_db = tmp_path / "unverified_streams.db"
    build_index(
        parsed_dir=unverified_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=unverified_db,
    )
    monkeypatch.setattr(api_main, "DB_PATH", unverified_db)
    unverified_search = TestClient(api_main.app).post(
        "/api/search",
        json={"query": "Canbury Park Road Contraflow Cycle Path", "borough": "Kingston upon Thames", "funding_stream": "S106"},
    ).json()
    assert "E09000021-POT-001" in {result["pot_id"] for result in unverified_search["results"]}
    go_cycle = TestClient(api_main.app).post(
        "/api/search",
        json={
            "query": "NW 5 Cambridge Road GoCycle",
            "borough": "Kingston upon Thames",
            "funding_stream": "S106",
            "status": "unverified",
        },
    ).json()
    assert "E09000021-POT-005" not in {result["pot_id"] for result in go_cycle["results"]}



def test_reviewed_release_rejects_extra_changed_and_legacy_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "E09000021.json").write_text(
        (REPO_ROOT / "parsed/E09000021.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    db = tmp_path / "index.db"
    build_index(parsed, REPO_ROOT / "config/london_lpas.csv", REPO_ROOT / "config/lcc_danger_hotspots_2026.json", db)
    monkeypatch.setattr(api_main, "DB_PATH", db)
    client = TestClient(api_main.app)
    search = {"query": "Canbury Park Road Contraflow Cycle Path", "borough": "Kingston upon Thames"}
    hit = next(row for row in client.post("/api/search", json=search).json()["results"]
               if row["pot_id"] == "E09000021-POT-001")
    url = f"/api/findings/{hit['share_identity']}"
    params = {"revision": hit["share_revision"], "authority": hit["lpa_code"],
              "stream": hit["funding_stream"], "year": hit["reporting_year"]}
    assert client.get(url, params=params).status_code == 200
    assert any(row["pot_id"] == hit["pot_id"] for row in client.get("/api/map").json()["records"])
    with sqlite3.connect(db) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(pots)")]
        other_columns = [name for name in columns if name != "pot_id"]
        conn.execute("INSERT INTO pots (pot_id, " + ", ".join(other_columns) + ") SELECT ?, "
                     + ", ".join(other_columns) + " FROM pots WHERE pot_id = ?", ("fake", hit["pot_id"]))
    assert all(row["pot_id"] != "fake" for row in client.get("/api/map").json()["records"])
    assert all(row["pot_id"] != "fake" for row in client.post("/api/search", json={"query": "", "borough": "Kingston upon Thames"}).json()["results"])
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE pots SET amount_gbp = amount_gbp + 1 WHERE pot_id = ?", (hit["pot_id"],))
    assert all(row["pot_id"] != hit["pot_id"] for row in client.post("/api/search", json=search).json()["results"])
    assert all(row["pot_id"] != hit["pot_id"] for row in client.get("/api/map").json()["records"])
    assert client.get(url, params=params).status_code in (404, 410)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE audited_pot_releases")
    assert client.post("/api/search", json=search).json()["abstained"]
    assert client.get(url, params=params).status_code == 410
    assert not any(row["lpa_code"] == hit["lpa_code"] for row in client.get("/api/map").json()["records"])


def test_reported_allocation_is_retrievable_but_not_called_unspent(client: TestClient) -> None:
    reported = client.post(
        "/api/search",
        json={"query": "reported allocation Wandsworth Bridge Cycleways funding", "borough": "Wandsworth"},
    ).json()
    by_id = {result["pot_id"]: result for result in reported["results"]}
    assert "E09000032-POT-002" in by_id
    assert by_id["E09000032-POT-002"]["status"] == "allocation_reported"
    draft = api_main.build_councillor_question_draft(by_id["E09000032-POT-002"])
    assert draft is not None
    assert "does not state whether it remained unspent" in draft
    assert "year end" in by_id["E09000032-POT-002"]["data_quality_caveat"]

    for phrase in (
        "unspent Wandsworth Bridge Cycleways",
        "Wandsworth Bridge Cycleways funding still to spend",
        "How much money is left for Wandsworth Bridge Cycleways?",
        "How much is left for Wandsworth Bridge Cycleways?",
        "How much money remains for Wandsworth Bridge Cycleways?",
        "What was the reported allocation for Wandsworth Bridge Cycleways, and how much of it is left?",
        "What was the reported allocation for Wandsworth Bridge Cycleways, and how much funding is left?",
        "What was the reported allocation for Wandsworth Bridge Cycleways, and how much has not been spent?",
        "Of the reported allocation for Wandsworth Bridge Cycleways, what’s left?",
        "How much of the reported Wandsworth Bridge Cycleways allocation is left?",
    ):
        balance = client.post(
            "/api/search", json={"query": phrase, "borough": "Wandsworth"}
        ).json()
        balance_ids = {result["pot_id"] for result in balance["results"]}
        assert "E09000032-POT-001" in balance_ids
        assert "E09000032-POT-002" not in balance_ids
        assert "E09000032-POT-006" not in balance_ids

    tooting_balance = client.post(
        "/api/search",
        json={"query": "How much money remains for Totterdown Street pedestrianisation?", "borough": "Wandsworth"},
    ).json()
    tooting_balance_ids = {result["pot_id"] for result in tooting_balance["results"]}
    assert "E09000032-POT-005" in tooting_balance_ids
    assert "E09000032-POT-006" not in tooting_balance_ids

    for phrase, pot_id in (
        ("unspent Wandsworth Bridge Cycleways", "E09000032-POT-002"),
        ("unspent Totterdown Street pedestrianisation", "E09000032-POT-006"),
    ):
        explicitly_reported = client.post(
            "/api/search",
            json={"query": phrase, "borough": "Wandsworth", "status": "allocation_reported"},
        ).json()
        assert pot_id not in {result["pot_id"] for result in explicitly_reported["results"]}


def test_kingston_ambiguous_third_party_s106_line_is_withheld_from_structured_results(client: TestClient) -> None:
    default = client.post(
        "/api/search",
        json={
            "query": "NW 5 Cambridge Road GoCycle",
            "borough": "Kingston upon Thames",
            "funding_stream": "S106",
        },
    ).json()
    assert all("gocycle" not in str(result.get("citation", {}).get("verbatim_row_label", "")).casefold() for result in default["results"])

    explicit = client.post(
        "/api/search",
        json={
            "query": "NW 5 Cambridge Road GoCycle",
            "borough": "Kingston upon Thames",
            "funding_stream": "S106",
            "status": "unverified",
        },
    ).json()
    assert all("gocycle" not in str(result.get("citation", {}).get("verbatim_row_label", "")).casefold() for result in explicit["results"])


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
    public_record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    public_record["reconciliation_checks"].update({"needs_human_review": False, "quarantined_funding_streams": []})
    public_pot = dict(public_record["transport_and_active_travel_pots"][0])
    public_pot["planning_ref"] = "22/00001/FUL"
    public_record["transport_and_active_travel_pots"] = [public_pot]
    (parsed_dir / "E09000001.json").write_text(json.dumps(public_record), encoding="utf-8")

    withheld_record = json.loads((REPO_ROOT / "parsed" / "E09000021.json").read_text(encoding="utf-8"))
    withheld_record["reconciliation_checks"].update(
        {"needs_human_review": True, "quarantined_funding_streams": ["Borough_CIL", "Neighbourhood_CIL"]}
    )
    withheld_pot = dict(withheld_record["transport_and_active_travel_pots"][0])
    withheld_pot.update({"funding_stream": "Borough_CIL", "planning_ref": "22-00001-FUL"})
    withheld_record["transport_and_active_travel_pots"] = [withheld_pot]
    (parsed_dir / "E09000021.json").write_text(json.dumps(withheld_record), encoding="utf-8")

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
        "/api/search", json={"query": "22/00001/FUL"}
    ).json()
    assert search["abstained"] is True
    assert search["ambiguous_planning_reference"] == "22/00001/FUL"
    assert search["ambiguous_planning_references"] == ["22/00001/FUL"]
    assert set(search["matching_lpa_codes"]) == {"E09000001", "E09000021"}
    assert search["results"] == []
    compact_search = TestClient(api_main.app).post("/api/search", json={"query": "2200001FUL"}).json()
    assert compact_search["abstained"] is True
    assert compact_search["ambiguous_planning_reference"] == "22/00001/FUL"
    with sqlite3.connect(db_path) as conn:
        owner_rows = conn.execute(
            "SELECT lpa_code FROM planning_ref_owners WHERE normalized_ref = '2200001FUL' ORDER BY lpa_code"
        ).fetchall()
        indexed_withheld_ref = conn.execute(
            "SELECT COUNT(*) FROM pots WHERE lpa_code = 'E09000021' AND planning_ref = '22-00001-FUL'"
        ).fetchone()[0]
    assert [row[0] for row in owner_rows] == ["E09000001", "E09000021"]
    assert indexed_withheld_ref == 0


def test_legacy_index_without_reference_owners_abstains_on_compact_reference(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["reconciliation_checks"].update({"needs_human_review": False, "quarantined_funding_streams": []})
    record["transport_and_active_travel_pots"][0]["planning_ref"] = "22/00001/FUL"
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "legacy_refs.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE planning_ref_owners")
    engine = LCCRetrievalEngine(db_path)
    try:
        for query in (
            "2200001FUL",
            "22/00001/FUL",
            "22 00001 FUL",
            "2200001",
            "22/00001",
            "22 00001",
            "P202401234FUL",
        ):
            result = engine.search(query=query)
            assert result["abstained"] is True
            assert result["compliance_status"] == "planning_reference_index_unavailable"
            assert result["results"] == []
    finally:
        engine.close()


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
        assert "reporting_period_data_withheld" in columns
        assert row[0] == "[]"
    finally:
        engine.close()

    second_engine = LCCRetrievalEngine(db_path)
    try:
        assert second_engine.conn.execute("SELECT quarantined_funding_streams_json FROM lpas").fetchone()[0] == "[]"
    finally:
        second_engine.close()


def test_map_data_reads_readonly_legacy_index_without_quarantine_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["reconciliation_checks"].update({"needs_human_review": False, "quarantined_funding_streams": []})
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "legacy_map#.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )

    writable = sqlite3.connect(db_path)
    writable.execute("ALTER TABLE lpas DROP COLUMN quarantined_funding_streams_json")
    writable.commit()
    writable.close()

    readonly_engine = LCCRetrievalEngine(db_path, readonly=True)
    assert readonly_engine._has_quarantine_column is False
    readonly_engine.close()
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    result = api_main.map_data()
    assert result["counts"]["geocoded_pots"] >= 0
    assert isinstance(result["pots"], list)
    check = sqlite3.connect(db_path)
    try:
        assert "quarantined_funding_streams_json" not in {row[1] for row in check.execute("PRAGMA table_info(lpas)")}
    finally:
        check.close()


def test_scorecard_quarantine_is_funding_stream_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    scoped = json.loads((REPO_ROOT / "parsed" / "E09000021.json").read_text(encoding="utf-8"))
    scoped["reconciliation_checks"].update(
        {
            "needs_human_review": True,
            "quarantined_funding_streams": ["S106"],
            "verified_funding_streams": ["Borough_CIL"],
            "flags": [],
        }
    )
    scoped["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 12345.0
    scoped["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp_citation"] = {
        "source_url": scoped["source_documents"][0]["url"],
        "page_number": 1,
        "verbatim_row_label": "Total unspent Borough CIL closing balance at year-end £12,345.00",
    }
    scoped["s106_schedule_2_para_3"].setdefault("para_3i_total_retained_end_of_year", {})["amount_gbp"] = 67890.0
    (parsed_dir / "E09000021.json").write_text(json.dumps(scoped), encoding="utf-8")

    global_record = json.loads((REPO_ROOT / "parsed" / "E09000004.json").read_text(encoding="utf-8"))
    global_record["reconciliation_checks"].update(
        {"needs_human_review": True, "quarantined_funding_streams": [], "flags": []}
    )
    global_record["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 23456.0
    global_record["s106_schedule_2_para_3"].setdefault("para_3i_total_retained_end_of_year", {})["amount_gbp"] = 78901.0
    (parsed_dir / "E09000004.json").write_text(json.dumps(global_record), encoding="utf-8")

    uncited = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    uncited["reconciliation_checks"].update(
        {"needs_human_review": False, "quarantined_funding_streams": [], "flags": []}
    )
    uncited["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 34567.0
    uncited["cil_schedule_2_para_1"].pop("total_unspent_borough_cil_gbp_citation", None)
    (parsed_dir / "E09000001.json").write_text(json.dumps(uncited), encoding="utf-8")

    db_path = tmp_path / "scorecard.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    rows = {row["lpa_code"]: row for row in api_main.list_boroughs()["boroughs"]}

    assert rows["E09000021"]["unspent_borough_cil_gbp"] is None
    assert rows["E09000021"]["unspent_borough_cil_withheld"] is True
    assert rows["E09000021"]["retained_s106_gbp"] is None
    assert rows["E09000021"]["retained_s106_withheld"] is True
    assert rows["E09000021"]["retained_s106_not_reported"] is False


@pytest.mark.parametrize(
    ("row_label", "is_verified"),
    [
        ("Total unspent Borough CIL closing balance at year-end", True),
        ("Total unspent Borough CIL closing balance for 2025/26", True),
        ("Total combined Borough CIL closing balance at year-end", False),
        ("Total Borough CIL closing balance including MCIL2 for 2025/26", False),
        ("Total Borough CIL closing balance including Elizabeth Line and TfL for 2025/26", False),
        ("Total Borough CIL balance as at 30 September 2025", False),
        ("Total Borough CIL balance as at 31 March 2025", False),
            ("Total Borough CIL balance", False),
        ("Opening Borough CIL balance at year-end", False),
    ],
)
def test_borough_cil_headline_requires_borough_only_closing_balance_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row_label: str, is_verified: bool
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["reconciliation_checks"].update(
        {"needs_human_review": False, "quarantined_funding_streams": [], "verified_funding_streams": [], "flags": []}
    )
    cil = record["cil_schedule_2_para_1"]
    cil["total_unspent_borough_cil_gbp"] = 12345.0
    cil["total_unspent_borough_cil_gbp_citation"] = {
        "source_url": record["source_documents"][0]["url"],
        "page_number": 1,
        "table_ref": "Borough CIL year-end 2025/26 Table 1",
        "verbatim_row_label": row_label,
    }
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "borough_cil_evidence.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000001")
    assert (row["unspent_borough_cil_gbp"] == 12345.0) is is_verified
    assert row["unspent_borough_cil_withheld"] is not is_verified


def test_kingston_scorecard_keeps_s106_pots_but_withholds_unreconciled_retained_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    kingston = json.loads((REPO_ROOT / "parsed" / "E09000021.json").read_text(encoding="utf-8"))
    spent = kingston["s106_schedule_2_para_3"]["para_3f_spent_in_year"]
    assert spent["amount_gbp"] is None
    assert spent["reporting_basis"] == "in_year"
    assert any(flag.startswith("S106_SPENDING_WITHHELD:") for flag in kingston["reconciliation_checks"]["flags"])
    (parsed_dir / "E09000021.json").write_text(json.dumps(kingston), encoding="utf-8")
    db_path = tmp_path / "kingston_scorecard.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000021")
    assert row["retained_s106_gbp"] is None
    assert row["retained_s106_withheld"] is True
    assert row["retained_s106_not_reported"] is False
    assert all("53,075.52" not in flag for flag in row["reconciliation_flags"])


@pytest.mark.parametrize("invalid_field", ["reporting_basis", "citation"])
def test_retained_s106_scorecard_requires_cumulative_complete_citation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_field: str
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    kingston = json.loads((REPO_ROOT / "parsed" / "E09000021.json").read_text(encoding="utf-8"))
    retained = kingston["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"]
    if invalid_field == "reporting_basis":
        retained["reporting_basis"] = "in_year"
    else:
        retained["citation"].pop("page_number", None)
    (parsed_dir / "E09000021.json").write_text(json.dumps(kingston), encoding="utf-8")
    db_path = tmp_path / "invalid_retained_scorecard.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000021")
    assert row["retained_s106_gbp"] is None


def test_index_builder_does_not_ingest_legacy_transition_amounts_or_references(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["compliance_status"] = "legacy_transition"
    record["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 98765.0
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "legacy_build.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pots").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM planning_ref_owners").fetchone()[0] == 0
        row = conn.execute("SELECT unspent_borough_cil_gbp FROM lpas WHERE lpa_code='E09000001'").fetchone()
        assert row[0] is None


def test_legacy_transition_data_is_excluded_from_old_index_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 98765.0
    record["compliance_status"] = "published_on_time"
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "legacy_transition.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE lpas SET compliance_status='legacy_transition', unspent_borough_cil_gbp=98765.0 "
            "WHERE lpa_code='E09000001'"
        )
        conn.execute(
            "UPDATE pots SET lat=51.51, lon=-0.12, status='allocated_unspent' WHERE lpa_code='E09000001'"
        )
        conn.commit()

    engine = LCCRetrievalEngine(db_path)
    try:
        assert engine.search(query="cycling")["results"] == []
    finally:
        engine.close()
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    borough = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000001")
    assert borough["unspent_borough_cil_gbp"] is None
    assert borough["unspent_borough_cil_withheld"] is True
    assert borough["legacy_transition_data_withheld"] is True
    assert borough["indexed_transport_pots"] == 0
    assert borough["indexed_unspent_transport_withheld"] is True
    assert not any(pot["lpa_code"] == "E09000001" for pot in api_main.map_data()["pots"])


def test_missing_period_scorecard_withholds_balances_from_stale_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["compliance_status"] = "published_on_time"
    record["reconciliation_checks"].update({"needs_human_review": False, "flags": [], "quarantined_funding_streams": []})
    record["reconciliation_checks"]["flags"] = [
        "STALE_SOURCE_AMOUNT_WITHHELD: reported balance £98,765.43 is outside the current period",
        "PRIOR_SOURCE_AMOUNT_WITHHELD: prior balance GBP 87,654.32 is outside the current period",
        "SOURCE_PERIOD_REVIEW_REQUIRED",
    ]
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "stale_missing_period.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE lpas SET compliance_status='missing_2025_26', unspent_borough_cil_gbp=98765.0, "
            "retained_s106_gbp=87654.0, mayoral_cil_excluded_gbp=12345.0 WHERE lpa_code='E09000001'"
        )
        conn.commit()
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000001")
    assert row["unspent_borough_cil_gbp"] is None
    assert row["retained_s106_gbp"] is None
    assert row["mayoral_cil_excluded_gbp"] is None
    assert row["reporting_period_data_withheld"] is True
    assert row["reconciliation_flags"] == ["SOURCE_PERIOD_REVIEW_REQUIRED"]
    assert row["retained_s106_withheld"] is True
    assert row["retained_s106_not_reported"] is False


def test_rebuilt_missing_period_index_preserves_withheld_data_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["compliance_status"] = "missing_2025_26"
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "rebuilt_missing_period.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000001")
    assert row["reporting_period_data_withheld"] is True
    assert row["unspent_borough_cil_gbp"] is None
    assert row["unspent_borough_cil_withheld"] is True


def test_released_kingston_neighbourhood_pot_keeps_retired_identifier_reserved(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000021.json").read_text(encoding="utf-8"))
    record["reconciliation_checks"].update(
        {"needs_human_review": False, "quarantined_funding_streams": [], "verified_funding_streams": []}
    )
    (parsed_dir / "E09000021.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "stable_kingston_pot_id.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        pot_ids = {row[0] for row in conn.execute("SELECT pot_id FROM pots WHERE lpa_code='E09000021'")}
    assert "E09000021-POT-006" in pot_ids
    assert "E09000021-POT-005" not in pot_ids


@pytest.mark.parametrize(
    "invalid_field", ["reporting_basis", "source_url", "page_number", "verbatim_row_label", "citation_row"]
)
def test_retained_s106_invalid_evidence_is_withheld_not_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_field: str
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["compliance_status"] = "published_on_time"
    record["reconciliation_checks"].update({"needs_human_review": False, "flags": [], "quarantined_funding_streams": []})
    retained = record["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"]
    retained["citation"]["table_ref"] = "Table 4 S106 Report, 2025-26"
    retained["citation"]["verbatim_row_label"] = "3(i). Monies retained at the end of 2025/26"
    assert retained["amount_gbp"] is not None
    assert retained["reporting_basis"] == "cumulative"
    assert all(retained["citation"].get(field) for field in ("source_url", "page_number", "verbatim_row_label"))

    valid_record = tmp_path / "valid.json"
    valid_record.write_text(json.dumps(record), encoding="utf-8")
    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    (valid_dir / valid_record.name).write_text(valid_record.read_text(encoding="utf-8"), encoding="utf-8")
    valid_db = tmp_path / "valid_retained.db"
    build_index(
        parsed_dir=valid_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=valid_db,
    )
    monkeypatch.setattr(api_main, "DB_PATH", valid_db)
    valid_row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000001")
    assert valid_row["retained_s106_gbp"] == retained["amount_gbp"]
    assert valid_row["retained_s106_withheld"] is False

    if invalid_field == "reporting_basis":
        retained[invalid_field] = "in_year"
    elif invalid_field == "citation_row":
        retained["citation"]["verbatim_row_label"] = "3(b). Total money received under planning obligations"
    else:
        retained["citation"].pop(invalid_field, None)
    invalid_dir = tmp_path / "invalid"
    invalid_dir.mkdir()
    (invalid_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    invalid_db = tmp_path / "invalid_retained.db"
    build_index(
        parsed_dir=invalid_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=invalid_db,
    )
    monkeypatch.setattr(api_main, "DB_PATH", invalid_db)
    invalid_row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000001")
    assert invalid_row["retained_s106_gbp"] is None
    assert invalid_row["retained_s106_withheld"] is True
    assert invalid_row["retained_s106_not_reported"] is False


def test_retained_s106_withholds_nonnull_legacy_index_values_without_evidence_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["reconciliation_checks"].update({"needs_human_review": False, "flags": [], "quarantined_funding_streams": []})
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "legacy_retained.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE lpas SET retained_s106_gbp=67890.0, retained_s106_citation_complete=0, "
            "retained_s106_evidence_withheld=0 "
            "WHERE lpa_code='E09000001'"
        )
        conn.commit()
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    row = next(item for item in api_main.list_boroughs()["boroughs"] if item["lpa_code"] == "E09000001")
    assert row["retained_s106_gbp"] is None
    assert row["retained_s106_withheld"] is True
    assert row["retained_s106_not_reported"] is False


def test_planning_reference_lookup_ignores_ineligible_duplicate_owner(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    for code in ("E09000001", "E09000002"):
        record = json.loads((REPO_ROOT / "parsed" / f"{code}.json").read_text(encoding="utf-8"))
        record["compliance_status"] = "published_on_time"
        record["reconciliation_checks"].update({"needs_human_review": False, "flags": [], "quarantined_funding_streams": []})
        record["transport_and_active_travel_pots"][0]["planning_ref"] = "22/00001/FUL"
        (parsed_dir / f"{code}.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "ineligible_ref_owner.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM planning_ref_owners WHERE normalized_ref='2200001FUL'"
        ).fetchone()[0] == 2
        conn.execute("UPDATE lpas SET compliance_status='missing_2025_26' WHERE lpa_code='E09000002'")
        conn.commit()
    engine = LCCRetrievalEngine(db_path)
    try:
        result = engine.search(query="22/00001/FUL")
    finally:
        engine.close()
    assert result.get("compliance_status") != "ambiguous_planning_reference"


def test_unique_planning_reference_cannot_fall_through_to_unrelated_candidates(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    withheld = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    withheld["reconciliation_checks"].update(
        {"needs_human_review": True, "quarantined_funding_streams": [], "verified_funding_streams": ["S106"]}
    )
    withheld["transport_and_active_travel_pots"][0]["planning_ref"] = "P202401234FUL"
    (parsed_dir / "E09000001.json").write_text(json.dumps(withheld), encoding="utf-8")
    unrelated = json.loads((REPO_ROOT / "parsed" / "E09000028.json").read_text(encoding="utf-8"))
    unrelated["reconciliation_checks"].update(
        {"needs_human_review": False, "quarantined_funding_streams": [], "verified_funding_streams": []}
    )
    unrelated["transport_and_active_travel_pots"][0]["planning_ref"] = "P202401235FUL"
    (parsed_dir / "E09000028.json").write_text(json.dumps(unrelated), encoding="utf-8")
    db_path = tmp_path / "unique_quarantined_owner.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    engine = LCCRetrievalEngine(db_path)
    try:
        result = engine.search(query="P202401234FUL cycling active travel")
    finally:
        engine.close()
    assert result["results"] == []
    assert "E09000028" not in {item["lpa_code"] for item in result["results"]}
    assert "matching_lpa_codes" not in result or "E09000002" not in result["matching_lpa_codes"]


def test_unresolved_and_multiple_planning_references_fail_closed(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000001.json").read_text(encoding="utf-8"))
    record["reconciliation_checks"].update({"needs_human_review": False, "flags": [], "quarantined_funding_streams": []})
    record["transport_and_active_travel_pots"][0]["planning_ref"] = "22/00001/FUL"
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    unrelated = json.loads((REPO_ROOT / "parsed" / "E09000028.json").read_text(encoding="utf-8"))
    unrelated["reconciliation_checks"].update({"needs_human_review": False, "flags": [], "quarantined_funding_streams": []})
    (parsed_dir / "E09000028.json").write_text(json.dumps(unrelated), encoding="utf-8")
    db_path = tmp_path / "unresolved_refs.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    engine = LCCRetrievalEngine(db_path)
    try:
        unresolved = engine.search(query="P202599999FUL cycling active travel")
        multiple = engine.search(query="22/00001/FUL and P202599999FUL")
    finally:
        engine.close()
    assert unresolved["abstained"] is True
    assert unresolved["compliance_status"] == "unresolved_planning_reference"
    assert unresolved["results"] == []
    assert multiple["abstained"] is True
    assert multiple["compliance_status"] == "multiple_planning_references"
    assert multiple["results"] == []


def test_headline_citation_gates_reject_flow_mixed_fund_and_prior_year_rows() -> None:
    base_citation = {"source_url": "https://example.gov.uk/ifs.pdf", "page_number": 4}
    spend_row = {
        "total_unspent_borough_cil_gbp_citation": base_citation
        | {"table_ref": "Borough CIL year-end 2025/26 Table 1", "verbatim_row_label": "Total Borough CIL spent during 2025/26"}
    }
    valid_cil_row = {
        "total_unspent_borough_cil_gbp_citation": base_citation
        | {"table_ref": "Borough CIL 2025/26 Table 1", "verbatim_row_label": "Borough CIL closing balance as at 31 March 2026"}
    }
    assert _borough_cil_headline_citation_complete(spend_row) is False
    assert _borough_cil_headline_citation_complete(valid_cil_row) is True

    valid_retained = {
        "reporting_basis": "cumulative",
        "citation": base_citation
        | {"table_ref": "S106 retained funds 2025/26", "verbatim_row_label": "S106 retained at end of 2025/26"},
    }
    mixed_fund = json.loads(json.dumps(valid_retained))
    mixed_fund["citation"]["verbatim_row_label"] = "S106 and Borough CIL retained at end of 2025/26"
    prior_year = json.loads(json.dumps(valid_retained))
    prior_year["citation"]["verbatim_row_label"] = "S106 retained at end of 2024/25 comparative year"
    assert _retained_s106_citation_complete(valid_retained) is True
    assert _retained_s106_citation_complete(mixed_fund) is False
    assert _retained_s106_citation_complete(prior_year) is False


def test_map_excludes_geocoded_reported_allocations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    wandsworth = json.loads((REPO_ROOT / "parsed" / "E09000032.json").read_text(encoding="utf-8"))
    (parsed_dir / "E09000032.json").write_text(json.dumps(wandsworth), encoding="utf-8")
    db_path = tmp_path / "reported_allocation_map.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE pots SET lat=51.45, lon=-0.19 WHERE pot_id='E09000032-POT-002'"
        )
        conn.commit()
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    assert "E09000032-POT-002" not in {pot["pot_id"] for pot in api_main.map_data()["pots"]}


def test_unverified_pots_are_hidden_by_default_and_labeled_when_requested(client: TestClient) -> None:
    default = client.post(
        "/api/search",
        json={"query": "Transport Wandsworth Bridge Cycleways", "borough": "Wandsworth"},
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
        json={"query": "Transport Wandsworth Bridge Cycleways", "borough": "Wandsworth", "status": "unverified"},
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
