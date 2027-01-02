from __future__ import annotations

import scripts.daily_sync as sync

CODE, SOURCE = "E09000028", "https://example.test/statement.pdf"


def lpa(**changes):
    base = {"lpa_code": CODE, "lpa_name": "Southwark", "compliance_status": "published_on_time",
            "reporting_year": "2025/26", "source_url": SOURCE, "needs_human_review": 0,
            "quarantined_funding_streams_json": "[]"}
    return {**base, **changes}


def pot(**changes):
    base = {"lpa_code": CODE, "reporting_year": "2025/26", "funding_stream": "S106",
            "category": "cycling_active_travel", "status": "unallocated", "amount_gbp": 100,
            "planning_ref": None, "site_address": "Route A", "description": "Cycle route",
            "source_url": SOURCE, "page_number": "4", "table_ref": "Table 1",
            "verbatim_row_label": "Route A", "reporting_basis": "in_year"}
    return {**base, **changes}


def snap(rows, **changes):
    authority = lpa(**changes)
    return {"pots": rows, "lpas": {CODE: authority}, "compliance": {CODE: authority["compliance_status"]},
            "available": True}


def test_index_changes_stay_generic_and_ignore_ordinal_ids():
    before = snap({"ordinal-1": pot()})
    changed = sync.compute_diff(before, snap({"ordinal-1": pot(amount_gbp=250)}))
    reordered = sync.compute_diff(
        snap({"ordinal-1": pot(), "ordinal-2": pot(site_address="Route B")}),
        snap({"ordinal-8": pot(), "ordinal-9": pot(site_address="Route B")}),
    )
    assert changed["events"] == [{"lpa_code": CODE, "kind": "index_details_changed"}]
    assert changed["new_pots_count"] is None and changed["removed_pots_count"] is None and "amount_gbp" not in changed["events"][0] and "ordinal-1" not in str(changed["events"])
    assert all(sync.compute_diff(old, new)["events"] == [{"lpa_code": CODE, "kind": "index_details_changed"}] for old, new in ((snap({}), before), (before, snap({}))))
    assert reordered["events"] == []


def test_coverage_and_compliance_changes_are_distinct():
    before = snap({"ordinal-1": pot()})
    coverage = sync.compute_diff(before, snap({"ordinal-1": pot()}, source_url="https://example.test/revised.pdf"))
    compliance = sync.compute_diff(before, snap({"ordinal-1": pot()}, compliance_status="missing_2025_26"))
    assert coverage["events"] == [{"lpa_code": CODE, "kind": "coverage_changed"}]
    assert CODE in coverage["identity_comparison_incomplete_lpas"]
    assert compliance["events"] == [{"lpa_code": CODE, "kind": "compliance_changed"}]
    assert compliance["compliance_transitions"] == [{"lpa_code": CODE, "from": "published_on_time", "to": "missing_2025_26"}]
    quarantine_a = snap({"ordinal-1": pot()}, quarantined_funding_streams_json='["S106","S278"]')
    quarantine_b = snap({"ordinal-1": pot()}, quarantined_funding_streams_json='["S278","S106"]')
    assert not any(event["kind"] == "coverage_changed" for event in sync.compute_diff(quarantine_a, quarantine_b)["events"])


def test_missing_snapshot_citation_or_scope_never_claims_a_change():
    before = snap({"ordinal-1": pot()})
    unavailable = {"pots": {}, "lpas": {}, "compliance": {}, "available": False}
    bad = [snap({"ordinal-1": pot(page_number="9-1")}), snap({"ordinal-1": pot()}, needs_human_review=1),
           snap({"ordinal-1": pot()}, reporting_year="unknown", compliance_status=None),
           snap({"ordinal-1": pot(reporting_basis="cumulative")}),
           snap({"ordinal-1": pot(), "ordinal-2": pot(reporting_basis="cumulative")}),
           snap({"ordinal-1": pot(source_url="https://example.test/revised.pdf")})]
    assert sync.compute_diff(before, unavailable)["events"] == []
    assert sync.compute_diff(before, unavailable)["new_pots_count"] is None
    for current in bad:
        diff = sync.compute_diff(before, current)
        assert not any(event["kind"] == "index_details_changed" for event in diff["events"])
        assert CODE in diff["identity_comparison_incomplete_lpas"]


def test_mayoral_cil_and_unknown_amounts_are_incomplete():
    before = snap({"ordinal-1": pot()})
    bad = [pot(funding_stream="Mayoral_CIL"),
           pot(funding_stream="Borough_CIL", verbatim_row_label="Mayor of London CIL receipts"),
           pot(funding_stream="Borough_CIL", verbatim_row_label="Mayor's CIL receipts"),
           pot(funding_stream="Borough_CIL", verbatim_row_label="Mayoral_CIL receipts"),
           pot(funding_stream="Borough_CIL", table_ref="MCIL2"),
           pot(funding_stream="Borough_CIL", verbatim_row_label="Crossrail pass-through"),
           pot(funding_stream="Borough_CIL", verbatim_row_label="Elizabeth Line pass-through"),
           pot(funding_stream="Borough_CIL", verbatim_row_label="TfL pass-through"),
           pot(funding_stream="Borough_CIL", verbatim_row_label="Transport for London pass-through"),
           pot(funding_stream="Borough_CIL", description="TfL transfer is administered through the authority's dedicated borough transport infrastructure account as a pass-through"),
           pot(funding_stream="S278", description="Pass-through from TfL"), pot(amount_gbp=None)]
    for row in bad:
        diff = sync.compute_diff(before, snap({"ordinal-1": row}))
        assert diff["events"] == [] and CODE in diff["identity_comparison_incomplete_lpas"]
    assert not sync._mayoral_cil_row(pot(funding_stream="S106", description="TfL bus-stop improvements"))
