from __future__ import annotations

import json
import sqlite3

from scripts.sqlite_publication import (
    atomic_write_json,
    backup_snapshot,
    locked_live_target,
    open_read_snapshot,
    recover_pending_changelog,
    stamp_promotion_id,
)


def make_index(path, run_id, value):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE state (value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", (run_id,))
        conn.execute("INSERT INTO state VALUES (?)", (value,))


def test_backup_publishes_a_consistent_snapshot_while_wal_reader_keeps_old_view(tmp_path):
    live, staged = tmp_path / "live.db", tmp_path / "stage.db"
    make_index(live, "old", "before")
    with sqlite3.connect(live) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    make_index(staged, "new", "after")
    reader = sqlite3.connect(live)
    reader.execute("BEGIN")
    assert reader.execute("SELECT value FROM state").fetchone()[0] == "before"

    with open_read_snapshot(staged) as source, locked_live_target(live) as target:
        target.execute("SELECT value FROM state").fetchone()
        target.commit()
        backup_snapshot(source, target)

    assert reader.execute("SELECT value FROM state").fetchone()[0] == "before"
    reader.close()
    with sqlite3.connect(live) as conn:
        assert conn.execute("SELECT value FROM state").fetchone()[0] == "after"
        assert conn.execute("SELECT value FROM meta WHERE key='sync_promotion_id'").fetchone()[0] == "new"


def test_pending_changelog_recovers_only_for_the_published_promotion(tmp_path):
    production, changelog = tmp_path / "live.db", tmp_path / "daily_changelog.json"
    pending = tmp_path / ".daily_changelog.pending.json"
    make_index(production, "run-1", "current")
    success = {"sync_run_id": "run-1", "outcome": "completed", "diff": {"events": []}}
    atomic_write_json(pending, {"promotion_id": "run-1", "entry": success})
    recover_pending_changelog(production, changelog, pending)
    assert json.loads(changelog.read_text(encoding="utf-8"))[0] == success
    assert not pending.exists()

    interrupted = {"sync_run_id": "run-2", "outcome": "completed", "diff": {"events": []}}
    atomic_write_json(pending, {"promotion_id": "run-2", "entry": interrupted})
    recover_pending_changelog(production, changelog, pending)
    history = json.loads(changelog.read_text(encoding="utf-8"))
    assert history[0]["outcome"] == "interrupted"
    assert history[0]["diff"]["new_pots_count"] is None
    assert history[1] == success
    assert not pending.exists()


def test_promotion_marker_is_stored_in_staged_index(tmp_path):
    staged = tmp_path / "stage.db"
    make_index(staged, "old", "value")
    stamp_promotion_id(staged, "new")
    with sqlite3.connect(staged) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='sync_promotion_id'").fetchone()[0] == "new"
