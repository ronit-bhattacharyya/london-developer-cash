"""Read snapshots, transactionally publish SQLite indexes, and recover changelog writes."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

_ACTIVE_PROMOTION_LOCKS: contextvars.ContextVar[frozenset[Path]] = contextvars.ContextVar(
    "active_promotion_locks", default=frozenset()
)
_PROMOTION_LOCK_ENV = "LCC_ACTIVE_PROMOTION_LOCKS"


@contextlib.contextmanager
def promotion_lock(data_dir: Path) -> Iterator[None]:
    """Serialize canonical and configured production writers in this context."""
    lock_dirs = {data_dir.resolve()}
    if configured_db := os.environ.get("LCC_DB_PATH"):
        lock_dirs.add(Path(configured_db).resolve().parent)
    ordered_dirs = sorted(lock_dirs, key=str)
    previous_env = os.environ.get(_PROMOTION_LOCK_ENV)
    created: list[tuple[Path, Path, str]] = []
    try:
        for lock_dir in ordered_dirs:
            lock = lock_dir / ".lcc-promotion.lock"
            try:
                lock.mkdir()
            except FileExistsError as exc:
                raise RuntimeError(
                    f"Promotion lock exists: {lock}; confirm no run is active before removing it"
                ) from exc
            owner_file = lock / "owner-token"
            owner_token = uuid.uuid4().hex
            created.append((lock, owner_file, owner_token))
            owner_fd = os.open(owner_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(owner_fd, "w", encoding="ascii") as handle:
                handle.write(hashlib.sha256(owner_token.encode("ascii")).hexdigest())

        active = _ACTIVE_PROMOTION_LOCKS.get() | lock_dirs
        token = _ACTIVE_PROMOTION_LOCKS.set(active)
        try:
            inherited_tokens = json.loads(previous_env) if previous_env else {}
        except (TypeError, json.JSONDecodeError):
            inherited_tokens = {}
        if not isinstance(inherited_tokens, dict):
            inherited_tokens = {}
        for lock, _owner_file, owner_token in created:
            inherited_tokens[str(lock.parent)] = owner_token
        os.environ[_PROMOTION_LOCK_ENV] = json.dumps(inherited_tokens, sort_keys=True)
        try:
            yield
        finally:
            _ACTIVE_PROMOTION_LOCKS.reset(token)
            if previous_env is None:
                os.environ.pop(_PROMOTION_LOCK_ENV, None)
            else:
                os.environ[_PROMOTION_LOCK_ENV] = previous_env
    finally:
        for lock, owner_file, _owner_token in reversed(created):
            owner_file.unlink(missing_ok=True)
            lock.rmdir()


def _require_promotion_lock(data_dir: Path) -> None:
    expected = data_dir.resolve()
    if expected in _ACTIVE_PROMOTION_LOCKS.get():
        return
    try:
        inherited_tokens = json.loads(os.environ.get(_PROMOTION_LOCK_ENV, "{}"))
    except (TypeError, json.JSONDecodeError):
        inherited_tokens = {}
    if isinstance(inherited_tokens, dict):
        owner_token = inherited_tokens.get(str(expected))
        if isinstance(owner_token, str):
            try:
                active_digest = (expected / ".lcc-promotion.lock" / "owner-token").read_text(encoding="ascii")
                token_digest = hashlib.sha256(owner_token.encode("utf-8")).hexdigest()
            except (OSError, UnicodeEncodeError):
                active_digest, token_digest = "", ""
            if token_digest and token_digest == active_digest:
                return
    raise RuntimeError("Live database writes require the active promotion_lock")


def _validate_live_database_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(str(path) + suffix)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if candidate.is_symlink() or not candidate.is_file() or info.st_nlink != 1:
            raise RuntimeError(f"Live SQLite file {candidate.name} is linked or not regular")


@contextlib.contextmanager
def open_read_snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def locked_live_target(path: Path, *, timeout: float = 30) -> Iterator[sqlite3.Connection]:
    _require_promotion_lock(path.parent)
    _validate_live_database_files(path)
    conn = sqlite3.connect(str(path), timeout=timeout)
    try:
        conn.execute("PRAGMA synchronous=FULL")
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        conn.execute("BEGIN IMMEDIATE" if mode == "wal" else "BEGIN EXCLUSIVE")
        yield conn
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def snapshot_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"pots", "lpas"}.issubset(tables):
        return {"pots": {}, "compliance": {}, "lpas": {}, "available": False}
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pots)")}
    fields = ("pot_id", "lpa_code", "reporting_year", "funding_stream", "category", "status", "amount_gbp",
              "planning_ref", "site_address", "description", "source_url", "page_number", "table_ref",
              "verbatim_row_label", "reporting_basis")
    selected = [field for field in fields if field in columns]
    pots = {row["pot_id"]: dict(row) for row in conn.execute(f"SELECT {', '.join(selected)} FROM pots")}
    lpas = {row["lpa_code"]: dict(row) for row in conn.execute("SELECT * FROM lpas")}
    return {"pots": pots, "lpas": lpas,
            "compliance": {code: row.get("compliance_status") for code, row in lpas.items()}, "available": bool(lpas)}


def stamp_promotion_id(path: Path, run_id: str) -> None:
    with contextlib.closing(sqlite3.connect(str(path))) as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_promotion_id', ?)", (run_id,))
        conn.commit()


def backup_snapshot(source: sqlite3.Connection, target: sqlite3.Connection, *, timeout: float = 30) -> None:
    main_db = next((row[2] for row in target.execute("PRAGMA database_list") if row[1] == "main"), "")
    if main_db:
        _require_promotion_lock(Path(main_db).parent)
    if str(target.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
        source_page = int(source.execute("PRAGMA page_size").fetchone()[0])
        target_page = int(target.execute("PRAGMA page_size").fetchone()[0])
        if source_page != target_page:
            raise RuntimeError("WAL target and staged database page sizes differ")
    deadline = time.monotonic() + timeout

    def progress(status: int, _remaining: int, _total: int) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() >= deadline:
            raise TimeoutError("Live database stayed locked during publication")

    source.backup(target, pages=128, progress=progress, sleep=0.1)
    target.commit()
    target.execute("PRAGMA busy_timeout=1000")
    # A WAL commit is durable with synchronous=FULL. A reader may delay truncation,
    # but that must not delay the matching audit records after promotion is visible.
    target.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()


def _fsync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _promotion_id(path: Path) -> str | None:
    if not path.exists():
        return None
    # Open writable so SQLite can roll back a hot rollback journal before the ID is read.
    with contextlib.closing(sqlite3.connect(str(path), timeout=30)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
            return None
        row = conn.execute("SELECT value FROM meta WHERE key='sync_promotion_id'").fetchone()
        return str(row[0]) if row else None


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing_mode = None
    else:
        existing_mode = stat.S_IMODE(existing.st_mode) if stat.S_ISREG(existing.st_mode) else None
    for _ in range(10):
        temp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f"Could not reserve an atomic JSON temp file in {path.parent}")
    try:
        if existing_mode is not None:
            os.chmod(temp, existing_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        _fsync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def append_run(path: Path, entry: dict[str, Any]) -> None:
    history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
        raise ValueError("Changelog must contain a list of sync runs")
    if any(row.get("sync_run_id") == entry.get("sync_run_id") for row in history):
        return
    atomic_write_json(path, [entry, *history][:90])


def recover_pending_changelog(production: Path, changelog: Path, pending: Path, report_path: Path | None = None) -> bool:
    if not pending.exists():
        return False
    _require_promotion_lock(production.parent)
    _validate_live_database_files(production)
    journal = json.loads(pending.read_text(encoding="utf-8"))
    entry = journal.get("entry") if isinstance(journal, dict) else None
    if not isinstance(entry, dict) or not isinstance(journal.get("promotion_id"), str):
        raise ValueError("Pending changelog journal is invalid")
    promoted = _promotion_id(production) == journal["promotion_id"]
    if promoted:
        report = journal.get("report")
        if report is not None:
            if report_path is None or not isinstance(report, dict):
                raise ValueError("Pending evaluation report is invalid")
            atomic_write_json(report_path, report)
        append_run(changelog, entry)
    else:
        failed = {**entry, "outcome": "interrupted", "production_promoted": False,
                  "diff": {"new_pots_count": None, "new_pot_ids": [], "removed_pots_count": None,
                           "record_counts_complete": False, "baseline_available": None, "events": []}}
        append_run(changelog, failed)
    pending.unlink(missing_ok=True)
    _fsync_directory(pending.parent)
    return promoted


def backup_snapshot_with_recovery(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    production: Path,
    changelog: Path,
    pending: Path,
    report_path: Path,
) -> None:
    try:
        backup_snapshot(source, target)
    except TimeoutError:
        if target.in_transaction:
            target.rollback()
        if not recover_pending_changelog(production, changelog, pending, report_path):
            raise
