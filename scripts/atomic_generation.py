"""Immutable generation bundle publication and atomic pointer resolution."""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

GEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
REQUIRED_FILES = ("lcc_search.db", "daily_changelog.json", "last_eval_report.json", "generation.json")


class GenerationError(RuntimeError):
    """Raised when an active generation pointer or bundle is unreadable or inconsistent."""


def _copy_fsync_hash(src: Path, dst: Path) -> str:
    h = hashlib.sha256()
    with src.open("rb") as inp, dst.open("wb") as out:
        while chunk := inp.read(262144):
            h.update(chunk)
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    shutil.copystat(src, dst)
    return h.hexdigest()


def _fsync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _reject_sidecars(db_path: Path) -> None:
    if any(Path(str(db_path) + s).exists() for s in ("-wal", "-shm", "-journal")):
        raise GenerationError(f"Database {db_path.name} has SQLite sidecar files")


def _atomic_write_file(parent_dir: Path, dst: Path, payload_bytes: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=parent_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dst)
        _fsync_dir(parent_dir)
    finally:
        tmp_path.unlink(missing_ok=True)


def _replace_retry(src: Path, dst: Path) -> None:
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 4:
                raise
            time.sleep(0.02)


def _sync_legacy_files(pairs: list[tuple[Path, Path]], data_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix=".legacy-sync-", dir=data_dir) as work_str:
        work, staged, replaced = Path(work_str), [], 0
        for idx, (src, dst) in enumerate(pairs):
            if dst.is_symlink():
                raise GenerationError(f"Legacy destination is a symlink: {dst.name}")
            tmp_src, bak = work / f"src_{idx}_{dst.name}", (work / f"bak_{idx}_{dst.name}") if dst.exists() else None
            _copy_fsync_hash(src, tmp_src)
            if bak is not None:
                shutil.copy2(dst, bak)
            staged.append((tmp_src, dst, bak))
        try:
            for tmp_src, dst, _ in staged:
                _replace_retry(tmp_src, dst)
                replaced += 1
            _fsync_dir(data_dir)
        except BaseException:
            for _, dst, bak in reversed(staged[:replaced]):
                with contextlib.suppress(OSError):
                    _replace_retry(bak, dst) if bak is not None else dst.unlink(missing_ok=True)
            raise


def publish_generation(data_dir: Path, staging_db: Path, staged_changelog: Path, staging_report: Path, *, keep_generations: int = 3) -> dict[str, Any]:
    pointer, generations_root = data_dir / "active_generation.json", data_dir / "generations"
    generations_root.mkdir(parents=True, exist_ok=True)
    if data_dir.is_symlink() or pointer.is_symlink() or generations_root.is_symlink():
        raise GenerationError("Generation target contains a symlink")
    _reject_sidecars(staging_db)
    _reject_sidecars(data_dir / "lcc_search.db")
    _, _, prev_gen_id = resolve_active_generation(data_dir / "lcc_search.db", data_dir / "daily_changelog.json")
    prev_pointer_bytes = pointer.read_bytes() if pointer.exists() else None
    now = dt.datetime.now(dt.timezone.utc)
    gen_id = f"{now.strftime('%Y%m%dT%H%M%S.%fZ')}-{uuid.uuid4().hex[:8]}"
    tmp_dir, final_dir = generations_root / f".tmp-{gen_id}", generations_root / gen_id
    tmp_dir.mkdir()
    try:
        sources = {"db": ("lcc_search.db", staging_db), "changelog": ("daily_changelog.json", staged_changelog), "eval_report": ("last_eval_report.json", staging_report)}
        manifest = {"generation_id": gen_id, "published_at_utc": now.isoformat(), "artifacts": {k: {"filename": fn, "sha256": _copy_fsync_hash(src, tmp_dir / fn)} for k, (fn, src) in sources.items()}}
        _atomic_write_file(tmp_dir, tmp_dir / "generation.json", json.dumps(manifest, indent=2).encode("utf-8"))
        os.replace(tmp_dir, final_dir)
        _fsync_dir(generations_root)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    _atomic_write_file(data_dir, pointer, json.dumps({"generation_id": gen_id, "published_at_utc": now.isoformat()}, indent=2).encode("utf-8"))
    try:
        _sync_legacy_files([(final_dir / fn, data_dir / fn) for fn in ("lcc_search.db", "daily_changelog.json", "last_eval_report.json")], data_dir)
    except BaseException:
        with contextlib.suppress(OSError):
            _atomic_write_file(data_dir, pointer, prev_pointer_bytes) if prev_pointer_bytes is not None else pointer.unlink(missing_ok=True)
        shutil.rmtree(final_dir, ignore_errors=True)
        raise
    for trash in generations_root.glob(".trash-*"):
        shutil.rmtree(trash, ignore_errors=True)
    published = sorted(p for p in generations_root.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith("."))
    keep = {p.name for p in published[-max(keep_generations, 1):]} | {gen_id} | ({prev_gen_id} if prev_gen_id else set())
    for old_dir in (p for p in published if p.name not in keep):
        trash_dir = generations_root / f".trash-{old_dir.name}-{uuid.uuid4().hex[:6]}"
        with contextlib.suppress(OSError):
            os.replace(old_dir, trash_dir)
            shutil.rmtree(trash_dir, ignore_errors=True)
    return manifest


def resolve_active_generation(db_path: Path, changelog_path: Path) -> tuple[Path, Path, str | None]:
    if db_path.name != "lcc_search.db":
        return db_path, changelog_path, None
    data_dir, pointer = db_path.parent, db_path.parent / "active_generation.json"
    eff_changelog = changelog_path if changelog_path.parent == data_dir else (data_dir / "daily_changelog.json")
    if data_dir.is_symlink() or pointer.is_symlink():
        raise GenerationError("Active generation path contains a symlink")
    if not pointer.exists():
        return db_path, eff_changelog, None
    try:
        payload = json.loads(pointer.read_text(encoding="utf-8"))
        gen_id = payload.get("generation_id") if isinstance(payload, dict) else None
    except Exception as exc:
        raise GenerationError("Active generation pointer is unreadable") from exc
    if not isinstance(gen_id, str) or not GEN_ID_RE.fullmatch(gen_id) or gen_id in {".", ".."}:
        raise GenerationError("Active generation ID is invalid")
    generations_root, gen_dir = data_dir / "generations", data_dir / "generations" / gen_id
    if generations_root.is_symlink() or gen_dir.is_symlink() or not gen_dir.is_dir():
        raise GenerationError(f"Active generation directory unavailable: {gen_id}")
    if any((gen_dir / r).is_symlink() or not (gen_dir / r).is_file() or (gen_dir / r).stat().st_size == 0 for r in REQUIRED_FILES):
        raise GenerationError("Active generation missing or empty required file")
    _reject_sidecars(gen_dir / "lcc_search.db")
    try:
        m = json.loads((gen_dir / "generation.json").read_text(encoding="utf-8"))
    except Exception as exc:
        raise GenerationError("Active generation manifest is unreadable") from exc
    if not isinstance(m, dict) or m.get("generation_id") != gen_id or not isinstance(m.get("artifacts"), dict) or set(m["artifacts"]) != {"db", "changelog", "eval_report"}:
        raise GenerationError("Active generation manifest is invalid")
    return gen_dir / "lcc_search.db", gen_dir / "daily_changelog.json", gen_id
