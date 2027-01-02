"""Drafts use the chosen cited record and avoid implying a current balance."""
from __future__ import annotations

import pytest
from api.main import build_councillor_question_draft


@pytest.mark.parametrize(("status", "phrase"), [
    ("unallocated", "What uses, if any, are eligible"),
    ("allocated_unspent", "When is delivery planned"),
    ("spent_in_year", "What was delivered"),
    ("secured_not_received", "expect to collect"),
    ("allocation_reported", "does not state whether it remained unspent"),
    ("unverified", "status and remaining balance have not been verified"),
])
def test_status_question_includes_the_same_record_evidence(status: str, phrase: str) -> None:
    record = {"lpa_name": "Southwark", "reporting_year": "2025/26", "site_address": "Second project",
              "funding_stream": "S106", "status": status, "amount_gbp": 12,
              "citation": {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": "Second row"}}
    draft = build_councillor_question_draft([record])
    assert draft is not None and phrase in draft
    assert all(value in draft for value in ("Southwark", "2025/26", "https://example.test/source", "page 4", "Second row"))
    assert "Second project" not in draft
    assert "currently" not in draft and "March capital budget" not in draft and "LTN" not in draft


def test_missing_citation_does_not_create_a_draft() -> None:
    assert build_councillor_question_draft([{"lpa_name": "Southwark", "status": "unallocated"}]) is None


@pytest.mark.parametrize("citation", [
    {"source_url": "   ", "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": 12, "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": "not-a-url", "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": "https://example .test/source", "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": "https://example.test/source\x00", "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": "https://example.test/source\x81", "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": "https://:443/source", "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": "https://example.test:99999/source", "page_number": "4", "verbatim_row_label": "Row"},
    {"source_url": "https://example.test/source", "page_number": "  ", "verbatim_row_label": "Row"},
    {"source_url": "https://example.test/source", "page_number": [], "verbatim_row_label": "Row"},
    {"source_url": "https://example.test/source", "page_number": -1, "verbatim_row_label": "Row"},
    {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": "   "},
    {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": 12},
])
def test_malformed_citation_does_not_create_a_draft(citation: dict) -> None:
    record = {"lpa_name": "Southwark", "status": "unallocated", "citation": citation}
    assert build_councillor_question_draft([record]) is None


@pytest.mark.parametrize("status,amount", [([], 12), ("unallocated", "not-a-number")])
def test_malformed_result_does_not_create_a_draft(status: object, amount: object) -> None:
    record = {
        "lpa_name": "Southwark", "status": status, "amount_gbp": amount,
        "citation": {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": "Row"},
    }
    assert build_councillor_question_draft([record]) is None


def test_draft_preserves_the_cited_gbp_precision() -> None:
    record = {
        "lpa_name": "Southwark", "status": "unallocated", "amount_gbp": 12.345,
        "citation": {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": "Row"},
    }
    draft = build_councillor_question_draft([record])
    assert draft is not None and "£12.345" in draft and "£12.35" not in draft


def test_oversized_hotspot_distance_is_ignored() -> None:
    record = {
        "lpa_name": "Southwark", "status": "unallocated", "amount_gbp": 12,
        "nearest_hotspot": {"name": "Invalid distance", "distance_m": 10**400},
        "citation": {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": "Row"},
    }
    draft = build_councillor_question_draft([record])
    assert draft is not None and "Invalid distance" not in draft


def test_top_level_draft_skips_uncited_preferred_record() -> None:
    results = [
        {"lpa_name": "Southwark", "status": "unallocated", "site_address": "Uncited project"},
        {
            "lpa_name": "Southwark", "status": "spent_in_year", "site_address": "Cited project",
            "citation": {
                "source_url": "https://example.test/source", "page_number": "4",
                "verbatim_row_label": "Cited row",
            },
        },
    ]
    draft = build_councillor_question_draft(results)
    assert draft is not None and "Cited row" in draft and "What was delivered" in draft
    assert "Cited project" not in draft


def test_top_level_draft_skips_unsupported_status_and_includes_clawback_date() -> None:
    results = [
        {
            "lpa_name": "Southwark", "status": "unknown_status", "site_address": "Unsupported project",
            "citation": {"source_url": "https://example.test/source", "page_number": "3", "verbatim_row_label": "Unknown"},
        },
        {
            "lpa_name": "Southwark", "status": "secured_not_received", "site_address": "Cited project",
            "clawback_expiry_date": "2028-03-31",
            "citation": {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": "Cited row"},
        },
    ]
    draft = build_councillor_question_draft(results)
    assert draft is not None and "Cited row" in draft and "2028-03-31" in draft
    assert "Cited project" not in draft

def test_api_attaches_a_question_to_each_result(monkeypatch: pytest.MonkeyPatch) -> None:
    import api.main as api_main
    from fastapi.testclient import TestClient

    def row(name: str, status: str) -> dict:
        return {"lpa_name": "Southwark", "site_address": name, "funding_stream": "S106", "status": status,
                "amount_gbp": 12, "citation": {"source_url": "https://example.test/source", "page_number": "4", "verbatim_row_label": name}}

    class Engine:
        def search(self, **kwargs):
            malformed = row("Malformed", "unallocated")
            malformed["status"] = []
            malformed["amount_gbp"] = "not-a-number"
            return {"results": [row("First", "spent_in_year"), row("Second", "allocated_unspent"), malformed]}
        def close(self):
            pass

    monkeypatch.setattr(api_main, "_get_engine", Engine)
    body = TestClient(api_main.app).post("/api/search", json={"query": "cycling"}).json()
    first, second, malformed = body["results"]
    assert "First" in first["councillor_question_draft"] and "What was delivered" in first["councillor_question_draft"]
    assert "Second" in second["councillor_question_draft"] and "When is delivery planned" in second["councillor_question_draft"]
    assert "councillor_question_draft" not in malformed
