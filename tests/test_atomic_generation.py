"""Tests for multi-artifact immutable generation publication, OS leases, pinning, and rollback."""

from __future__ import annotations

import contextlib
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
    build_index(
        REPO_ROOT / "sample_data" / "parsed",
        REPO_ROOT / "config" / "london_lpas.csv",
        REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path,
    )
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")


def test_uninitialized_fallback_and_external_changelog_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    staging_db = tmp_path / "staging.db"
    _build_fixture_db(data_dir / "lcc_search.db")
    _build_fixture_db(staging_db)
    ext_cl = tmp_path / "external_changelog.json"
    ext_cl.write_text('[{"legacy": true}]', encoding="utf-8")
    report = tmp_path / "report.json"
    report.write_text('{"all_gates_passed": true}', encoding="utf-8")

    monkeypatch.setattr(api_main, "DB_PATH", data_dir / "lcc_search.db")
    monkeypatch.setattr(api_main, "CHANGELOG_PATH", ext_cl)
    client = TestClient(api_main.app)

    resp = client.get("/api/changes")
    assert resp.status_code == 200
    assert resp.json()["active_generation_id"] is None
    assert resp.json()["runs"] == [{"legacy": True}]

    new_cl = tmp_path / "new_cl.json"
    new_cl.write_text('[{"published": 1}]', encoding="utf-8")
    ag.publish_generation(data_dir, staging_db, new_cl, report, legacy_changelog_path=ext_cl)
    assert json.loads(ext_cl.read_text(encoding="utf-8")) == [{"published": 1}]
    assert json.loads((data_dir / "daily_changelog.json").read_text(encoding="utf-8")) == [{"published": 1}]


def test_reader_lease_protects_pruned_generation_and_api_pinning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    staging_db = tmp_path / "staging.db"
    _build_fixture_db(staging_db)
    report = tmp_path / "report.json"
    report.write_text('{"all_gates_passed": true}', encoding="utf-8")

    monkeypatch.setattr(api_main, "DB_PATH", data_dir / "lcc_search.db")
    monkeypatch.setattr(api_main, "CHANGELOG_PATH", data_dir / "daily_changelog.json")
    client = TestClient(api_main.app)

    cl0 = tmp_path / "cl0.json"
    cl0.write_text('[{"run": 0}]', encoding="utf-8")
    g0 = ag.publish_generation(data_dir, staging_db, cl0, report, keep_generations=1)["generation_id"]

    with ag.open_generation(data_dir / "lcc_search.db", data_dir / "daily_changelog.json") as (
        _,
        leased_cl,
        leased_id,
    ):
        assert leased_id == g0
        for i in (1, 2):
            cl = tmp_path / f"cl{i}.json"
            cl.write_text(json.dumps([{"run": i}]), encoding="utf-8")
            ag.publish_generation(data_dir, staging_db, cl, report, keep_generations=1)

        assert json.loads(leased_cl.read_text(encoding="utf-8")) == [{"run": 0}]
        headers = {"X-LCC-Generation": g0}
        health = client.get("/api/health", headers=headers)
        boroughs = client.get("/api/boroughs", headers=headers)
        search = client.post("/api/search", json={"query": "cycling", "borough": "Southwark"}, headers=headers)
        changes = client.get("/api/changes", headers=headers)
        assert health.status_code == 200 and health.json()["active_generation_id"] == g0
        assert health.headers.get("X-LCC-Generation") == g0
        assert "X-LCC-Generation" in (health.headers.get("Vary") or "")
        assert boroughs.status_code == 200 and boroughs.json()["active_generation_id"] == g0
        assert search.status_code == 200 and search.json()["active_generation_id"] == g0
        assert changes.status_code == 200 and changes.json()["runs"] == [{"run": 0}]
        assert client.get("/api/changes?generation_id=other-gen", headers=headers).status_code == 409

    cl3 = tmp_path / "cl3.json"
    cl3.write_text('[{"run": 3}]', encoding="utf-8")
    g3 = ag.publish_generation(data_dir, staging_db, cl3, report, keep_generations=1)["generation_id"]

    assert client.get("/api/changes", headers={"X-LCC-Generation": g0}).status_code == 409
    assert client.get("/api/health", headers={"X-LCC-Generation": "../bad"}).status_code == 422
    assert client.get("/api/changes").json()["active_generation_id"] == g3

    (data_dir / "generations" / g3 / "daily_changelog.json").write_text(
        '[{"tampered": true}]', encoding="utf-8"
    )
    assert client.get("/api/changes").status_code == 503
    assert client.get("/api/health").status_code == 503


def test_empty_staged_artifact_rejected_before_activation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    staging_db = tmp_path / "staging.db"
    _build_fixture_db(staging_db)
    empty_cl = tmp_path / "empty.json"
    empty_cl.write_bytes(b"")
    report = tmp_path / "rep.json"
    report.write_text('{"ok": true}', encoding="utf-8")

    with pytest.raises(ag.GenerationError, match="empty"):
        ag.publish_generation(data_dir, staging_db, empty_cl, report)
    assert not (data_dir / "active_generation.json").exists()


def test_prepare_changelog_runs_under_publish_lock_and_stale_file_does_not_block(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    staging_db = tmp_path / "staging.db"
    _build_fixture_db(staging_db)
    report = tmp_path / "rep.json"
    report.write_text('{"ok": true}', encoding="utf-8")

    # Leftover un-locked .lcc-publish.lock file must NOT permanently block future publishes.
    (data_dir / ".lcc-publish.lock").write_text("stale", encoding="utf-8")
    cl1 = tmp_path / "cl1.json"
    cl1.write_text('[{"run": 1}]', encoding="utf-8")
    first = ag.publish_generation(data_dir, staging_db, cl1, report)

    seen_prev: list[str | None] = []

    def build_cl(_prev_db: Path, prev_cl: Path, prev_id: str | None) -> Path:
        seen_prev.append(prev_id)
        hist = json.loads(prev_cl.read_text(encoding="utf-8"))
        hist.insert(0, {"run": 2})
        out = tmp_path / "cl2.json"
        out.write_text(json.dumps(hist), encoding="utf-8")
        return out

    ag.publish_generation(data_dir, staging_db, None, report, prepare_changelog=build_cl)
    assert seen_prev == [first["generation_id"]]
    assert json.loads((data_dir / "daily_changelog.json").read_text(encoding="utf-8")) == [
        {"run": 2},
        {"run": 1},
    ]

    with ag._acquire_lock(data_dir / ".lcc-publish.lock", exclusive=True, blocking=False) as held:
        assert held is True
        with pytest.raises(ag.GenerationError, match="lock"):
            ag.publish_generation(data_dir, staging_db, cl1, report)


def test_legacy_and_pointer_rollback_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    staging_db = tmp_path / "staging.db"
    _build_fixture_db(staging_db)
    report = tmp_path / "rep.json"
    report.write_text('{"ok": true}', encoding="utf-8")
    cl1 = tmp_path / "cl1.json"
    cl1.write_text('[{"run": 1}]', encoding="utf-8")
    cl2 = tmp_path / "cl2.json"
    cl2.write_text('[{"run": 2}]', encoding="utf-8")

    first = ag.publish_generation(data_dir, staging_db, cl1, report)
    real_replace = ag._replace_retry

    def fail_changelog(src: Path, dst: Path) -> None:
        if dst == data_dir / "daily_changelog.json":
            raise OSError("simulated changelog failure")
        real_replace(src, dst)

    monkeypatch.setattr(ag, "_replace_retry", fail_changelog)
    with pytest.raises(OSError, match="simulated changelog failure"):
        ag.publish_generation(data_dir, staging_db, cl2, report)
    with ag.open_generation(data_dir / "lcc_search.db", data_dir / "daily_changelog.json") as (
        _,
        cl_path,
        active_id,
    ):
        assert active_id == first["generation_id"]
        assert json.loads(cl_path.read_text(encoding="utf-8")) == [{"run": 1}]

    pointer = data_dir / "active_generation.json"
    real_atomic_write = ag._atomic_write_file
    pointer_writes = 0

    def fail_second_pointer(parent_dir: Path, dst: Path, payload_bytes: bytes) -> None:
        nonlocal pointer_writes
        if dst == pointer:
            pointer_writes += 1
            if pointer_writes == 2:
                raise OSError("simulated pointer rollback failure")
        real_atomic_write(parent_dir, dst, payload_bytes)

    def fail_legacy(_pairs: list[tuple[Path, Path]], _data_dir: Path) -> None:
        raise OSError("simulated legacy sync failure")

    monkeypatch.setattr(ag, "_atomic_write_file", fail_second_pointer)
    monkeypatch.setattr(ag, "_sync_legacy_files", fail_legacy)
    with pytest.raises(ag.GenerationError, match="pointer rollback failed"):
        ag.publish_generation(data_dir, staging_db, cl2, report)

    active_ptr = json.loads(pointer.read_text(encoding="utf-8"))["generation_id"]
    assert (data_dir / "generations" / active_ptr).is_dir()
    with ag.open_generation(data_dir / "lcc_search.db", data_dir / "daily_changelog.json") as (
        _,
        cl_path,
        active_id,
    ):
        assert active_id == active_ptr
        assert json.loads(cl_path.read_text(encoding="utf-8")) == [{"run": 2}]
