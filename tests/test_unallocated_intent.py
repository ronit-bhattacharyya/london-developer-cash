"""Explicit unallocated and unspent searches must preserve funding status."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts.retrieval_engine import LCCRetrievalEngine, build_index

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def engine(tmp_path: Path, verified_source_builder):
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    statuses = ["unallocated", "allocated_unspent", "spent_in_year", "secured_not_received", "allocation_reported"]
    record = {
        "lpa_code": "E09000028", "lpa_name": "Southwark", "reporting_year": "2025/26",
        "compliance_status": "published_on_time", "publication_date": "2026-10-01",
        "reconciliation_checks": {"needs_human_review": False},
        "transport_and_active_travel_pots": [
            {
                "funding_stream": "S106", "category": "cycling_active_travel", "status": status,
                "amount_gbp": 1000, "site_address": f"Cycling project {index}",
                "description": "Cycling infrastructure funding",
                "citation": {"source_url": "https://example.test/statement.pdf", "page_number": index,
                             "verbatim_row_label": f"Cycling project {index}"},
            }
            for index, status in enumerate(statuses, 1)
        ],
    }
    verified_source_builder["attach"](record)
    (parsed / "E09000028.json").write_text(json.dumps(record), encoding="utf-8")
    db = tmp_path / "search.db"
    build_index(parsed, ROOT / "config/london_lpas.csv", ROOT / "config/lcc_danger_hotspots_2026.json", db,
                raw_dir=verified_source_builder["raw_dir"])
    instance = LCCRetrievalEngine(db)
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.parametrize("query", [
    "unspent cycling",
    "cycling funds not yet spent",
    "cycling funds yet to be spent",
    "cycling funds not spent",
    "cycling funds not spent and not spent",
    "cycling funds have not been spent",
    "cycling funds are not currently spent",
    "cycling funds haven't been spent",
    "cycling funds hasn't been spent",
    "cycling funds wasn't spent",
    "cycling funds weren't spent",
])
def test_unspent_paraphrases_exclude_spent_and_unreceived(engine, query: str) -> None:
    result = engine.search(query, borough="Southwark", top_k=10)
    assert {row["status"] for row in result["results"]} == {"unallocated", "allocated_unspent"}


def test_unallocated_never_includes_a_committed_allocation(engine) -> None:
    result = engine.search("unallocated cycling", borough="Southwark", top_k=10)
    assert {row["status"] for row in result["results"]} == {"unallocated"}
    conflict = engine.search("unallocated cycling", borough="Southwark", status="allocated_unspent")
    assert conflict["results"] == []


@pytest.mark.parametrize("query", [
    "cycling funds not unallocated",
    "cycling funds not yet unallocated",
    "cycling is not unallocated",
    "cycling funds are not unallocated",
    "cycling isn’t unallocated",
    "cycling isn't unallocated",
    "cycling funds aren't unallocated",
])
def test_negated_unallocated_intent_excludes_unallocated_records(engine, query: str) -> None:
    result = engine.search(query, borough="Southwark", top_k=10)
    assert {row["status"] for row in result["results"]} == {
        "allocated_unspent", "spent_in_year", "secured_not_received", "allocation_reported"
    }


@pytest.mark.parametrize("query", [
    "cycling funds that are not unspent",
    "cycling funds aren’t unspent",
    "cycling funds aren't unspent",
])
def test_negated_unspent_intent_excludes_unspent_records(engine, query: str) -> None:
    result = engine.search(query, borough="Southwark", top_k=10)
    assert {row["status"] for row in result["results"]} == {
        "spent_in_year", "secured_not_received", "allocation_reported"
    }


def test_negated_unallocated_and_positive_unspent_are_both_applied(engine) -> None:
    result = engine.search("cycling funds not unallocated and unspent", borough="Southwark", top_k=10)
    assert {row["status"] for row in result["results"]} == {"allocated_unspent"}


@pytest.mark.parametrize("query", [
    "unallocated cycling that is not unallocated",
    "unspent cycling that is not unspent",
    "cycling funds not spent and spent",
])
def test_conflicting_positive_and_negated_status_terms_return_no_results(engine, query: str) -> None:
    result = engine.search(query, borough="Southwark", top_k=10)
    assert result["results"] == []
