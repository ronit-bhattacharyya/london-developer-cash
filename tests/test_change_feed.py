"""Change-feed events use evidence and never treat ordinal pot IDs as identities."""

from __future__ import annotations

import copy
import json

import pytest
import scripts.daily_sync as sync

CODE = "E09000028"
SOURCE = "https://example.test/statement.pdf"


def lpa(status: str = "published_on_time") -> dict:
    return {
        "lpa_code": CODE,
        "lpa_name": "Southwark",
        "compliance_status": status,
        "reporting_year": "2025/26",
        "source_url": SOURCE,
        "needs_human_review": 0,
        "quarantined_funding_streams_json": "[]",
    }


def record(identity: str, status: str, amount: int, *, verified: bool = True, basis: str = "in_year") -> dict:
    return {
        "lpa_code": CODE, "lpa_name": "Southwark", "reporting_year": "2025/26", "funding_stream": "S106",
        "category": "cycling_active_travel", "status": status, "amount_gbp": amount,
        "reporting_basis": basis,
        "site_address": f"Route {identity}", "description": "Cycle route", "planning_ref": None,
        "source_url": SOURCE, "page_number": "4", "table_ref": "Table 1", "verbatim_row_label": f"Route {identity}",
        "stable_source_id": identity, "source_identity_verified": verified,
    }


def snapshot(rows: dict[str, dict], status: str = "published_on_time") -> dict:
    return {"pots": rows, "compliance": {CODE: status}, "lpas": {CODE: lpa(status)}, "available": True}


def test_verified_identity_events_keep_evidence_and_ignore_ordinal_reordering() -> None:
    old = snapshot({"001": record("A", "unallocated", 100), "002": record("B", "spent_in_year", 200)})
    new = snapshot({"002": record("A", "allocated_unspent", 150), "001": record("C", "unallocated", 300)})
    diff = sync.compute_diff(old, new)
    by_kind = {event["kind"]: event for event in diff["events"]}
    assert set(by_kind) == {"record_changed", "record_added", "record_removed"}
    changed = by_kind["record_changed"]
    assert set(changed["changed_fields"]) == {"status"}
    assert changed["before"]["status"] == "unallocated"
    assert changed["after"]["status"] == "allocated_unspent"
    assert changed["before"]["citation"]["source_url"] == SOURCE
    assert changed["after"]["citation"]["verbatim_row_label"] == "Route A"
    assert changed["amount_comparison"] == "unknown"
    assert changed["before"]["reporting_basis"] == changed["after"]["reporting_basis"] == "in_year"
    assert by_kind["record_removed"]["record"]["title"] == "Route B"
    assert by_kind["record_added"]["record"]["title"] == "Route C"
    assert all(event["reporting_year"] == "2025/26" for event in by_kind.values())
    assert diff["new_pots_count"] == 1 and diff["removed_pots_count"] == 1
    assert diff["new_pot_ids"] == []


def test_amount_events_require_matching_stream_status_basis_and_row_citations() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    comparable = snapshot({"001": record("A", "unallocated", 150)})
    event = sync.compute_diff(old, comparable)["events"]
    assert len(event) == 1 and event[0]["changed_fields"] == ["amount_gbp"]

    different_basis = record("A", "unallocated", 150, basis="cumulative")
    different_stream = record("A", "unallocated", 150)
    different_stream["funding_stream"] = "Borough_CIL"
    unknown_basis = record("A", "unallocated", 150, basis="not_reported")
    for changed in (different_basis, different_stream, unknown_basis):
        assert sync.compute_diff(old, snapshot({"001": changed}))["events"] == []

    no_row_citation = record("A", "unallocated", 150)
    no_row_citation["verbatim_row_label"] = ""
    assert sync.compute_diff(old, snapshot({"001": no_row_citation}))["events"] == []


def test_added_and_removed_records_without_usable_citations_are_suppressed() -> None:
    added = record("B", "unallocated", 300)
    added["verbatim_row_label"] = None
    add_diff = sync.compute_diff(
        snapshot({"001": record("A", "unallocated", 100)}),
        snapshot({"001": record("A", "unallocated", 100), "002": added}),
    )
    assert all(event["kind"] != "record_added" for event in add_diff["events"])
    assert CODE in add_diff["identity_comparison_incomplete_lpas"]

    removed = record("B", "unallocated", 300)
    removed["source_url"] = ""
    remove_diff = sync.compute_diff(
        snapshot({"001": record("A", "unallocated", 100), "002": removed}),
        snapshot({"001": record("A", "unallocated", 100)}),
    )
    assert all(event["kind"] != "record_removed" for event in remove_diff["events"])
    assert CODE in remove_diff["identity_comparison_incomplete_lpas"]


@pytest.mark.parametrize("field,value", [("page_number", "   "), ("page_number", 0), ("source_url", "javascript:alert(1)"), ("source_url", "not a URL")])
def test_record_citation_requires_a_page_and_http_source(field: str, value: object) -> None:
    row = record("A", "unallocated", 100)
    row[field] = value
    assert not sync._has_complete_row_citation(row)


def test_unverified_or_duplicate_identities_never_imply_record_changes() -> None:
    old = snapshot({"001": record("A", "unallocated", 100, verified=False)})
    new = snapshot({"001": record("A", "spent_in_year", 200, verified=False)})
    diff = sync.compute_diff(old, new)
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert diff["identity_comparison_incomplete_lpas"] == [CODE]
    assert diff["new_pots_count"] is None and diff["removed_pots_count"] is None

    old = snapshot({"001": record("A", "unallocated", 100), "002": record("A", "spent_in_year", 200)})
    new = snapshot({"001": record("A", "allocated_unspent", 150), "002": record("A", "spent_in_year", 200)})
    assert all(event["kind"] != "record_changed" for event in sync.compute_diff(old, new)["events"])


def test_unverified_fingerprint_includes_reporting_basis() -> None:
    old = snapshot({"001": record("A", "unallocated", 100, verified=False, basis="cumulative")})
    new = snapshot({"001": record("A", "unallocated", 100, verified=False, basis="in_year")})
    diff = sync.compute_diff(old, new)
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]


@pytest.mark.parametrize("metadata", [{"needs_human_review": None}, {"quarantined_funding_streams_json": "null"}, {"quarantined_funding_streams_json": "false"}, {"quarantined_funding_streams_json": "{}"}])
def test_missing_or_invalid_review_metadata_blocks_comparison(metadata: dict[str, object]) -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = copy.deepcopy(old)
    new["lpas"][CODE].update(metadata)
    diff = sync.compute_diff(old, new)
    assert diff["identity_comparison_incomplete_lpas"] == [CODE]
    assert not diff["record_counts_complete"]


@pytest.mark.parametrize("lpa_field,new_value", [("source_url", "https://example.test/updated.pdf"), ("reporting_year", "2024/25"), ("quarantined_funding_streams_json", "[\"S106\"]")])
def test_report_source_year_and_quarantine_changes_emit_coverage_event(lpa_field: str, new_value: str) -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = copy.deepcopy(old)
    new["lpas"][CODE][lpa_field] = new_value
    diff = sync.compute_diff(old, new)
    assert any(event["kind"] == "coverage_changed" for event in diff["events"])
    assert CODE in diff["identity_comparison_incomplete_lpas"]


def test_new_and_removed_authorities_emit_coverage_events() -> None:
    new_only = snapshot({}, "missing_2025_26")
    entered = sync.compute_diff({"pots": {}, "compliance": {}, "lpas": {}, "available": True}, new_only)
    assert any(event["kind"] == "coverage_changed" for event in entered["events"])
    assert CODE in entered["identity_comparison_incomplete_lpas"]

    removed = sync.compute_diff(new_only, {"pots": {}, "compliance": {}, "lpas": {}, "available": True})
    assert any(event["kind"] == "coverage_changed" for event in removed["events"])


def test_publication_repeated_unchanged_and_missing_scope() -> None:
    missing = snapshot({}, "missing_2025_26")
    published = snapshot({"001": record("A", "unallocated", 100, verified=False)})
    event = sync.compute_diff(missing, published)["events"]
    assert len(event) == 1 and event[0]["kind"] == "report_recorded"
    assert event[0]["lpa_name"] == "Southwark" and event[0]["source_url"] == SOURCE

    reordered = copy.deepcopy(published)
    reordered["pots"] = {"999": reordered["pots"]["001"]}
    unchanged = sync.compute_diff(published, reordered)
    assert unchanged["events"] == []
    assert unchanged["identity_comparison_incomplete_lpas"] == [CODE]
    assert unchanged["new_pots_count"] is None and unchanged["removed_pots_count"] is None
    assert sync.compute_diff(reordered, published)["events"] == []

    empty = snapshot({}, "missing_2025_26")
    empty_diff = sync.compute_diff(empty, empty)
    assert empty_diff["identity_comparison_incomplete_lpas"] == [CODE]
    assert empty_diff["new_pots_count"] is None and empty_diff["removed_pots_count"] is None

    quarantined = snapshot({}, "published_on_time")
    quarantined["lpas"][CODE]["needs_human_review"] = 1
    quarantined_diff = sync.compute_diff(quarantined, quarantined)
    assert quarantined_diff["identity_comparison_incomplete_lpas"] == [CODE]
    assert not quarantined_diff["record_counts_complete"]

    unavailable = snapshot({}, "missing_2025_26")
    result = sync.compute_diff(published, unavailable)
    assert [event["kind"] for event in result["events"]] == ["coverage_changed"]
    assert CODE in result["identity_comparison_incomplete_lpas"]
    assert not any(event["kind"] == "record_removed" for event in result["events"])


def test_changelog_write_is_atomic_and_pending_event_recovers_after_promotion(tmp_path, monkeypatch) -> None:
    changelog = tmp_path / "daily_changelog.json"
    changelog.write_text('[{"run_at_utc":"previous"}]', encoding="utf-8")
    original = changelog.read_bytes()
    real_replace = sync.os.replace

    def fail_replace(source, target):
        if target == changelog:
            raise OSError("simulated changelog replacement failure")
        real_replace(source, target)

    monkeypatch.setattr(sync.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated changelog"):
        sync.append_changelog(changelog, {"run_at_utc": "next"})
    assert changelog.read_bytes() == original

    monkeypatch.setattr(sync.os, "replace", real_replace)
    production = tmp_path / "lcc_search.db"
    production.write_bytes(b"promoted database bytes")
    entry = {"run_at_utc": "recovered", "diff": {"new_pots_count": 1}}
    pending = tmp_path / ".daily_changelog.pending.json"
    sync._atomic_write_json(
        pending, {"promoted_db_sha256": sync._file_sha256(production), "entry": entry}
    )
    sync.recover_pending_changelog(production, changelog, pending)
    history = json.loads(changelog.read_text(encoding="utf-8"))
    assert history[0] == entry and not pending.exists()


def test_invalid_changelog_is_rejected_without_overwriting_history(tmp_path) -> None:
    changelog = tmp_path / "daily_changelog.json"
    malformed = "{\"not\":\"a run list\"}"
    changelog.write_text(malformed, encoding="utf-8")
    with pytest.raises(ValueError, match="must contain a list"):
        sync._read_changelog_history(changelog)
    with pytest.raises(ValueError, match="must contain a list"):
        sync.append_changelog(changelog, {"run_at_utc": "next"})
    assert changelog.read_text(encoding="utf-8") == malformed

