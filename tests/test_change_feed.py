"""Conservative snapshot feed reports index changes without inventing source events."""

from __future__ import annotations

import scripts.daily_sync as sync

CODE = "E09000028"
SOURCE = "https://example.test/statement.pdf"


def lpa(**changes):
    row = {
        "lpa_code": CODE,
        "lpa_name": "Southwark",
        "compliance_status": "published_on_time",
        "reporting_year": "2025/26",
        "source_url": SOURCE,
        "needs_human_review": 0,
        "quarantined_funding_streams_json": "[]",
    }
    return {**row, **changes}


def pot(**changes):
    row = {
        "lpa_code": CODE,
        "reporting_year": "2025/26",
        "funding_stream": "S106",
        "category": "cycling_active_travel",
        "status": "unallocated",
        "amount_gbp": 100,
        "planning_ref": None,
        "site_address": "Route A",
        "description": "Cycle route",
        "source_url": SOURCE,
        "page_number": "4",
        "table_ref": "Table 1",
        "verbatim_row_label": "Route A",
        "reporting_basis": "in_year",
    }
    return {**row, **changes}


def snapshot(rows, **lpa_changes):
    authority = lpa(**lpa_changes)
    return {
        "pots": rows,
        "lpas": {CODE: authority},
        "compliance": {CODE: authority["compliance_status"]},
        "available": True,
    }


def test_amount_or_row_change_is_only_a_generic_index_event():
    before = snapshot({"ordinal-1": pot()})
    after = snapshot({"ordinal-1": pot(amount_gbp=250)})

    diff = sync.compute_diff(before, after)

    assert diff["events"] == [{"lpa_code": CODE, "kind": "index_details_changed"}]
    assert diff["new_pots_count"] is None
    assert diff["removed_pots_count"] is None
    assert diff["new_pot_ids"] == []
    assert "amount_gbp" not in diff["events"][0]
    assert "ordinal-1" not in str(diff["events"])


def test_reordering_ordinal_ids_does_not_create_a_change():
    before = snapshot({"ordinal-1": pot(), "ordinal-2": pot(site_address="Route B")})
    after = snapshot({"ordinal-8": pot(), "ordinal-9": pot(site_address="Route B")})

    assert sync.compute_diff(before, after)["events"] == []


def test_source_scope_change_is_coverage_only():
    before = snapshot({"ordinal-1": pot()})
    after = snapshot({"ordinal-1": pot()}, source_url="https://example.test/revised.pdf")

    diff = sync.compute_diff(before, after)

    assert diff["events"] == [{"lpa_code": CODE, "kind": "coverage_changed"}]
    assert CODE in diff["identity_comparison_incomplete_lpas"]


def test_missing_citation_or_human_review_blocks_record_comparison():
    before = snapshot({"ordinal-1": pot()})
    missing_page = snapshot({"ordinal-1": pot(page_number=None)})
    flagged = snapshot({"ordinal-1": pot()}, needs_human_review=1)

    assert sync.compute_diff(before, missing_page)["events"] == []
    assert CODE in sync.compute_diff(before, missing_page)["identity_comparison_incomplete_lpas"]
    assert sync.compute_diff(before, flagged)["events"] == []
    assert CODE in sync.compute_diff(before, flagged)["identity_comparison_incomplete_lpas"]


def test_mayoral_cil_and_unknown_amounts_are_incomplete_not_events():
    before = snapshot({"ordinal-1": pot()})
    excluded = snapshot({"ordinal-1": pot(funding_stream="Mayoral_CIL")})
    unknown = snapshot({"ordinal-1": pot(amount_gbp=None)})

    assert sync.compute_diff(before, excluded)["events"] == []
    assert sync.compute_diff(before, unknown)["events"] == []
    assert CODE in sync.compute_diff(before, excluded)["identity_comparison_incomplete_lpas"]
    assert CODE in sync.compute_diff(before, unknown)["identity_comparison_incomplete_lpas"]
