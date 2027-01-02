"""Immutable generation bundle publication, OS-locked reader leases, and atomic pointer resolution."""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import errno
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

GEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
EXPECTED_ARTIFACTS = {
    "db": "lcc_search.db",
    "changelog": "daily_changelog.json",
    "eval_report": "last_eval_report.json",
}

# Share stat-digest cache even if imported as both `atomic_generation` and `scripts.atomic_generation`.
_STATE = sys.modules.get("_lcc_atomic_generation_state")
if _STATE is None:
    _STATE = types.ModuleType("_lcc_atomic_generation_state")
    _STATE.cache_lock = threading.Lock()  # type: ignore[attr-defined]
    _STATE.verified_cache = {}  # type: ignore[attr-defined]
    sys.modules["_lcc_atomic_generation_state"] = _STATE

_CACHE_LOCK: threading.Lock = _STATE.cache_lock
_VERIFIED_CACHE: dict[tuple[str, str], dict[str, tuple[int, int, int, int, str]]] = _STATE.verified_cache


class GenerationError(RuntimeError):
    """Raised when an active generation pointer or bundle is unreadable or corrupt."""


class GenerationConflictError(GenerationError):
    """Raised when a client-pinned generation ID is unavailable or conflicts."""


class GenerationPinFormatError(GenerationError):
    """Raised when a client-supplied generation ID is malformed."""


if sys.platform == "win32":
    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", ctypes.c_ulong),
            ("OffsetHigh", ctypes.c_ulong),
            ("hEvent", ctypes.c_void_p),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = ctypes.c_int
    _kernel32.UnlockFileEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = ctypes.c_int
    _WIN_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _WIN_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002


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


def _atomic_write_file(
    parent_dir: Path,
    dst: Path,
    payload_bytes: bytes,
    *,
    on_replaced: Callable[[], None] | None = None,
) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=parent_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dst)
        if on_replaced is not None:
            on_replaced()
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


def _open_lock_file(lock_path: Path) -> int:
    if lock_path.is_symlink():
        raise GenerationError(f"Lock file must not be a symlink: {lock_path.name}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags)
    if sys.platform == "win32" and os.fstat(fd).st_size == 0:
        os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
    return fd


def _flock_try(fd: int, *, exclusive: bool) -> bool:
    if sys.platform == "win32":
        ov = _OVERLAPPED()
        flags = _WIN_LOCKFILE_FAIL_IMMEDIATELY | (_WIN_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0)
        handle = msvcrt.get_osfhandle(fd)
        return bool(_kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov)))
    else:
        try:
            mode = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
            fcntl.flock(fd, mode)
            return True
        except OSError:
            return False


def _flock_unlock(fd: int) -> None:
    if sys.platform == "win32":
        ov = _OVERLAPPED()
        handle = msvcrt.get_osfhandle(fd)
        _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
    else:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _acquire_lock(
    lock_path: Path,
    *,
    exclusive: bool,
    blocking: bool = True,
    timeout_s: float = 5.0,
) -> Iterator[bool]:
    """Cross-platform OS advisory lock (shared & exclusive) released by the kernel on crash."""
    fd = _open_lock_file(lock_path)
    acquired = False
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            if _flock_try(fd, exclusive=exclusive):
                acquired = True
                break
            if not blocking or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        yield acquired
    finally:
        if acquired:
            _flock_unlock(fd)
        os.close(fd)


def _stat_sig(path: Path) -> tuple[int, int, int, int]:
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _verify_bundle(gen_dir: Path, gen_id: str, *, force_hash: bool = False) -> tuple[Path, Path, str]:
    """Verify manifest metadata and artifact SHA-256 digests, caching clean stat tuples."""
    manifest_file = gen_dir / "generation.json"
    if manifest_file.is_symlink() or not manifest_file.is_file() or manifest_file.stat().st_size == 0:
        raise GenerationError("Active generation manifest is missing or empty")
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

    cache_key = (str(gen_dir.resolve()), gen_id)
    with _CACHE_LOCK:
        cached = None if force_hash else _VERIFIED_CACHE.get(cache_key)

    new_sigs: dict[str, tuple[int, int, int, int, str]] = {}
    for key, exp_name in EXPECTED_ARTIFACTS.items():
        entry = artifacts.get(key)
        artifact_path = gen_dir / exp_name
        if (
            not isinstance(entry, dict)
            or entry.get("filename") != exp_name
            or artifact_path.is_symlink()
            or not artifact_path.is_file()
        ):
            raise GenerationError(f"Active generation artifact invalid: {exp_name}")
        sig = _stat_sig(artifact_path)
        if sig[1] == 0:
            raise GenerationError(f"Active generation artifact is empty: {exp_name}")
        expected_sha = str(entry.get("sha256") or "")
        cached_entry = cached.get(exp_name) if cached else None
        if not force_hash and cached_entry == (*sig, expected_sha):
            new_sigs[exp_name] = cached_entry
            continue
        with artifact_path.open("rb") as fh:
            actual_sha = hashlib.file_digest(fh, "sha256").hexdigest()
        if actual_sha != expected_sha:
            raise GenerationError(f"Active generation artifact digest mismatch: {exp_name}")
        new_sigs[exp_name] = (*sig, actual_sha)

    _reject_sidecars(gen_dir / "lcc_search.db")
    with _CACHE_LOCK:
        _VERIFIED_CACHE[cache_key] = new_sigs
    return gen_dir / "lcc_search.db", gen_dir / "daily_changelog.json", gen_id


def _sync_legacy_files(pairs: list[tuple[Path, Path]], data_dir: Path) -> None:
    """Keep legacy artifact paths aligned, rolling back every replaced destination on failure."""
    with tempfile.TemporaryDirectory(prefix=".legacy-sync-", dir=data_dir) as work_str:
        work = Path(work_str)
        staged: list[tuple[Path, Path, Path | None]] = []
        for idx, (src, dst) in enumerate(pairs):
            if dst.is_symlink():
                raise GenerationError(f"Legacy destination is a symlink: {dst.name}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp_src = work / f"src_{idx}_{dst.name}"
            _copy_fsync_hash(src, tmp_src)
            bak = (work / f"bak_{idx}_{dst.name}") if dst.exists() else None
            if bak is not None:
                shutil.copy2(dst, bak)
            staged.append((tmp_src, dst, bak))
        replaced: list[tuple[Path, Path | None]] = []
        try:
            for tmp_src, dst, bak in staged:
                if dst.parent.resolve() == data_dir.resolve():
                    _replace_retry(tmp_src, dst)
                    replaced.append((dst, bak))
                else:
                    def _record(d: Path = dst, b: Path | None = bak) -> None:
                        replaced.append((d, b))

                    _atomic_write_file(dst.parent, dst, tmp_src.read_bytes(), on_replaced=_record)
            _fsync_dir(data_dir)
        except BaseException as exc:
            rollback_errors: list[str] = []
            for dst, bak in reversed(replaced):
                try:
                    if bak is not None:
                        if dst.parent.resolve() == data_dir.resolve():
                            _replace_retry(bak, dst)
                        else:
                            _atomic_write_file(dst.parent, dst, bak.read_bytes())
                    else:
                        dst.unlink(missing_ok=True)
                except OSError as rb_exc:
                    rollback_errors.append(f"{dst.name}: {rb_exc}")
            if rollback_errors:
                raise GenerationError(
                    f"Legacy sync failed ({exc}); rollback failed: {'; '.join(rollback_errors)}"
                ) from exc
            raise


def _recover_pending_legacy_sync(data_dir: Path, eff_legacy_cl: Path) -> None:
    """Complete any legacy artifact sync interrupted by a prior publisher crash."""
    pointer = data_dir / "active_generation.json"
    if not pointer.exists():
        return
    try:
        payload = json.loads(pointer.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(payload, dict) or not payload.get("legacy_sync_pending"):
        return
    gen_id = payload.get("generation_id")
    if not isinstance(gen_id, str) or not GEN_ID_RE.fullmatch(gen_id):
        raise GenerationError("Pending legacy sync references invalid generation ID")
    final_dir = data_dir / "generations" / gen_id
    _verify_bundle(final_dir, gen_id, force_hash=True)
    legacy_pairs = [
        (final_dir / "lcc_search.db", data_dir / "lcc_search.db"),
        (final_dir / "daily_changelog.json", data_dir / "daily_changelog.json"),
        (final_dir / "last_eval_report.json", data_dir / "last_eval_report.json"),
    ]
    if eff_legacy_cl.resolve() != (data_dir / "daily_changelog.json").resolve():
        legacy_pairs.append((final_dir / "daily_changelog.json", eff_legacy_cl))
    _sync_legacy_files(legacy_pairs, data_dir)
    clean_payload = {k: v for k, v in payload.items() if k != "legacy_sync_pending"}
    _atomic_write_file(data_dir, pointer, json.dumps(clean_payload, indent=2).encode("utf-8"))


def _prune_old_generations(
    generations_root: Path,
    leases_dir: Path,
    coord_lock: Path,
    keep_ids: set[str],
) -> None:
    """Safely move unreferenced old generations to trash under coord_lock + gen_lock."""
    for trash in generations_root.glob(".trash-*"):
        shutil.rmtree(trash, ignore_errors=True)
    published = sorted(
        p
        for p in generations_root.iterdir()
        if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
    )
    for old_dir in (p for p in published if p.name not in keep_ids):
        lock_file = leases_dir / f"{old_dir.name}.lock"
        trash_dir: Path | None = None
        with _acquire_lock(coord_lock, exclusive=True, blocking=True) as got_coord:
            if not got_coord:
                continue
            unlink_lock = False
            with _acquire_lock(lock_file, exclusive=True, blocking=False) as got_gen:
                if not got_gen:
                    continue
                if old_dir.is_dir():
                    trash_dir = generations_root / f".trash-{old_dir.name}-{uuid.uuid4().hex[:6]}"
                    with contextlib.suppress(OSError):
                        os.replace(old_dir, trash_dir)
                if not old_dir.exists():
                    with _CACHE_LOCK:
                        _VERIFIED_CACHE.pop((str(old_dir.resolve()), old_dir.name), None)
                    unlink_lock = True
            if unlink_lock:
                lock_file.unlink(missing_ok=True)
        if trash_dir is not None and trash_dir.exists():
            shutil.rmtree(trash_dir, ignore_errors=True)


def publish_generation(
    data_dir: Path,
    staging_db: Path,
    staged_changelog: Path | None,
    staging_report: Path,
    *,
    keep_generations: int = 3,
    legacy_changelog_path: Path | None = None,
    prepare_changelog: Callable[[Path, Path, str | None], Path] | None = None,
) -> dict[str, Any]:
    """Publish a verified immutable generation bundle, flip pointer, and sync legacy paths."""
    pointer = data_dir / "active_generation.json"
    generations_root = data_dir / "generations"
    leases_dir = data_dir / ".leases"
    pub_lock = data_dir / ".lcc-publish.lock"
    coord_lock = leases_dir / ".coord.lock"
    data_dir.mkdir(parents=True, exist_ok=True)
    if data_dir.is_symlink() or pointer.is_symlink():
        raise GenerationError("Generation target contains a symlink")

    with _acquire_lock(pub_lock, exclusive=True, blocking=False) as got_pub:
        if not got_pub:
            raise GenerationError(f"Concurrent generation publisher holds lock: {pub_lock}")
        generations_root.mkdir(parents=True, exist_ok=True)
        leases_dir.mkdir(parents=True, exist_ok=True)
        if generations_root.is_symlink() or leases_dir.is_symlink():
            raise GenerationError("Generation support directory must not be a symlink")
        _reject_sidecars(staging_db)
        _reject_sidecars(data_dir / "lcc_search.db")

        eff_legacy_cl = legacy_changelog_path or (data_dir / "daily_changelog.json")
        with _acquire_lock(coord_lock, exclusive=True, blocking=True) as got_coord:
            if not got_coord:
                raise GenerationError("Unable to acquire generation coordinator lock")
            _recover_pending_legacy_sync(data_dir, eff_legacy_cl)

        with open_generation(data_dir / "lcc_search.db", eff_legacy_cl) as (
            prev_db,
            prev_cl,
            prev_gen_id,
        ):
            prev_pointer_bytes = pointer.read_bytes() if pointer.exists() else None
            if prepare_changelog is not None:
                changelog_src = prepare_changelog(prev_db, prev_cl, prev_gen_id)
            elif staged_changelog is not None:
                changelog_src = staged_changelog
            else:
                raise GenerationError("Either staged_changelog or prepare_changelog is required")

        now = dt.datetime.now(dt.timezone.utc)
        gen_id = f"{now.strftime('%Y%m%dT%H%M%S.%fZ')}-{uuid.uuid4().hex[:8]}"
        tmp_dir = generations_root / f".tmp-{gen_id}"
        final_dir = generations_root / gen_id
        tmp_dir.mkdir()
        try:
            sources = {
                "db": ("lcc_search.db", staging_db),
                "changelog": ("daily_changelog.json", changelog_src),
                "eval_report": ("last_eval_report.json", staging_report),
            }
            for _key, (fn, src) in sources.items():
                if not src.is_file() or src.stat().st_size == 0:
                    raise GenerationError(f"Staged artifact missing or empty: {fn}")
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
            _verify_bundle(tmp_dir, gen_id, force_hash=True)
            with _CACHE_LOCK:
                _VERIFIED_CACHE.pop((str(tmp_dir.resolve()), gen_id), None)
            os.replace(tmp_dir, final_dir)
            _fsync_dir(generations_root)
        except BaseException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

        legacy_pairs = [
            (final_dir / "lcc_search.db", data_dir / "lcc_search.db"),
            (final_dir / "daily_changelog.json", data_dir / "daily_changelog.json"),
            (final_dir / "last_eval_report.json", data_dir / "last_eval_report.json"),
        ]
        if eff_legacy_cl.resolve() != (data_dir / "daily_changelog.json").resolve():
            legacy_pairs.append((final_dir / "daily_changelog.json", eff_legacy_cl))

        pending_payload = json.dumps(
            {
                "generation_id": gen_id,
                "published_at_utc": now.isoformat(),
                "legacy_sync_pending": True,
            },
            indent=2,
        ).encode("utf-8")
        final_payload = json.dumps(
            {"generation_id": gen_id, "published_at_utc": now.isoformat()}, indent=2
        ).encode("utf-8")

        with _acquire_lock(coord_lock, exclusive=True, blocking=True) as got_coord:
            if not got_coord:
                shutil.rmtree(final_dir, ignore_errors=True)
                raise GenerationError("Unable to acquire generation coordinator lock")
            try:
                _atomic_write_file(data_dir, pointer, pending_payload)
                _sync_legacy_files(legacy_pairs, data_dir)
                _atomic_write_file(data_dir, pointer, final_payload)
            except BaseException as pub_exc:
                try:
                    if prev_pointer_bytes is not None:
                        _atomic_write_file(data_dir, pointer, prev_pointer_bytes)
                    else:
                        pointer.unlink(missing_ok=True)
                        _fsync_dir(data_dir)
                except OSError as ptr_exc:
                    raise GenerationError(
                        f"Publication failed ({pub_exc}) and pointer rollback failed ({ptr_exc}); "
                        f"keeping {gen_id}"
                    ) from pub_exc
                lock_file = leases_dir / f"{gen_id}.lock"
                removed_final = False
                with _acquire_lock(lock_file, exclusive=True, blocking=False) as got_gen:
                    if got_gen and final_dir.exists():
                        shutil.rmtree(final_dir, ignore_errors=True)
                        removed_final = True
                if removed_final:
                    lock_file.unlink(missing_ok=True)
                raise

        published = sorted(
            p
            for p in generations_root.iterdir()
            if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
        )
        keep_ids = {p.name for p in published[-max(keep_generations, 1) :]} | {gen_id}
        if prev_gen_id:
            keep_ids.add(prev_gen_id)
        _prune_old_generations(generations_root, leases_dir, coord_lock, keep_ids)
        return manifest


@contextlib.contextmanager
def open_generation(
    db_path: Path,
    changelog_path: Path,
    *,
    pinned_id: str | None = None,
) -> Iterator[tuple[Path, Path, str | None]]:
    """Acquire an OS-backed reader lease and yield verified (db_path, changelog_path, gen_id)."""
    if pinned_id is not None and (not GEN_ID_RE.fullmatch(pinned_id) or pinned_id in {".", ".."}):
        raise GenerationPinFormatError("Invalid generation_id format")
    data_dir = db_path.parent
    pointer = data_dir / "active_generation.json"
    if db_path.name == "lcc_search.db" and (data_dir.is_symlink() or pointer.is_symlink()):
        raise GenerationError("Active generation path contains a symlink")
    if db_path.name != "lcc_search.db":
        if pinned_id is not None:
            raise GenerationConflictError("Pinned generation is unavailable for custom DB paths")
        yield db_path, changelog_path, None
        return

    generations_root = data_dir / "generations"
    leases_dir = data_dir / ".leases"
    coord_lock = leases_dir / ".coord.lock"
    if generations_root.is_symlink() or (leases_dir.exists() and leases_dir.is_symlink()):
        raise GenerationError("Generation directory is a symlink")

    if not pointer.exists():
        if pinned_id is not None:
            raise GenerationConflictError("Pinned generation is unavailable")
        try:
            leases_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            if exc.errno == errno.EROFS:
                yield db_path, changelog_path, None
                return
            raise GenerationError("Unable to initialize generation lease directory") from exc
        with _acquire_lock(coord_lock, exclusive=False, blocking=True) as got_coord:
            if not got_coord:
                raise GenerationError("Unable to acquire generation coordinator lock")
            if not pointer.exists():
                yield db_path, changelog_path, None
                return

    for _ in range(4):
        acquired_gen_lock: Any = None
        with _acquire_lock(coord_lock, exclusive=False, blocking=True) as got_coord:
            if not got_coord:
                raise GenerationError("Unable to acquire generation coordinator lock")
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
            if gen_dir.is_symlink():
                raise GenerationError(f"Generation directory is a symlink: {gen_id}")
            if not gen_dir.is_dir():
                if pinned_id is not None:
                    raise GenerationConflictError(f"Pinned generation unavailable: {gen_id}")
                continue
            lock_file = leases_dir / f"{gen_id}.lock"
            gen_cm = _acquire_lock(lock_file, exclusive=False, blocking=False)
            got_gen = gen_cm.__enter__()
            if not got_gen:
                gen_cm.__exit__(None, None, None)
                if pinned_id is not None:
                    raise GenerationConflictError(f"Pinned generation unavailable: {gen_id}")
                continue
            acquired_gen_lock = (gen_cm, gen_dir, gen_id)

        gen_cm, gen_dir, gen_id = acquired_gen_lock
        try:
            yield _verify_bundle(gen_dir, gen_id)
            return
        finally:
            gen_cm.__exit__(None, None, None)

    raise GenerationError("Active generation rotated repeatedly during resolution")
