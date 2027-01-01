"""Change-feed events use evidence and never treat ordinal pot IDs as identities."""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path

import pytest
import scripts.daily_sync as sync

CODE = "E09000028"
SOURCE = "https://example.test/statement.pdf"


def lpa(status: str = "published_on_time") -> dict:
    return {
        "lpa_code": CODE,
        "lpa_name": "Southwark",
        "compliance_status": status,
        "source_url": SOURCE,
        "needs_human_review": 0,
        "quarantined_funding_streams_json": "[]",
    }


def record(identity: str, status: str, amount: int, *, verified: bool = True) -> dict:
    return {
        "lpa_code": CODE, "lpa_name": "Southwark", "reporting_year": "2025/26", "funding_stream": "S106",
        "category": "cycling_active_travel", "status": status, "amount_gbp": amount,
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
    assert set(changed["changed_fields"]) == {"status", "amount_gbp"}
    assert changed["before"]["status"] == "unallocated"
    assert changed["after"]["status"] == "allocated_unspent"
    assert changed["before"]["citation"]["source_url"] == SOURCE
    assert changed["after"]["citation"]["verbatim_row_label"] == "Route A"
    assert by_kind["record_removed"]["record"]["title"] == "Route B"
    assert by_kind["record_added"]["record"]["title"] == "Route C"
    assert all(event["reporting_year"] == "2025/26" for event in by_kind.values())
    assert diff["new_pots_count"] == 1 and diff["removed_pots_count"] == 1
    assert diff["new_pot_ids"] == []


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
    assert unchanged["identity_comparison_incomplete_lpas"] == []
    assert unchanged["new_pots_count"] == 0 and unchanged["removed_pots_count"] == 0
    assert sync.compute_diff(reordered, published)["events"] == []

    unavailable = snapshot({}, "missing_2025_26")
    result = sync.compute_diff(published, unavailable)
    assert [event["kind"] for event in result["events"]] == ["coverage_changed"]
    assert CODE in result["identity_comparison_incomplete_lpas"]
    assert not any(event["kind"] == "record_removed" for event in result["events"])


def test_old_index_without_identity_or_reporting_year_remains_readable(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);"
                           "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);")
        conn.execute("INSERT INTO pots VALUES ('001', ?, 'unallocated', 100)", (CODE,))
        conn.execute("INSERT INTO lpas VALUES (?, 'published_on_time')", (CODE,))
    result = sync.snapshot_db_summary(path)
    assert result["pots"]["001"]["status"] == "unallocated"
    assert "stable_source_id" not in result["pots"]["001"]
    assert sync.compute_diff(result, result)["events"] == []


def test_failed_refresh_is_recorded_without_fabricating_a_successful_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)

    def fail() -> int:
        raise RuntimeError("retrieval gate failed")

    monkeypatch.setattr(sync, "main", fail)
    assert sync.main_recording_failures() == 1
    history = json.loads((tmp_path / "data/daily_changelog.json").read_text(encoding="utf-8"))
    assert history[0]["outcome"] == "failed"
    assert history[0]["gates_passed"] is None
    assert history[0]["diff"] == {}
    assert "retrieval gate failed" in history[0]["error"]
