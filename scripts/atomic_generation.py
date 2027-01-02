"""Immutable generation bundle publication, reader leases, and atomic pointer resolution."""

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
from collections.abc import Iterator
from pathlib import Path
from typing import Any

GEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
EXPECTED_ARTIFACTS = {
    "db": "lcc_search.db",
    "changelog": "daily_changelog.json",
    "eval_report": "last_eval_report.json",
}


class GenerationError(RuntimeError):
    """Raised when an active generation pointer or bundle is unreadable or corrupt."""


class GenerationConflictError(GenerationError):
    """Raised when a client-pinned generation ID is unavailable or conflicts."""


class GenerationPinFormatError(GenerationError):
    """Raised when a client-supplied generation ID is malformed."""


def _copy_fsync_hash(src: Path, dst: Path) -> str:
    digest = hashlib.sha256()
    with src.open("rb") as inp, dst.open("wb") as out:
        while chunk := inp.read(262144):
            digest.update(chunk)
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    shutil.copystat(src, dst)
    return digest.hexdigest()


def _fsync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _reject_sidecars(db_path: Path) -> None:
    if any(Path(str(db_path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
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


def _drain_and_remove(gen_dir: Path, generations_root: Path, leases_dir: Path) -> None:
    """Remove an old generation only when no reader lease is currently active for it."""
    drain = leases_dir / f"{gen_dir.name}.draining"
    try:
        os.close(os.open(drain, os.O_CREAT | os.O_WRONLY))
        if not any(leases_dir.glob(f"{gen_dir.name}--*")):
            trash_dir = generations_root / f".trash-{gen_dir.name}-{uuid.uuid4().hex[:6]}"
            os.replace(gen_dir, trash_dir)
            shutil.rmtree(trash_dir, ignore_errors=True)
    except OSError:
        pass
    finally:
        drain.unlink(missing_ok=True)


def _sync_legacy_files(pairs: list[tuple[Path, Path]], data_dir: Path) -> None:
    """Keep top-level legacy artifact paths aligned, rolling back without suppressing errors."""
    with tempfile.TemporaryDirectory(prefix=".legacy-sync-", dir=data_dir) as work_str:
        work = Path(work_str)
        staged: list[tuple[Path, Path, Path | None]] = []
        for idx, (src, dst) in enumerate(pairs):
            if dst.is_symlink():
                raise GenerationError(f"Legacy destination is a symlink: {dst.name}")
            tmp_src = work / f"src_{idx}_{dst.name}"
            _copy_fsync_hash(src, tmp_src)
            bak = (work / f"bak_{idx}_{dst.name}") if dst.exists() else None
            if bak is not None:
                shutil.copy2(dst, bak)
            staged.append((tmp_src, dst, bak))
        replaced = 0
        try:
            for tmp_src, dst, _ in staged:
                _replace_retry(tmp_src, dst)
                replaced += 1
            _fsync_dir(data_dir)
        except BaseException as exc:
            rollback_errors: list[str] = []
            for _, dst, bak in reversed(staged[:replaced]):
                try:
                    if bak is not None:
                        _replace_retry(bak, dst)
                    else:
                        dst.unlink(missing_ok=True)
                except OSError as rb_exc:
                    rollback_errors.append(f"{dst.name}: {rb_exc}")
            if rollback_errors:
                raise GenerationError(
                    f"Legacy sync failed ({exc}); rollback failed: {'; '.join(rollback_errors)}"
                ) from exc
            raise


def _verify_bundle(gen_dir: Path, gen_id: str) -> tuple[Path, Path, str]:
    manifest_file = gen_dir / "generation.json"
    if manifest_file.is_symlink() or not manifest_file.is_file():
        raise GenerationError("Active generation manifest is missing")
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise GenerationError("Active generation manifest is unreadable") from exc
    artifacts = manifest.get("artifacts") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or manifest.get("generation_id") != gen_id
        or not isinstance(artifacts, dict)
        or set(artifacts) != set(EXPECTED_ARTIFACTS)
    ):
        raise GenerationError("Active generation manifest is invalid")
    for key, exp_name in EXPECTED_ARTIFACTS.items():
        entry = artifacts.get(key)
        artifact_path = gen_dir / exp_name
        if (
            not isinstance(entry, dict)
            or entry.get("filename") != exp_name
            or artifact_path.is_symlink()
            or not artifact_path.is_file()
            or artifact_path.stat().st_size == 0
        ):
            raise GenerationError(f"Active generation artifact invalid: {exp_name}")
        with artifact_path.open("rb") as fh:
            if hashlib.file_digest(fh, "sha256").hexdigest() != entry.get("sha256"):
                raise GenerationError(f"Active generation artifact digest mismatch: {exp_name}")
    _reject_sidecars(gen_dir / "lcc_search.db")
    return gen_dir / "lcc_search.db", gen_dir / "daily_changelog.json", gen_id


def publish_generation(
    data_dir: Path,
    staging_db: Path,
    staged_changelog: Path,
    staging_report: Path,
    *,
    keep_generations: int = 3,
) -> dict[str, Any]:
    """Publish an immutable generation bundle, atomically flip pointer, and sync legacy paths."""
    pointer = data_dir / "active_generation.json"
    generations_root = data_dir / "generations"
    leases_dir = data_dir / ".leases"
    pub_lock = data_dir / ".lcc-publish.lock"
    data_dir.mkdir(parents=True, exist_ok=True)
    if data_dir.is_symlink() or pointer.is_symlink():
        raise GenerationError("Generation target contains a symlink")
    try:
        pub_lock.mkdir()
    except FileExistsError as exc:
        raise GenerationError(f"Concurrent generation publish lock exists: {pub_lock}") from exc
    try:
        generations_root.mkdir(parents=True, exist_ok=True)
        leases_dir.mkdir(parents=True, exist_ok=True)
        if generations_root.is_symlink() or leases_dir.is_symlink():
            raise GenerationError("Generation support directory must not be a symlink")
        _reject_sidecars(staging_db)
        _reject_sidecars(data_dir / "lcc_search.db")
        with open_generation(data_dir / "lcc_search.db", data_dir / "daily_changelog.json") as (
            _,
            _,
            prev_gen_id,
        ):
            prev_pointer_bytes = pointer.read_bytes() if pointer.exists() else None
        now = dt.datetime.now(dt.timezone.utc)
        gen_id = f"{now.strftime('%Y%m%dT%H%M%S.%fZ')}-{uuid.uuid4().hex[:8]}"
        tmp_dir = generations_root / f".tmp-{gen_id}"
        final_dir = generations_root / gen_id
        tmp_dir.mkdir()
        try:
            sources = {
                "db": ("lcc_search.db", staging_db),
                "changelog": ("daily_changelog.json", staged_changelog),
                "eval_report": ("last_eval_report.json", staging_report),
            }
            artifacts = {
                key: {"filename": fn, "sha256": _copy_fsync_hash(src, tmp_dir / fn)}
                for key, (fn, src) in sources.items()
            }
            manifest = {
                "generation_id": gen_id,
                "published_at_utc": now.isoformat(),
                "artifacts": artifacts,
            }
            _atomic_write_file(
                tmp_dir,
                tmp_dir / "generation.json",
                json.dumps(manifest, indent=2).encode("utf-8"),
            )
            os.replace(tmp_dir, final_dir)
            _fsync_dir(generations_root)
        except BaseException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

        pointer_payload = json.dumps(
            {"generation_id": gen_id, "published_at_utc": now.isoformat()}, indent=2
        ).encode("utf-8")
        _atomic_write_file(data_dir, pointer, pointer_payload)
        try:
            legacy_pairs = [(final_dir / fn, data_dir / fn) for fn in EXPECTED_ARTIFACTS.values()]
            _sync_legacy_files(legacy_pairs, data_dir)
        except BaseException as sync_exc:
            try:
                if prev_pointer_bytes is not None:
                    _atomic_write_file(data_dir, pointer, prev_pointer_bytes)
                else:
                    pointer.unlink(missing_ok=True)
                    _fsync_dir(data_dir)
            except OSError as ptr_exc:
                raise GenerationError(
                    f"Legacy sync failed ({sync_exc}) and pointer rollback failed ({ptr_exc}); "
                    f"keeping {gen_id}"
                ) from sync_exc
            _drain_and_remove(final_dir, generations_root, leases_dir)
            raise

        for trash in generations_root.glob(".trash-*"):
            shutil.rmtree(trash, ignore_errors=True)
        published = sorted(
            p
            for p in generations_root.iterdir()
            if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
        )
        keep = {p.name for p in published[-max(keep_generations, 1) :]} | {gen_id}
        if prev_gen_id:
            keep.add(prev_gen_id)
        for old_dir in (p for p in published if p.name not in keep):
            _drain_and_remove(old_dir, generations_root, leases_dir)
        return manifest
    finally:
        with contextlib.suppress(OSError):
            pub_lock.rmdir()


@contextlib.contextmanager
def open_generation(
    db_path: Path,
    changelog_path: Path,
    *,
    pinned_id: str | None = None,
) -> Iterator[tuple[Path, Path, str | None]]:
    """Acquire a reader lease and yield verified (db_path, changelog_path, generation_id)."""
    if pinned_id is not None and (not GEN_ID_RE.fullmatch(pinned_id) or pinned_id in {".", ".."}):
        raise GenerationPinFormatError("Invalid generation_id format")
    data_dir = db_path.parent
    pointer = data_dir / "active_generation.json"
    if db_path.name == "lcc_search.db" and (data_dir.is_symlink() or pointer.is_symlink()):
        raise GenerationError("Active generation path contains a symlink")
    if db_path.name != "lcc_search.db" or not pointer.exists():
        if pinned_id is not None:
            raise GenerationConflictError("Pinned generation is unavailable")
        yield db_path, changelog_path, None
        return

    generations_root = data_dir / "generations"
    leases_dir = data_dir / ".leases"
    if generations_root.is_symlink() or (leases_dir.exists() and leases_dir.is_symlink()):
        raise GenerationError("Generation directory is a symlink")

    for _ in range(4):
        gen_id: str | None = pinned_id
        if gen_id is None:
            try:
                raw_obj = json.loads(pointer.read_text(encoding="utf-8"))
            except FileNotFoundError:
                yield db_path, changelog_path, None
                return
            except Exception as exc:
                raise GenerationError("Active generation pointer is unreadable") from exc
            raw_id = raw_obj.get("generation_id") if isinstance(raw_obj, dict) else None
            if not isinstance(raw_id, str) or not GEN_ID_RE.fullmatch(raw_id) or raw_id in {".", ".."}:
                raise GenerationError("Active generation ID is invalid")
            gen_id = raw_id

        gen_dir = generations_root / gen_id
        drain = leases_dir / f"{gen_id}.draining"
        if gen_dir.is_symlink():
            raise GenerationError(f"Generation directory is a symlink: {gen_id}")
        if not gen_dir.is_dir() or drain.exists():
            if pinned_id is not None:
                raise GenerationConflictError(f"Pinned generation unavailable: {gen_id}")
            continue
        try:
            leases_dir.mkdir(parents=True, exist_ok=True)
            lease = leases_dir / f"{gen_id}--{uuid.uuid4().hex[:12]}"
            os.close(os.open(lease, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except OSError as exc:
            raise GenerationError("Unable to acquire generation reader lease") from exc
        try:
            if not gen_dir.is_dir() or drain.exists():
                if pinned_id is not None:
                    raise GenerationConflictError(f"Pinned generation unavailable: {gen_id}")
                continue
            yield _verify_bundle(gen_dir, gen_id)
            return
        finally:
            lease.unlink(missing_ok=True)
    raise GenerationError("Active generation rotated repeatedly during resolution")
