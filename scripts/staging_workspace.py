"""Serialize refreshes and protect each temporary index build with a lease."""

from __future__ import annotations

import contextlib
import errno
import importlib
import logging
import os
import re
import shutil
import stat
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator

logger = logging.getLogger(__name__)


def _module_attribute(module: ModuleType, name: str) -> Any:
    return getattr(module, name)


@contextlib.contextmanager
def _file_lock(path: Path, *, blocking: bool = True) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError(f"Refresh lock {path.name} must not be a symlink")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd: int | None = None
    try:
        fd = os.open(path, flags, 0o600)
        info = os.fstat(fd)
        path_info = path.lstat()
        same_file = (path_info.st_dev, path_info.st_ino) == (info.st_dev, info.st_ino)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not stat.S_ISREG(path_info.st_mode) or not same_file:
            raise OSError("refresh lock is not a unique regular file")
        handle = os.fdopen(fd, "a+b")
        fd = None
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise RuntimeError(f"Could not open refresh lock {path.name}") from exc
    with handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        acquired = False
        lock_module = importlib.import_module("msvcrt" if os.name == "nt" else "fcntl")
        if os.name == "nt":
            while not acquired:
                handle.seek(0)
                try:
                    _module_attribute(lock_module, "locking")(
                        handle.fileno(), _module_attribute(lock_module, "LK_NBLCK"), 1
                    )
                    acquired = True
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(exc, "winerror", None) not in (33, 36):
                        raise
                    if not blocking:
                        yield False
                        return
                    time.sleep(0.1)
        else:
            flags = _module_attribute(lock_module, "LOCK_EX") | (
                0 if blocking else _module_attribute(lock_module, "LOCK_NB")
            )
            try:
                _module_attribute(lock_module, "flock")(handle.fileno(), flags)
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
                    _module_attribute(lock_module, "locking")(
                        handle.fileno(), _module_attribute(lock_module, "LK_UNLCK"), 1
                    )
                else:
                    _module_attribute(lock_module, "flock")(
                        handle.fileno(), _module_attribute(lock_module, "LOCK_UN")
                    )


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
                try:
                    shutil.rmtree(stage, ignore_errors=False)
                except FileNotFoundError:
                    pass
                cleaned = True
            if cleaned:
                lease.unlink(missing_ok=True)
        except (OSError, RuntimeError) as exc:
            logger.warning("Could not reclaim abandoned staging workspace %s: %s", stage.name, exc)
            continue
    for stage in data_dir.glob(".lcc-stage-*"):
        if not re.fullmatch(r"\.lcc-stage-[A-Za-z0-9_]{8,}", stage.name) or stage.is_symlink():
            continue
        if stage.is_dir() and not (data_dir / f"{stage.name}.lock").exists():
            try:
                shutil.rmtree(stage)
            except OSError as exc:
                logger.warning("Could not reclaim pre-lease staging workspace %s: %s", stage.name, exc)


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
                stage.mkdir(mode=0o700)
                try:
                    yield stage
                finally:
                    try:
                        shutil.rmtree(stage, ignore_errors=False)
                        cleaned = True
                    except OSError as exc:
                        logger.warning("Could not remove staging workspace %s: %s", stage.name, exc)
        finally:
            if cleaned:
                lease.unlink(missing_ok=True)
