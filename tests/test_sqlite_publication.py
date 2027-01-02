from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.sqlite_publication import (
    atomic_write_json,
    backup_snapshot,
    locked_live_target,
    open_read_snapshot,
    recover_pending_changelog,
    stamp_promotion_id,
)


def make_index(path: Path, run_id: str, value: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT); CREATE TABLE state (value TEXT);")
        conn.execute("INSERT INTO meta VALUES ('sync_promotion_id', ?)", (run_id,))
        conn.execute("INSERT INTO state VALUES (?)", (value,))
        conn.commit()


def test_backup_preserves_wal_reader_snapshot(tmp_path: Path) -> None:
    live, staged = tmp_path / "live.db", tmp_path / "stage.db"
    make_index(live, "old", "before")
    with closing(sqlite3.connect(live)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    make_index(staged, "old", "after")
    stamp_promotion_id(staged, "new")
    reader = sqlite3.connect(live)
    reader.execute("BEGIN")
    assert reader.execute("SELECT value FROM state").fetchone()[0] == "before"
    with open_read_snapshot(staged) as source, locked_live_target(live) as target:
        target.commit()
        backup_snapshot(source, target)
    assert reader.execute("SELECT value FROM state").fetchone()[0] == "before"
    reader.close()
    with closing(sqlite3.connect(live)) as conn:
        assert conn.execute("SELECT value FROM state").fetchone()[0] == "after"
        assert conn.execute("SELECT value FROM meta WHERE key='sync_promotion_id'").fetchone()[0] == "new"


def test_pending_recovery_restores_report_and_changelog_only_after_promotion(tmp_path: Path) -> None:
    production, changelog = tmp_path / "live.db", tmp_path / "daily_changelog.json"
    pending, report_path = tmp_path / ".pending.json", tmp_path / "last_eval_report.json"
    make_index(production, "run-1", "current")
    entry, report = {"sync_run_id": "run-1", "outcome": "completed", "diff": {"events": []}}, {"passed": True}
    atomic_write_json(pending, {"promotion_id": "run-1", "entry": entry, "report": report})
    recover_pending_changelog(production, changelog, pending, report_path)
    assert json.loads(changelog.read_text(encoding="utf-8"))[0] == entry
    assert json.loads(report_path.read_text(encoding="utf-8")) == report and not pending.exists()
    interrupted = {"sync_run_id": "run-2", "outcome": "completed", "diff": {"events": []}}
    atomic_write_json(pending, {"promotion_id": "run-2", "entry": interrupted})
    recover_pending_changelog(production, changelog, pending, report_path)
    history = json.loads(changelog.read_text(encoding="utf-8"))
    assert history[0]["outcome"] == "interrupted" and history[0]["diff"]["new_pots_count"] is None
    assert history[1] == entry and not pending.exists()
