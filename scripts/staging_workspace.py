"""Serialize refreshes and protect each temporary index build with a lease."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Iterator


@contextlib.contextmanager
def _file_lock(path: Path, *, blocking: bool = True) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = path.open("a+b")
    except OSError as exc:
        raise RuntimeError(f"Could not open refresh lock {path.name}") from exc
    with handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        acquired = False
        if os.name == "nt":
            import msvcrt

            while not acquired:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                except OSError as exc:
                    if not blocking:
                        yield False
                        return
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(exc, "winerror", None) not in (33, 36):
                        raise
                    time.sleep(0.1)
        else:
            import fcntl

            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)  # type: ignore[attr-defined]
            try:
                fcntl.flock(handle.fileno(), flags)  # type: ignore[attr-defined]
                acquired = True
            except BlockingIOError:
                yield False
                return
        try:
            yield acquired
        finally:
            if acquired:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]


def reclaim_abandoned_stages(data_dir: Path) -> None:
    for lease in data_dir.glob(".lcc-stage-*.lock"):
        match = re.fullmatch(r"\.lcc-stage-([0-9a-f]{32})\.lock", lease.name)
        if not match:
            continue
        stage = data_dir / f".lcc-stage-{match.group(1)}"
        try:
            cleaned = False
            with _file_lock(lease, blocking=False) as acquired:
                if not acquired:
                    continue
                shutil.rmtree(stage, ignore_errors=False)
                cleaned = True
            if cleaned:
                lease.unlink(missing_ok=True)
        except OSError:
            continue


@contextlib.contextmanager
def refresh_workspace(data_dir: Path) -> Iterator[Path]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with _file_lock(data_dir / ".daily_sync.lock"):
        reclaim_abandoned_stages(data_dir)
        build_id = uuid.uuid4().hex
        lease = data_dir / f".lcc-stage-{build_id}.lock"
        stage = data_dir / f".lcc-stage-{build_id}"
        cleaned = False
        try:
            with _file_lock(lease) as acquired:
                if not acquired:
                    raise RuntimeError("Could not acquire the staging builder lease")
                stage.mkdir()
                try:
                    yield stage
                finally:
                    try:
                        shutil.rmtree(stage, ignore_errors=False)
                        cleaned = True
                    except OSError:
                        pass
        finally:
            if cleaned:
                lease.unlink(missing_ok=True)
