"""Cross-process lock shared by production readers and the index promoter."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, cast


@contextmanager
def promotion_lock(lock_path: Path, *, shared: bool = False, timeout_seconds: int = 30 * 60) -> Iterator[None]:
    """Lock production DB access while allowing concurrent readers where supported."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        deadline = time.monotonic() + timeout_seconds
        if os.name == "nt":
            import msvcrt

            lock_api = cast(Any, msvcrt)
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            while True:
                try:
                    # Windows msvcrt exposes only exclusive byte-range locks.
                    lock_api.locking(lock_file.fileno(), lock_api.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in {11, 13, 36} and getattr(exc, "winerror", None) not in {33, 36}:
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the production database lock") from exc
                    time.sleep(0.1)
            try:
                yield
            finally:
                lock_file.seek(0)
                lock_api.locking(lock_file.fileno(), lock_api.LK_UNLCK, 1)
        else:
            import fcntl

            lock_api = cast(Any, fcntl)
            operation = lock_api.LOCK_SH if shared else lock_api.LOCK_EX
            while True:
                try:
                    lock_api.flock(lock_file.fileno(), operation | lock_api.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the production database lock") from exc
                    time.sleep(0.1)
            try:
                yield
            finally:
                lock_api.flock(lock_file.fileno(), lock_api.LOCK_UN)
