"""Tests for multi-artifact immutable generation publication and atomic pointer resolution."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
import scripts.atomic_generation as ag
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_fixture_db(db_path: Path) -> None:
    build_index(REPO_ROOT / "sample_data" / "parsed", REPO_ROOT / "config" / "london_lpas.csv", REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json", db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")


def test_publish_generation_flips_atomically_prunes_and_serves_consistent_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir, staging_db, report = tmp_path / "data", tmp_path / "staging.db", tmp_path / "report.json"
    data_dir.mkdir()
    _build_fixture_db(staging_db)
    report.write_text('{"all_gates_passed": true}', encoding="utf-8")
    monkeypatch.setattr(api_main, "DB_PATH", data_dir / "lcc_search.db")
    monkeypatch.setattr(api_main, "CHANGELOG_PATH", data_dir / "daily_changelog.json")
    client, gen_ids = TestClient(api_main.app), []
    for i in range(4):
        cl = tmp_path / f"cl_{i}.json"
        cl.write_text(json.dumps([{"run": i}]), encoding="utf-8")
        gen_ids.append(ag.publish_generation(data_dir, staging_db, cl, report, keep_generations=2)["generation_id"])
        health, changes = client.get("/api/health"), client.get("/api/changes")
        assert health.status_code == 200 and changes.status_code == 200
        assert health.json()["active_generation_id"] == gen_ids[-1] == changes.json()["active_generation_id"]
        assert changes.json()["runs"] == [{"run": i}]
    remaining = {p.name for p in (data_dir / "generations").iterdir() if not p.name.startswith(".")}
    assert gen_ids[-1] in remaining and gen_ids[0] not in remaining
    (data_dir / "active_generation.json").write_text('{"generation_id": "missing-gen"}', encoding="utf-8")
    assert client.get("/api/health").status_code == 503 and client.get("/api/changes").status_code == 503


def test_publish_generation_rolls_back_pointer_when_legacy_sync_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir, staging_db, rep, cl1, cl2 = tmp_path / "data", tmp_path / "staging.db", tmp_path / "rep.json", tmp_path / "cl1.json", tmp_path / "cl2.json"
    data_dir.mkdir()
    _build_fixture_db(staging_db)
    rep.write_text('{"ok": true}', encoding="utf-8")
    cl1.write_text('[{"run": 1}]', encoding="utf-8")
    cl2.write_text('[{"run": 2}]', encoding="utf-8")
    first, real_replace = ag.publish_generation(data_dir, staging_db, cl1, rep), ag._replace_retry
    monkeypatch.setattr(ag, "_replace_retry", lambda s, d: (_ for _ in ()).throw(OSError("fail")) if d == data_dir / "daily_changelog.json" else real_replace(s, d))
    with pytest.raises(OSError, match="fail"):
        ag.publish_generation(data_dir, staging_db, cl2, rep)
    _, resolved_cl, active_id = ag.resolve_active_generation(data_dir / "lcc_search.db", data_dir / "daily_changelog.json")
    assert active_id == first["generation_id"] and json.loads(resolved_cl.read_text(encoding="utf-8")) == [{"run": 1}]
