"""Change-feed events use evidence and never treat ordinal pot IDs as identities."""

from __future__ import annotations

import copy
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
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
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert CODE in diff["identity_comparison_incomplete_lpas"]
    assert diff["new_pots_count"] is None and diff["removed_pots_count"] is None
    assert diff["new_pot_ids"] == []



def test_amount_changes_without_revision_specific_evidence_remain_generic() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    comparable = snapshot({"001": record("A", "unallocated", 150)})
    diff = sync.compute_diff(old, comparable)
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert CODE in diff["identity_comparison_incomplete_lpas"]

    different_basis = record("A", "unallocated", 150, basis="cumulative")
    different_stream = record("A", "unallocated", 150)
    different_stream["funding_stream"] = "Borough_CIL"
    unknown_basis = record("A", "unallocated", 150, basis="not_reported")
    for changed in (different_basis, different_stream, unknown_basis):
        diff = sync.compute_diff(old, snapshot({"001": changed}))
        assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
        assert CODE in diff["identity_comparison_incomplete_lpas"]

    no_row_citation = record("A", "unallocated", 150)
    no_row_citation["verbatim_row_label"] = ""
    no_citation = sync.compute_diff(old, snapshot({"001": no_row_citation}))
    assert [event["kind"] for event in no_citation["events"]] == ["index_details_changed"]
    assert CODE in no_citation["identity_comparison_incomplete_lpas"]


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


@pytest.mark.parametrize("field,value", [("page_number", "   "), ("page_number", 0), ("source_url", "javascript:alert(1)"), ("source_url", "not a URL"), ("source_url", "https://example.test:notaport/report.pdf")])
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
    assert [item["kind"] for item in event] == ["report_recorded", "index_details_changed"]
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
    assert [event["kind"] for event in result["events"]] == ["coverage_changed", "index_details_changed"]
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
    with sqlite3.connect(production) as conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    marker = "a" * 32
    sync._set_promotion_id(production, marker)
    entry = {"run_at_utc": "recovered", "sync_run_id": marker, "gates_passed": True,
             "outcome": "completed", "diff": {"new_pots_count": 1}}
    pending = tmp_path / ".daily_changelog.pending.json"
    sync._atomic_write_json(pending, {"promotion_id": marker, "entry": entry})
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



@pytest.mark.parametrize("page", ["0", "not_reported", "est. p.10", "1-0", "1-20", None, True])
def test_non_page_locators_cannot_support_monetary_evidence(page) -> None:
    row = record("A", "unallocated", 100)
    row["page_number"] = page
    assert not sync._has_complete_row_citation(row)
    assert sync._record_evidence(row)["amount_gbp"] is None


def test_valid_page_ranges_and_safe_http_sources() -> None:
    row = record("A", "unallocated", 100)
    row["page_number"] = "4–6"
    assert sync._has_complete_row_citation(row)
    for url in ("javascript:alert(1)", "https://user:secret@example.test/", "https://example.test/\nsecret"):
        row["source_url"] = url
        assert not sync._has_complete_row_citation(row)
        assert sync._safe_source_url(url) is None


def test_unknown_amount_or_basis_change_is_not_reported_as_unchanged() -> None:
    previous = record("A", "unallocated", 100)
    for amount, basis in ((None, "in_year"), (120, "cumulative"), (100, "cumulative")):
        current = record("A", "unallocated", 100, basis=basis)
        current["amount_gbp"] = amount
        diff = sync.compute_diff(snapshot({"001": previous}), snapshot({"001": current}))
        assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
        assert CODE in diff["identity_comparison_incomplete_lpas"]
        assert not diff["record_counts_complete"]


def test_a_pot_year_must_match_its_authority_report_year() -> None:
    past = record("A", "unallocated", 100)
    past["reporting_year"] = "2024/25"
    now = record("A", "unallocated", 150)
    now["reporting_year"] = "2024/25"
    diff = sync.compute_diff(snapshot({"001": past}), snapshot({"001": now}))
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert CODE in diff["identity_comparison_incomplete_lpas"]


def test_no_baseline_is_not_misreported_as_new_coverage() -> None:
    missing = {"pots": {}, "compliance": {}, "lpas": {}, "available": False}
    diff = sync.compute_diff(missing, snapshot({"001": record("A", "unallocated", 100)}))
    assert diff["events"] == [] and diff["baseline_available"] is False
    assert diff["new_pots_count"] is None
    assert diff["identity_comparison_incomplete_lpas"] == [CODE]


def test_coverage_metadata_changes_report_before_after_and_validated_sources() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = copy.deepcopy(old)
    new["lpas"][CODE].update(reporting_year="2026/27", source_url="javascript:alert(1)",
                             quarantined_funding_streams_json='["S106"]')
    event = next(event for event in sync.compute_diff(old, new)["events"] if event["kind"] == "coverage_changed")
    assert event["reporting_year"] == "2026/27" and event["source_url"] is None
    assert event["before"]["reporting_year"] == "2025/26"
    assert event["after"]["quarantined_funding_streams"] == ["S106"]
    assert event["after"]["source_url"] is None


def test_recovery_never_infers_promotion_from_identical_old_contents(tmp_path) -> None:
    production = tmp_path / "live.db"
    with sqlite3.connect(production) as conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    sync._set_promotion_id(production, "a" * 32)
    staged = tmp_path / "stage.db"
    shutil.copyfile(production, staged)
    sync._set_promotion_id(staged, "b" * 32)
    pending = tmp_path / "pending.json"
    history = tmp_path / "history.json"
    entry = {"run_at_utc": "new", "sync_run_id": "b" * 32, "gates_passed": True,
             "outcome": "completed", "diff": {"new_pots_count": 1}}
    sync._atomic_write_json(pending, {"promotion_id": "b" * 32, "entry": entry})
    sync.recover_pending_changelog(production, history, pending)
    actual = json.loads(history.read_text(encoding="utf-8"))
    assert len(actual) == 1 and actual[0]["outcome"] == "interrupted"
    assert actual[0]["production_promoted"] is None and actual[0]["diff"]["new_pots_count"] is None
    assert sync._get_promotion_id(production) == "a" * 32


def test_failure_logging_holds_refresh_lock_until_history_is_written(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    logging_failure, allow_log, second_started = threading.Event(), threading.Event(), threading.Event()
    call_count = 0
    real_append = sync.append_changelog

    def fake_run():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("private failure details")
        second_started.set()
        real_append(tmp_path / "data/daily_changelog.json", {"run_at_utc": "success", "outcome": "completed"})
        return 0

    def delayed_append(path, entry):
        logging_failure.set()
        assert allow_log.wait(3)
        real_append(path, entry)

    monkeypatch.setattr(sync, "_run_daily_refresh", fake_run)
    monkeypatch.setattr(sync, "append_changelog", delayed_append)
    first = threading.Thread(target=sync.main_recording_failures)
    second = threading.Thread(target=sync.main_recording_failures)
    first.start()
    assert logging_failure.wait(3)
    second.start()
    try:
        assert not second_started.wait(0.25)
    finally:
        allow_log.set()
        first.join(3)
        second.join(3)
    assert not first.is_alive() and not second.is_alive() and second_started.is_set()
    history = json.loads((tmp_path / "data/daily_changelog.json").read_text(encoding="utf-8"))
    assert {entry["outcome"] for entry in history} == {"completed", "failed"}
    assert "private failure details" not in json.dumps(history)


def test_failure_retention_does_not_evict_successes(tmp_path) -> None:
    history = tmp_path / "history.json"
    initial = [{"run_at_utc": str(number), "outcome": "failed"} for number in range(100)]
    initial.append({"run_at_utc": "success", "outcome": "completed"})
    history.write_text(json.dumps(initial), encoding="utf-8")
    sync.append_changelog(history, {"run_at_utc": "new-failure", "outcome": "failed"})
    rows = json.loads(history.read_text(encoding="utf-8"))
    assert any(row["run_at_utc"] == "success" for row in rows)
    assert sum(row["outcome"] == "failed" for row in rows) == 30


def test_unchanged_but_uncitable_or_unknown_amount_stays_incomplete() -> None:
    for amount, page in ((None, "4"), (100, "not_reported"), (float("nan"), "4"), ("100", "4")):
        row = record("A", "unallocated", 100)
        row.update(amount_gbp=amount, page_number=page)
        diff = sync.compute_diff(snapshot({"001": row}), snapshot({"001": dict(row)}))
        assert CODE in diff["identity_comparison_incomplete_lpas"]
        assert not diff["record_counts_complete"]
        assert sync._record_evidence(row)["amount_gbp"] is None


def test_unknown_or_reordered_coverage_metadata_is_not_fabricated_as_a_change() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = copy.deepcopy(old)
    old["lpas"][CODE]["quarantined_funding_streams_json"] = '["S106", "Borough_CIL"]'
    new["lpas"][CODE]["quarantined_funding_streams_json"] = '["Borough_CIL","S106"]'
    assert not any(event["kind"] == "coverage_changed" for event in sync.compute_diff(old, new)["events"])
    new["lpas"][CODE]["quarantined_funding_streams_json"] = None
    diff = sync.compute_diff(old, new)
    assert not any(event["kind"] == "coverage_changed" for event in diff["events"])
    assert any(event["kind"] == "coverage_metadata_unknown" and "quarantined_funding_streams" in event["changed_fields"] for event in diff["events"])
    assert CODE in diff["identity_comparison_incomplete_lpas"]


@pytest.mark.parametrize("gate_fails", [False, True])
def test_refresh_stamps_before_gates_and_never_promotes_a_failed_stage(tmp_path, monkeypatch, gate_fails) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "fixture.json").write_text("{}", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    live = data / "lcc_search.db"

    def make_index(path):
        conn = sqlite3.connect(path)
        try:
            conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                               "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);"
                               "CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);")
        finally:
            conn.close()

    make_index(live)
    sync._set_promotion_id(live, "a" * 32)
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync.sys, "argv", ["daily_sync", "--parsed-dir", "parsed"])
    seen = []

    def fake_step(cmd, label, cwd=None):
        seen.append(label)
        if label.startswith("Stage 2.3"):
            make_index(Path(cmd[cmd.index("--db") + 1]))
    def fake_gate(snapshot, _path, _golden, _report):
        seen.append("Stage 2.4")
        marker = snapshot.execute("SELECT value FROM meta WHERE key='sync_promotion_id'").fetchone()[0]
        assert marker not in (None, "a" * 32)
        if gate_fails:
            raise RuntimeError("private gate details")

    monkeypatch.setattr(sync, "run_retrieval_gates", fake_gate)
    monkeypatch.setattr(sync, "run_step", fake_step)
    result = sync.main_recording_failures()
    history = json.loads((data / "daily_changelog.json").read_text(encoding="utf-8"))
    assert any(label.startswith("Stage 2.4") for label in seen)
    if gate_fails:
        assert result == 1 and sync._get_promotion_id(live) == "a" * 32
        assert history[0]["outcome"] == "failed" and "private gate details" not in json.dumps(history)
    else:
        assert result == 0 and sync._get_promotion_id(live) == history[0]["sync_run_id"]
        assert history[0]["outcome"] == "completed" and history[0]["diff"]["baseline_available"]
    assert not (data / ".daily_changelog.pending.json").exists()


def test_old_index_without_identity_or_reporting_year_remains_readable(tmp_path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript("CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);"
                           "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);")
        conn.execute("INSERT INTO pots VALUES ('001', ?, 'unallocated', 100)", (CODE,))
        conn.execute("INSERT INTO lpas VALUES (?, 'published_on_time')", (CODE,))
        conn.commit()
    finally:
        conn.close()
    result = sync.snapshot_db_summary(path)
    assert result["pots"]["001"]["status"] == "unallocated"
    assert "stable_source_id" not in result["pots"]["001"]
    assert sync.compute_diff(result, result)["events"] == []


def test_recovery_preserves_pending_on_temporary_database_error(tmp_path, monkeypatch) -> None:
    pending = tmp_path / "pending.json"
    marker = "b" * 32
    entry = {"run_at_utc": "new", "sync_run_id": marker, "gates_passed": True,
             "outcome": "completed", "diff": {}}
    sync._atomic_write_json(pending, {"promotion_id": marker, "entry": entry})
    def unreadable(_):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(sync, "_get_promotion_id", unreadable)
    with pytest.raises(sqlite3.OperationalError):
        sync.recover_pending_changelog(tmp_path / "live.db", tmp_path / "history.json", pending)
    assert pending.exists() and not (tmp_path / "history.json").exists()


@pytest.mark.parametrize("field,value", [("status", None), ("status", "unverified"), ("status", "not_reported"),
                                          ("funding_stream", None), ("funding_stream", "unknown")])
def test_unknown_scope_cannot_create_comparable_amount_change(field, value) -> None:
    old = record("A", "unallocated", 100)
    new = dict(old, amount_gbp=200)
    old[field] = new[field] = value
    diff = sync.compute_diff(snapshot({"001": old}), snapshot({"001": new}))
    assert CODE in diff["identity_comparison_incomplete_lpas"]
    assert not any(event.get("amount_comparison") == "comparable" for event in diff["events"])
    assert not any("amount_gbp" in event.get("changed_fields", []) for event in diff["events"])


def test_unknown_previous_review_flag_does_not_claim_scope_change() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = snapshot({"001": record("A", "unallocated", 100)})
    old["lpas"][CODE]["needs_human_review"] = None
    diff = sync.compute_diff(old, new)
    assert CODE in diff["identity_comparison_incomplete_lpas"]
    assert not any(event["kind"] == "review_scope_changed" for event in diff["events"])


def test_extremely_long_page_range_is_not_a_citation() -> None:
    row = record("A", "unallocated", 100)
    row["page_number"] = "1-" + "9" * 5000
    assert not sync._has_complete_row_citation(row)


@pytest.mark.skipif(sync.os.name == "nt", reason="POSIX mode bits")
def test_changelog_preserves_reader_permissions(tmp_path) -> None:
    path = tmp_path / "history.json"
    path.write_text("[]", encoding="utf-8")
    path.chmod(0o640)
    sync.append_changelog(path, {"outcome": "completed"})
    assert path.stat().st_mode & 0o777 == 0o640


def test_each_refresh_builds_to_a_distinct_staging_path(tmp_path, monkeypatch) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "fixture.json").write_text("{}", encoding="utf-8")
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync.sys, "argv", ["daily_sync", "--parsed-dir", "parsed"])
    paths = []
    def fake_step(cmd, label, cwd=None):
        if label.startswith("Stage 2.3"):
            path = Path(cmd[cmd.index("--db") + 1])
            paths.append(path)
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
                conn.commit()
            finally:
                conn.close()
    def fail_gate(*_args):
        raise RuntimeError("gate failed")
    monkeypatch.setattr(sync, "run_retrieval_gates", fail_gate)
    monkeypatch.setattr(sync, "run_step", fake_step)
    assert sync.main_recording_failures() == 1
    assert sync.main_recording_failures() == 1
    assert len(paths) == 2 and paths[0] != paths[1]
    assert all(path.name.endswith(".staging.db") for path in paths)
    assert all(not path.exists() for path in paths)


def test_failed_promotion_records_one_outcome_and_retires_journal(tmp_path, monkeypatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    marker = "a" * 32
    pending = data / ".daily_changelog.pending.json"
    sync._atomic_write_json(pending, {"promotion_id": marker, "entry": {
        "run_at_utc": "attempt", "sync_run_id": marker, "gates_passed": True, "outcome": "completed", "diff": {}}})
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    def fail_promotion():
        raise sync.PromotionFailedError(marker)
    monkeypatch.setattr(sync, "_run_daily_refresh", fail_promotion)
    assert sync.main_recording_failures() == 1
    history = json.loads((data / "daily_changelog.json").read_text(encoding="utf-8"))
    assert len(history) == 1 and history[0]["sync_run_id"] == marker and history[0]["outcome"] == "failed"
    assert not pending.exists()


@pytest.mark.parametrize("field,new_value", [("source_url", "https://example.test/other.pdf"),
                                             ("planning_ref", "OTHER"), ("verbatim_row_label", "Other row")])
def test_changed_source_scope_never_claims_comparable_amount(field, new_value) -> None:
    old = record("A", "unallocated", 100)
    new = dict(old, amount_gbp=200)
    new[field] = new_value
    diff = sync.compute_diff(snapshot({"001": old}), snapshot({"001": new}))
    assert CODE in diff["identity_comparison_incomplete_lpas"]
    assert not any(event.get("amount_comparison") == "comparable" for event in diff["events"])
    assert not any("amount_gbp" in event.get("changed_fields", []) for event in diff["events"])


def test_added_record_with_unknown_scope_hides_amount_and_marks_incomplete() -> None:
    old = record("A", "unallocated", 100)
    added = record("B", "not_reported", 200)
    diff = sync.compute_diff(snapshot({"001": old}), snapshot({"001": old, "002": added}))
    assert CODE in diff["identity_comparison_incomplete_lpas"] and not diff["record_counts_complete"]
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]


def test_unknown_status_backfill_is_not_a_status_transition() -> None:
    old = record("A", "unallocated", 100)
    new = dict(old)
    old["status"] = None
    diff = sync.compute_diff(snapshot({"001": old}), snapshot({"001": new}))
    assert CODE in diff["identity_comparison_incomplete_lpas"]
    assert not any("status" in event.get("changed_fields", []) for event in diff["events"])
    assert any(event["kind"] == "index_details_changed" for event in diff["events"])


def test_orphan_pots_make_record_counts_incomplete() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = snapshot({"001": record("A", "unallocated", 100)})
    new["pots"]["orphan"] = dict(record("B", "unallocated", 100), lpa_code="UNKNOWN")
    diff = sync.compute_diff(old, new)
    assert "UNKNOWN" in diff["identity_comparison_incomplete_lpas"] and not diff["record_counts_complete"]


def test_invalid_changelog_rows_fail_preflight(tmp_path) -> None:
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"outcome": []}]), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid sync run"):
        sync._read_changelog_history(path)


def test_sqlite_backup_publishes_consistently_with_existing_wal_reader(tmp_path) -> None:
    from scripts.retrieval_engine import LCCRetrievalEngine

    live, stage = tmp_path / "live.db", tmp_path / "stage.db"
    def make_db(path, label, wal=False):
        conn = sqlite3.connect(path)
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('idf_json', '{}')")
        conn.execute("INSERT INTO meta VALUES ('version', ?)", (label,))
        conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", ("a" * 32,))
        conn.commit()
        conn.close()
    make_db(live, "old", wal=True)
    make_db(stage, "new", wal=True)
    reader = LCCRetrievalEngine(live, consistent_snapshot=True)
    try:
        assert reader.conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0] == "old"
        child = (
            "import sys; from pathlib import Path; import scripts.daily_sync as s; "
            "ctx=s._verified_staging_snapshot(Path(sys.argv[1]), 'a'*32); source=ctx.__enter__(); "
            "s._publish_snapshot(source, Path(sys.argv[2])); ctx.__exit__(None,None,None)"
        )
        completed = subprocess.run([sys.executable, "-c", child, str(stage), str(live)],
                                   cwd=sync.REPO_ROOT, capture_output=True, text=True, timeout=20)
        assert completed.returncode == 0, completed.stderr
        assert reader.conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0] == "old"
        fresh = LCCRetrievalEngine(live)
        try:
            assert fresh.conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0] == "new"
        finally:
            fresh.close()
    finally:
        reader.close()


def test_frozen_staged_snapshot_prevents_mutation_until_after_publication(tmp_path) -> None:
    stage = tmp_path / "stage.db"
    conn = sqlite3.connect(stage)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", ("a" * 32,))
    conn.commit()
    conn.close()
    with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
        writer = sqlite3.connect(stage, timeout=0.05)
        try:
            writer.execute("UPDATE meta SET value = 'changed' WHERE key = 'sync_promotion_id'")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.commit()
            writer.rollback()
        finally:
            writer.close()
        destination = tmp_path / "live.db"
        sync._publish_snapshot(snapshot, destination)
        assert sync._get_promotion_id(destination) == "a" * 32


@pytest.mark.parametrize("committed", [False, True])
def test_uncertain_backup_outcome_keeps_journal_until_recovery(tmp_path, monkeypatch, committed) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "fixture.json").write_text("{}", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    live = data / "lcc_search.db"
    def make_index(path):
        conn = sqlite3.connect(path)
        try:
            conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                               "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);"
                               "CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);")
        finally:
            conn.close()
    make_index(live)
    sync._set_promotion_id(live, "a" * 32)
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync.sys, "argv", ["daily_sync", "--parsed-dir", "parsed"])
    def fake_step(cmd, label, cwd=None):
        if label.startswith("Stage 2.3"):
            make_index(Path(cmd[cmd.index("--db") + 1]))
    monkeypatch.setattr(sync, "run_step", fake_step)
    monkeypatch.setattr(sync, "run_retrieval_gates", lambda *_args: None)
    real_publish = sync._publish_snapshot
    def uncertain(snapshot, destination, **kwargs):
        if committed:
            real_publish(snapshot, destination, **kwargs)
        raise OSError("simulated interrupted publication")
    monkeypatch.setattr(sync, "_publish_snapshot", uncertain)
    assert sync.main_recording_failures() == 1
    pending = data / ".daily_changelog.pending.json"
    history = data / "daily_changelog.json"
    assert pending.exists() and not history.exists()
    sync.recover_pending_changelog(live, history, pending)
    result = json.loads(history.read_text(encoding="utf-8"))
    assert len(result) == 1
    assert result[0]["outcome"] == ("completed" if committed else "interrupted")
    assert not pending.exists()


def test_abandoned_stage_reclamation_waits_for_builder_lease(tmp_path) -> None:
    marker = "b" * 32
    stage = tmp_path / f"lcc_search.{marker}.staging.db"
    lease = tmp_path / f".lcc-stage-{marker}.lock"
    unleased = tmp_path / f"lcc_search.{'c' * 32}.staging.db"
    unleased.write_text("legacy", encoding="utf-8")
    child_code = (
        "import sys; from pathlib import Path; import scripts.daily_sync as s; "
        "ctx=s._exclusive_refresh_lock(Path(sys.argv[1])); ctx.__enter__(); "
        "Path(sys.argv[2]).write_text('building'); print('ready',flush=True); "
        "sys.stdin.readline(); ctx.__exit__(None,None,None)"
    )
    process = subprocess.Popen([sys.executable, "-c", child_code, str(lease), str(stage)], cwd=sync.REPO_ROOT,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
        sync._reclaim_abandoned_staging_files(tmp_path)
        assert stage.exists() and unleased.exists()
    finally:
        process.communicate(input="finish\n", timeout=10)
    assert process.returncode == 0
    sync._reclaim_abandoned_staging_files(tmp_path)
    assert not stage.exists() and not lease.exists()
    assert unleased.exists()


def test_staging_cleanup_failure_does_not_replace_completed_outcome(tmp_path, monkeypatch) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "fixture.json").write_text("{}", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    live = data / "lcc_search.db"
    def make_index(path):
        conn = sqlite3.connect(path)
        try:
            conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                               "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);"
                               "CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);")
        finally:
            conn.close()
    make_index(live)
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync.sys, "argv", ["daily_sync", "--parsed-dir", "parsed"])
    def fake_step(cmd, label, cwd=None):
        if label.startswith("Stage 2.3"):
            make_index(Path(cmd[cmd.index("--db") + 1]))
    monkeypatch.setattr(sync, "run_step", fake_step)
    monkeypatch.setattr(sync, "run_retrieval_gates", lambda *_args: None)
    real_unlink = Path.unlink
    def deny_stage(path, *args, **kwargs):
        if path.name.endswith(".staging.db"):
            raise PermissionError("simulated cleanup error")
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", deny_stage)
    assert sync.main_recording_failures() == 0
    history = json.loads((data / "daily_changelog.json").read_text(encoding="utf-8"))
    assert len(history) == 1 and history[0]["outcome"] == "completed"
    assert sync._get_promotion_id(live) == history[0]["sync_run_id"]


def test_busy_staged_wal_is_not_frozen_until_reader_releases(tmp_path) -> None:
    stage = tmp_path / "stage.db"
    writer = sqlite3.connect(stage)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    writer.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", ("a" * 32,))
    writer.commit()
    reader = sqlite3.connect(stage)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM meta").fetchall()
        writer.execute("INSERT INTO meta VALUES ('other', 'new')")
        writer.commit()
        with pytest.raises((RuntimeError, sqlite3.OperationalError)):
            with sync._verified_staging_snapshot(stage, "a" * 32):
                pass
    finally:
        reader.close()
        writer.close()
    with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
        assert snapshot.execute("SELECT value FROM meta WHERE key='other'").fetchone()[0] == "new"


def test_busy_destination_preserves_previous_database(tmp_path) -> None:
    live, stage = tmp_path / "live.db", tmp_path / "stage.db"
    for path, marker in ((live, "old"), (stage, "a" * 32)):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", (marker,))
        conn.commit()
        conn.close()
    child_code = ("import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN EXCLUSIVE'); "
                  "print('ready',flush=True); sys.stdin.readline(); db.rollback(); db.close()")
    process = subprocess.Popen([sys.executable, "-c", child_code, str(live)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
        with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
            with pytest.raises((TimeoutError, sqlite3.OperationalError)):
                sync._publish_snapshot(snapshot, live, timeout=0.1)
    finally:
        process.communicate(input="finish\n", timeout=10)
    assert process.returncode == 0
    assert sync._get_promotion_id(live) == "old"


def test_uninitialized_first_publication_is_an_unavailable_baseline(tmp_path) -> None:
    live = tmp_path / "live.db"
    conn = sqlite3.connect(live)
    conn.close()
    baseline = sync.snapshot_db_summary(live)
    assert baseline["available"] is False and baseline["pots"] == {}
    assert sync._get_promotion_id(live) is None
    malformed = sqlite3.connect(live)
    malformed.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    malformed.close()
    with pytest.raises(ValueError, match="incomplete schema"):
        sync.snapshot_db_summary(live)


def test_record_changes_with_incompatible_scope_are_generic() -> None:
    original = record("A", "unallocated", 100)
    changed = dict(original, status="allocated_unspent", reporting_basis="cumulative")
    diff = sync.compute_diff(snapshot({"001": original}), snapshot({"001": changed}))
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert CODE in diff["identity_comparison_incomplete_lpas"]


def test_hot_rollback_journal_is_recovered_before_reading_promotion_id(tmp_path) -> None:
    live = tmp_path / "live.db"
    conn = sqlite3.connect(live)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", ("a" * 32,))
    conn.execute("CREATE TABLE pages (data TEXT)")
    conn.executemany("INSERT INTO pages VALUES (?)", [("x" * 4000,) for _ in range(500)])
    conn.commit()
    conn.close()
    code = ("import os,sqlite3,sys; db=sqlite3.connect(sys.argv[1]); "
            "db.execute('PRAGMA cache_size=5'); db.execute('BEGIN IMMEDIATE'); "
            "db.execute(\"UPDATE meta SET value = 'b' WHERE key='sync_promotion_id'\"); "
            "db.execute(\"UPDATE pages SET data = 'changed'\"); os._exit(0)")
    child = subprocess.run([sys.executable, "-c", code, str(live)], capture_output=True, text=True, timeout=20)
    assert child.returncode == 0, child.stderr
    journal = Path(str(live) + "-journal")
    assert journal.exists() and journal.stat().st_size > 0
    assert sync._get_promotion_id(live) == "a" * 32
    check = sqlite3.connect(live)
    try:
        assert check.execute("SELECT COUNT(*) FROM pages WHERE data='changed'").fetchone()[0] == 0
    finally:
        check.close()


@pytest.mark.skipif(sync.os.name == "nt", reason="Windows prevents replacing an open SQLite file")
def test_gate_summary_and_publication_use_held_snapshot_after_path_swap(tmp_path) -> None:
    from scripts.retrieval_engine import build_index

    root = sync.REPO_ROOT
    stage = tmp_path / "stage.db"
    build_index(root / "sample_data/parsed", root / "config/london_lpas.csv",
                root / "config/lcc_danger_hotspots_2026.json", stage)
    sync._set_promotion_id(stage, "a" * 32)
    replacement = tmp_path / "replacement.db"
    shutil.copyfile(stage, replacement)
    altered = sqlite3.connect(replacement)
    altered.execute("DELETE FROM pots")
    altered.commit()
    altered.close()
    with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
        expected_count = len(sync.snapshot_connection_summary(snapshot)["pots"])
        sync.os.replace(stage, tmp_path / "held.db")
        sync.os.replace(replacement, stage)
        sync.run_retrieval_gates(snapshot, stage, root / "eval/golden_queries_fixtures.json", tmp_path / "report.json")
        assert len(sync.snapshot_connection_summary(snapshot)["pots"]) == expected_count > 0
        published = tmp_path / "live.db"
        sync._publish_snapshot(snapshot, published)
        assert len(sync.snapshot_db_summary(published)["pots"]) == expected_count


def test_rollback_mode_reader_can_delay_publication_without_changing_live_index(tmp_path) -> None:
    live, stage = tmp_path / "live.db", tmp_path / "stage.db"
    for path, marker in ((live, "old"), (stage, "a" * 32)):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", (marker,))
        conn.commit()
        conn.close()
    child_code = ("import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN'); "
                  "db.execute('SELECT * FROM meta').fetchall(); print('ready',flush=True); "
                  "sys.stdin.readline(); db.close()")
    process = subprocess.Popen([sys.executable, "-c", child_code, str(live)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
        with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
            with pytest.raises((TimeoutError, sqlite3.OperationalError)):
                sync._publish_snapshot(snapshot, live, timeout=0.1)
    finally:
        process.communicate(input="finish\n", timeout=10)
    assert process.returncode == 0 and sync._get_promotion_id(live) == "old"
    with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
        sync._publish_snapshot(snapshot, live)
    assert sync._get_promotion_id(live) == "a" * 32


def test_interrupted_first_backup_can_retry_without_fake_baseline(tmp_path, monkeypatch) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "fixture.json").write_text("{}", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    live = data / "lcc_search.db"
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync.sys, "argv", ["daily_sync", "--parsed-dir", "parsed"])
    def fake_step(cmd, label, cwd=None):
        if label.startswith("Stage 2.3"):
            conn = sqlite3.connect(Path(cmd[cmd.index("--db") + 1]))
            try:
                conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                                   "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);"
                                   "CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);")
            finally:
                conn.close()
    monkeypatch.setattr(sync, "run_step", fake_step)
    monkeypatch.setattr(sync, "run_retrieval_gates", lambda *_args: None)
    real_publish = sync._publish_snapshot
    def interrupted(_source, destination, **_kwargs):
        # The locked destination exists but no backup has committed.
        assert destination.exists()
        raise OSError("interrupted first publication")
    monkeypatch.setattr(sync, "_publish_snapshot", interrupted)
    assert sync.main_recording_failures() == 1
    assert live.exists() and (data / ".daily_changelog.pending.json").exists()
    monkeypatch.setattr(sync, "_publish_snapshot", real_publish)
    assert sync.main_recording_failures() == 0
    history = json.loads((data / "daily_changelog.json").read_text(encoding="utf-8"))
    assert [item["outcome"] for item in history] == ["completed", "interrupted"]
    assert history[0]["diff"]["baseline_available"] is False


def test_id_replacement_across_reporting_bases_does_not_claim_additions_or_removals() -> None:
    anchor = record("A", "unallocated", 100)
    old = record("B", "unallocated", 200, basis="cumulative")
    new = record("C", "unallocated", 200, basis="in_year")
    diff = sync.compute_diff(snapshot({"001": anchor, "002": old}), snapshot({"001": anchor, "003": new}))
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert diff["new_pots_count"] is None and diff["removed_pots_count"] is None
    assert CODE in diff["identity_comparison_incomplete_lpas"]


@pytest.mark.parametrize("old_has_row,new_has_row", [(True, False), (False, True)])
def test_empty_to_populated_index_emits_only_generic_change(old_has_row, new_has_row) -> None:
    row = record("A", "unallocated", 100)
    old = snapshot({"001": row} if old_has_row else {})
    new = snapshot({"001": row} if new_has_row else {})
    diff = sync.compute_diff(old, new)
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert CODE in diff["identity_comparison_incomplete_lpas"]
    assert diff["new_pots_count"] is None and diff["removed_pots_count"] is None


def test_stable_scoped_review_reports_generic_index_change_without_amounts() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = snapshot({"001": record("A", "unallocated", 200)})
    for snap in (old, new):
        snap["lpas"][CODE]["needs_human_review"] = 1
        snap["lpas"][CODE]["quarantined_funding_streams_json"] = '["Borough_CIL"]'
    diff = sync.compute_diff(old, new)
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert "amount_gbp" not in json.dumps(diff["events"])
    assert diff["new_pots_count"] is None


def test_wal_page_size_mismatch_fails_with_actionable_error(tmp_path) -> None:
    live, stage = tmp_path / "live.db", tmp_path / "stage.db"
    conn = sqlite3.connect(live)
    conn.execute("PRAGMA page_size=8192")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', 'old')")
    conn.commit()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    conn = sqlite3.connect(stage)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", ("a" * 32,))
    conn.commit()
    conn.close()
    with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
        with pytest.raises(RuntimeError, match="page size.*matching"):
            sync._publish_snapshot(snapshot, live)
    assert sync._get_promotion_id(live) == "old"


def test_incompatible_period_record_edit_still_emits_generic_index_change() -> None:
    old_row = record("A", "unallocated", 100)
    new_row = dict(old_row, amount_gbp=150, reporting_year="2024/25")
    old_row["reporting_year"] = "2024/25"
    diff = sync.compute_diff(snapshot({"001": old_row}), snapshot({"001": new_row}))
    assert [event["kind"] for event in diff["events"]] == ["index_details_changed"]
    assert "amount_gbp" not in json.dumps(diff["events"])
    assert CODE in diff["identity_comparison_incomplete_lpas"]


@pytest.mark.parametrize("link_kind", ["hardlink", "symlink"])
def test_transactional_publication_refuses_linked_live_database(tmp_path, link_kind) -> None:
    original, alias, stage = tmp_path / "original.db", tmp_path / "live.db", tmp_path / "stage.db"
    for path, marker in ((original, "old"), (stage, "a" * 32)):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", (marker,))
        conn.commit()
        conn.close()
    if link_kind == "hardlink":
        sync.os.link(original, alias)
    else:
        try:
            alias.symlink_to(original)
        except OSError:
            pytest.skip("symbolic links unavailable")
    with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
        with pytest.raises(sync.UnsafeDestinationError, match="linked"):
            sync._publish_snapshot(snapshot, alias)
    assert sync._get_promotion_id(original) == "old"


def test_unavailable_source_metadata_is_reported_without_claiming_withdrawal() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = copy.deepcopy(old)
    new["lpas"][CODE]["source_url"] = None
    diff = sync.compute_diff(old, new)
    assert any(event["kind"] == "coverage_metadata_unknown" and "source_url" in event["changed_fields"] for event in diff["events"])
    assert not any(event["kind"] == "coverage_changed" for event in diff["events"])


def test_failed_gate_is_recorded_as_failed_gate(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    def fail():
        raise sync.GateFailureError("gate failed")
    monkeypatch.setattr(sync, "_run_daily_refresh", fail)
    assert sync.main_recording_failures() == 1
    history = json.loads((tmp_path / "data/daily_changelog.json").read_text(encoding="utf-8"))
    assert history[0]["outcome"] == "failed" and history[0]["gates_passed"] is False


def test_recovery_refuses_hardlinked_live_database_before_opening_it(tmp_path) -> None:
    original = tmp_path / "original.db"
    alias = tmp_path / "live.db"
    conn = sqlite3.connect(original)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", ("a" * 32,))
    conn.commit()
    conn.close()
    sync.os.link(original, alias)
    pending = tmp_path / "pending.json"
    sync._atomic_write_json(pending, {"promotion_id": "b" * 32, "entry": {
        "run_at_utc": "attempt", "sync_run_id": "b" * 32, "outcome": "completed", "gates_passed": True, "diff": {}}})
    with pytest.raises(sync.UnsafeDestinationError):
        sync.recover_pending_changelog(alias, tmp_path / "history.json", pending)
    assert pending.exists() and not (tmp_path / "history.json").exists()
    assert sync._get_promotion_id(original) == "a" * 32


def test_identical_invalid_authority_sources_do_not_prove_complete_comparison() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    new = copy.deepcopy(old)
    for snap in (old, new):
        snap["lpas"][CODE]["source_url"] = "https://example.test:notaport/report.pdf"
    diff = sync.compute_diff(old, new)
    assert not diff["record_counts_complete"]
    assert CODE in diff["identity_comparison_incomplete_lpas"]


def test_known_coverage_metadata_is_reported_without_claiming_funding_change() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)})
    old["lpas"][CODE]["source_url"] = None
    new = copy.deepcopy(old)
    new["lpas"][CODE]["source_url"] = SOURCE
    diff = sync.compute_diff(old, new)
    assert any(event["kind"] == "coverage_metadata_available" and "source_url" in event["changed_fields"] for event in diff["events"])
    assert not any(event["kind"] == "coverage_changed" for event in diff["events"])


def test_readonly_live_index_fails_before_pending_publication(tmp_path, monkeypatch, capsys) -> None:
    data = tmp_path / "data"
    data.mkdir()
    live = data / "lcc_search.db"
    conn = sqlite3.connect(live)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    live.chmod(0o444)
    try:
        monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(sync.sys, "argv", ["daily_sync"])
        assert sync.main_recording_failures() == 1
        assert not (data / ".daily_changelog.pending.json").exists()
        assert "must be writable" in capsys.readouterr().err
        history = json.loads((data / "daily_changelog.json").read_text(encoding="utf-8"))
        assert history[0]["outcome"] == "failed" and "must be writable" not in json.dumps(history)
    finally:
        live.chmod(0o666)


def test_preflight_error_detail_is_written_only_to_operator_logs(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    def fail():
        raise sync.PromotionFailedError("a" * 32, "WAL page size mismatch; rebuild with matching page sizes")
    monkeypatch.setattr(sync, "_run_daily_refresh", fail)
    assert sync.main_recording_failures() == 1
    assert "page size mismatch" in capsys.readouterr().err
    history = json.loads((tmp_path / "data/daily_changelog.json").read_text(encoding="utf-8"))
    assert history[0]["gates_passed"] is True and "page size mismatch" not in json.dumps(history)


def test_cli_preserves_page_size_diagnosis_without_public_error_details(tmp_path, monkeypatch, capsys) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "fixture.json").write_text("{}", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    live = data / "lcc_search.db"
    def make_index(path, page_size):
        conn = sqlite3.connect(path)
        try:
            conn.execute(f"PRAGMA page_size={page_size}")
            conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                               "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);"
                               "CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);")
            conn.commit()
            if page_size == 8192:
                conn.execute("PRAGMA journal_mode=WAL")
        finally:
            conn.close()
    make_index(live, 8192)
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync.sys, "argv", ["daily_sync", "--parsed-dir", "parsed"])
    def fake_step(cmd, label, cwd=None):
        if label.startswith("Stage 2.3"):
            make_index(Path(cmd[cmd.index("--db") + 1]), 4096)
    monkeypatch.setattr(sync, "run_step", fake_step)
    monkeypatch.setattr(sync, "run_retrieval_gates", lambda *_args: None)
    assert sync.main_recording_failures() == 1
    logs = capsys.readouterr().err
    assert "page size is 8192" in logs and "matching page sizes" in logs
    history = json.loads((data / "daily_changelog.json").read_text(encoding="utf-8"))
    assert history[0]["gates_passed"] is True and "8192" not in json.dumps(history)
    assert not (data / ".daily_changelog.pending.json").exists()


def test_pending_success_is_recovered_before_new_write_preflight(tmp_path, monkeypatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    live = data / "lcc_search.db"
    conn = sqlite3.connect(live)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    marker = "a" * 32
    sync._set_promotion_id(live, marker)
    pending = data / ".daily_changelog.pending.json"
    sync._atomic_write_json(pending, {"promotion_id": marker, "entry": {
        "run_at_utc": "previous", "sync_run_id": marker, "outcome": "completed", "gates_passed": True, "diff": {}}})
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sync.sys, "argv", ["daily_sync"])
    def busy(_path):
        raise sync.PublicationPreflightError("another writer is active")
    monkeypatch.setattr(sync, "_check_live_writable", busy)
    assert sync.main_recording_failures() == 1
    history = json.loads((data / "daily_changelog.json").read_text(encoding="utf-8"))
    assert any(item.get("sync_run_id") == marker and item["outcome"] == "completed" for item in history)
    assert not pending.exists()


def test_status_changes_across_report_years_do_not_imply_same_report_transition() -> None:
    old = snapshot({"001": record("A", "unallocated", 100)}, "missing_2025_26")
    new = snapshot({"001": record("A", "unallocated", 100)}, "published_on_time")
    old["lpas"][CODE]["reporting_year"] = "2024/25"
    diff = sync.compute_diff(old, new)
    assert diff["compliance_transitions"] == []
    assert not any(event["kind"] == "report_recorded" for event in diff["events"])
    coverage = next(event for event in diff["events"] if event["kind"] == "coverage_changed")
    assert coverage["before"]["reporting_year"] == "2024/25"
    assert coverage["after"]["reporting_year"] == "2025/26"


def test_empty_authority_rosters_do_not_claim_complete_zero_counts() -> None:
    empty = {"pots": {}, "lpas": {}, "compliance": {}, "available": True}
    diff = sync.compute_diff(empty, empty)
    assert not diff["record_counts_complete"]
    assert diff["new_pots_count"] is None and diff["removed_pots_count"] is None


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_live_lock_binds_baseline_to_publication_and_blocks_other_writers(tmp_path, journal_mode) -> None:
    live, stage = tmp_path / "live.db", tmp_path / "stage.db"
    def make_index(path, marker):
        conn = sqlite3.connect(path)
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
        conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                           "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);"
                           "CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);")
        conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", (marker,))
        conn.commit()
        conn.close()
    make_index(live, "old")
    make_index(stage, "a" * 32)
    writer = sqlite3.connect(live)
    writer.execute("INSERT INTO lpas VALUES ('LATE', 'published_on_time')")
    writer.commit()
    writer.close()
    child_code = ("import sqlite3,sys; db=sqlite3.connect(sys.argv[1],timeout=.2); "
                  "db.execute(\"INSERT INTO lpas VALUES ('OTHER','published_on_time')\"); db.commit()")
    with sync._verified_staging_snapshot(stage, "a" * 32) as snapshot:
        with sync._locked_live_target(live, timeout=1) as (target, baseline):
            assert "LATE" in baseline["lpas"]
            child = subprocess.run([sys.executable, "-c", child_code, str(live)], capture_output=True, text=True, timeout=5)
            assert child.returncode != 0 and "locked" in child.stderr.lower()
            sync._publish_snapshot(snapshot, live, target=target)
    assert sync._get_promotion_id(live) == "a" * 32


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_live_lock_waits_for_existing_readers_without_changing_index(tmp_path, journal_mode) -> None:
    live = tmp_path / "live.db"
    conn = sqlite3.connect(live)
    conn.execute(f"PRAGMA journal_mode={journal_mode}")
    conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                       "CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT);"
                       "CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, status TEXT, amount_gbp REAL);")
    conn.execute("INSERT INTO meta VALUES ('sync_promotion_id','old')")
    conn.commit()
    conn.close()
    child_code = ("import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN'); "
                  "db.execute('SELECT * FROM meta').fetchall(); print('ready',flush=True); "
                  "sys.stdin.readline(); db.close()")
    process = subprocess.Popen([sys.executable, "-c", child_code, str(live)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with sync._locked_live_target(live, timeout=0.1):
                pass
    finally:
        process.communicate(input="finish\n", timeout=10)
    assert process.returncode == 0 and sync._get_promotion_id(live) == "old"
