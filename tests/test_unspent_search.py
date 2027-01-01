"""Controlled coverage for explicit and inferred unspent-balance searches."""

from __future__ import annotations

import json
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import LCCRetrievalEngine, build_index

ROOT = Path(__file__).resolve().parent.parent
CODE = "E09000028"
STATUSES = (
    "unallocated",
    "allocated_unspent",
    "spent_in_year",
    "secured_not_received",
    "allocation_reported",
    "unverified",
)


@pytest.fixture
def balance_db(tmp_path: Path) -> Path:
    """Use identical topic text so the test exercises status, not rank."""
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    pots = []
    for index, status in enumerate(STATUSES, start=1):
        pots.append(
            {
                "funding_stream": "S106",
                "category": "cycling_active_travel",
                "status": status,
                "amount_gbp": index * 1000,
                "site_address": f"Cycling project {index}",
                "description": "Cycling infrastructure funding",
                "citation": {
                    "source_url": "https://example.test/statement.pdf",
                    "page_number": index,
                    "verbatim_row_label": f"Cycling project {index}: {status}",
                },
            }
        )
    # An isolated stream with no supported unspent balance must stay empty.
    pots.append({**pots[2], "funding_stream": "Borough_CIL", "site_address": "Spent-only cycling project"})
    record = {
        "lpa_code": CODE,
        "lpa_name": "Southwark",
        "reporting_year": "2025/26",
        "compliance_status": "published_on_time",
        "reconciliation_checks": {"needs_human_review": False},
        "transport_and_active_travel_pots": pots,
    }
    (parsed / f"{CODE}.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "balances.db"
    built = build_index(
        parsed_dir=parsed,
        lpas_csv=ROOT / "config" / "london_lpas.csv",
        hotspots_json=ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    assert built["pots_indexed"] == 7
    return db_path


def ids(body: dict) -> set[str]:
    return {hit["pot_id"] for hit in body["results"]}


@pytest.mark.parametrize(
    "query", ["unspent cycling", "cycling funding still to spend", "cycling funds not yet spent", "cycling funds yet to be spent"]
)
def test_unspent_search_enforces_supported_balances(balance_db: Path, query: str) -> None:
    engine = LCCRetrievalEngine(balance_db)
    try:
        body = engine.search(query, borough="Southwark", top_k=10)
    finally:
        engine.close()

    assert ids(body) == {f"{CODE}-POT-001", f"{CODE}-POT-002"}
    assert {hit["status"] for hit in body["results"]} == {"unallocated", "allocated_unspent"}
    assert body["status_filter"]["inferred_unspent_active"] is True
    assert "broader topic matches" in body["match_explanation"]
    assert all(hit["citation"]["source_url"] and hit["citation"]["page_number"] for hit in body["results"])


@pytest.mark.parametrize(
    "query", ["unspent cycling", "cycling funding still to spend", "cycling funds not yet spent", "cycling funds yet to be spent"]
)
def test_unspent_api_filters_drafts_and_does_not_broaden_empty_scope(
    balance_db: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    monkeypatch.setattr(api_main, "DB_PATH", balance_db)
    client = TestClient(api_main.app)
    response = client.post("/api/search", json={"query": query, "borough": "Southwark", "top_k": 10})
    assert response.status_code == 200
    body = response.json()
    assert ids(body) == {f"{CODE}-POT-001", f"{CODE}-POT-002"}
    by_status = {hit["status"]: hit for hit in body["results"]}
    assert "unallocated" in by_status["unallocated"]["councillor_question_draft"]
    assert "allocated but unspent" in by_status["allocated_unspent"]["councillor_question_draft"]
    assert "commitment" in by_status["allocated_unspent"]["councillor_question_draft"]
    assert body["councillor_question_draft"] in [hit["councillor_question_draft"] for hit in body["results"]]

    empty = client.post(
        "/api/search",
        json={"query": query, "borough": "Southwark", "funding_stream": "Borough_CIL"},
    ).json()
    assert empty["results"] == []
    assert empty["status_filter"]["inferred_unspent_active"] is True
    assert "councillor_question_draft" not in empty


def test_manual_conflict_disable_and_reset_and_historical_searches(
    balance_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_main, "DB_PATH", balance_db)
    client = TestClient(api_main.app)
    base = {"query": "unspent cycling", "borough": "Southwark", "top_k": 10}
    conflict = client.post("/api/search", json={**base, "status": "spent_in_year"}).json()
    assert conflict["results"] == []
    expected_filter = {
        "inferred_unspent": True,
        "inferred_unspent_active": True,
        "manual_status": "spent_in_year",
        "conflict": True,
    }
    assert expected_filter.items() <= conflict["status_filter"].items()

    override = client.post(
        "/api/search", json={**base, "status": "spent_in_year", "apply_inferred_status": False}
    ).json()
    assert ids(override) == {f"{CODE}-POT-003", f"{CODE}-POT-007"}
    assert not override["status_filter"]["conflict"]
    assert not override["status_filter"]["inferred_unspent_active"]
    assert all(hit["status"] == "spent_in_year" for hit in override["results"])

    reset = client.post("/api/search", json=base).json()
    assert ids(reset) == {f"{CODE}-POT-001", f"{CODE}-POT-002"}
    assert reset["status_filter"]["manual_status"] is None
    assert reset["status_filter"]["inferred_unspent_active"]

    for status, expected_id in (("unallocated", 1), ("allocated_unspent", 2)):
        narrowed = client.post("/api/search", json={**base, "status": status}).json()
        assert ids(narrowed) == {f"{CODE}-POT-{expected_id:03d}"}
        assert not narrowed["status_filter"]["conflict"]

    for status, expected_id in (
        ("spent_in_year", f"{CODE}-POT-003"),
        ("secured_not_received", f"{CODE}-POT-004"),
        ("allocation_reported", f"{CODE}-POT-005"),
        ("unverified", f"{CODE}-POT-006"),
    ):
        history = client.post(
            "/api/search", json={"query": "cycling funding", "borough": "Southwark", "status": status}
        ).json()
        assert expected_id in ids(history)
        assert all(hit["status"] == status for hit in history["results"])
        assert not history["status_filter"]["inferred_unspent"]


def test_unallocated_query_does_not_include_committed_funds(
    balance_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_main, "DB_PATH", balance_db)
    response = TestClient(api_main.app).post(
        "/api/search", json={"query": "unallocated cycling", "borough": "Southwark"}
    )
    assert response.status_code == 200
    assert ids(response.json()) == {f"{CODE}-POT-001"}

    conflict = TestClient(api_main.app).post(
        "/api/search",
        json={"query": "unallocated cycling", "borough": "Southwark", "status": "allocated_unspent"},
    ).json()
    assert conflict["results"] == []
    assert conflict["status_filter"]["conflict"] is True
