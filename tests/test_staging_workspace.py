from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from pathlib import Path

import pytest
import scripts.staging_workspace as staging_workspace
from scripts.staging_workspace import reclaim_abandoned_stages, refresh_workspace


def test_workspace_lease_protects_active_stage_and_reclaims_orphan(tmp_path):
    with refresh_workspace(tmp_path) as active:
        assert active.is_dir()
        active_lease = next(tmp_path.glob(".lcc-stage-*.lock"))
        orphan_id = "a" * 32
        orphan = tmp_path / f".lcc-stage-{orphan_id}"
        orphan.mkdir()
        (orphan / "lcc_search.db").write_bytes(b"orphan")
        orphan_lease = tmp_path / f".lcc-stage-{orphan_id}.lock"
        orphan_lease.write_bytes(b"0")

        reclaim_abandoned_stages(tmp_path)

        assert active.is_dir() and active_lease.exists()
        assert not orphan.exists() and not orphan_lease.exists()

    assert not active.exists()
    assert not active_lease.exists()


def test_each_refresh_gets_a_distinct_stage_directory(tmp_path):
    with refresh_workspace(tmp_path) as first:
        first_id = first.name
    with refresh_workspace(tmp_path) as second:
        assert second.name != first_id
        assert second.is_dir()


def test_reclaim_removes_lease_when_stage_was_already_removed(tmp_path):
    lease = tmp_path / f".lcc-stage-{'a' * 32}.lock"
    lease.write_bytes(b"0")
    reclaim_abandoned_stages(tmp_path)
    assert not lease.exists()


def test_reclaim_removes_pre_lease_stage_without_a_matching_lock(tmp_path):
    stage = tmp_path / ".lcc-stage-legacy123"
    stage.mkdir()
    reclaim_abandoned_stages(tmp_path)
    assert not stage.exists()


def test_workspace_directory_is_private(tmp_path):
    with refresh_workspace(tmp_path) as stage:
        if os.name != "nt":
            assert stage.stat().st_mode & 0o777 == 0o700


def test_cleanup_failure_is_logged_and_keeps_retryable_lease(tmp_path, monkeypatch, caplog):
    def fail_remove(*_args, **_kwargs):
        raise OSError("access denied")

    monkeypatch.setattr(staging_workspace.shutil, "rmtree", fail_remove)
    with caplog.at_level(logging.WARNING):
        with refresh_workspace(tmp_path) as stage:
            lease = next(tmp_path.glob(".lcc-stage-*.lock"))
    assert stage.exists() and lease.exists()
    assert "Could not remove staging workspace" in caplog.text


def test_unreadable_orphan_lease_is_logged_and_left_for_retry(tmp_path, monkeypatch, caplog):
    stage_id = "b" * 32
    stage = tmp_path / f".lcc-stage-{stage_id}"
    lease = tmp_path / f".lcc-stage-{stage_id}.lock"
    stage.mkdir()
    lease.write_bytes(b"0")

    @contextmanager
    def fail_open(*_args, **_kwargs):
        raise RuntimeError("unreadable lease")
        yield False

    monkeypatch.setattr(staging_workspace, "_file_lock", fail_open)
    with caplog.at_level(logging.WARNING):
        reclaim_abandoned_stages(tmp_path)
    assert stage.exists() and lease.exists()
    assert "unreadable lease" in caplog.text


def test_lock_rejects_symlink_target(tmp_path):
    target, lock = tmp_path / "target", tmp_path / ".daily_sync.lock"
    target.write_bytes(b"")
    try:
        lock.symlink_to(target)
    except OSError:
        pytest.skip("Creating symlinks is unavailable")
    with pytest.raises(RuntimeError, match="symlink"):
        with staging_workspace._file_lock(lock):
            pass
    assert target.read_bytes() == b""


def test_lock_rejects_symlink_replaced_during_open(tmp_path, monkeypatch):
    target, lock = tmp_path / "target", tmp_path / ".daily_sync.lock"
    target.write_bytes(b"")
    lock.write_bytes(b"")
    real_open = staging_workspace.os.open

    def replace_then_open(path, flags, mode=0o777):
        if Path(path) == lock:
            lock.unlink()
            try:
                lock.symlink_to(target)
            except OSError:
                pytest.skip("Creating symlinks is unavailable")
        return real_open(path, flags, mode)

    monkeypatch.setattr(staging_workspace.os, "open", replace_then_open)
    with pytest.raises(RuntimeError, match="lock"):
        with staging_workspace._file_lock(lock):
            pass
    assert target.read_bytes() == b""


def test_nonblocking_windows_lock_surfaces_unexpected_errors(tmp_path, monkeypatch):
    lock = tmp_path / ".lease.lock"
    class MsvcrtStub:
        LK_NBLCK = 1

        def locking(self, *_args):
            raise OSError("unexpected lock error")

    monkeypatch.setattr(staging_workspace.os, "name", "nt")
    monkeypatch.setattr(staging_workspace.importlib, "import_module", lambda _: MsvcrtStub)
    with pytest.raises(OSError, match="unexpected lock error"), staging_workspace._file_lock(lock, blocking=False):
        pass
