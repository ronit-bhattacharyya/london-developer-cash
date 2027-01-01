#!/usr/bin/env python3
"""
Daily Incremental Tracker Refresh for London Developer Cash Search Engine.

Workflow:
  1. Checks HTTP ETag / Last-Modified / SHA-256 for seeded IFS URLs in config/london_lpas.csv
     (when --check-remote is enabled) and logs newly published or updated IFS statements
     without overwriting existing sha256/local_path provenance in raw/manifest.json.
  2. Runs Stage 2 validation (scripts/extract_and_validate.py, auto-enabling --raw-dir when
     downloaded council binaries exist locally) and geocode cache provenance verification
     (scripts/geocode_pots.py --verify-cache).
  3. Rebuilds staging hybrid index (scripts/retrieval_engine.py build -> data/lcc_search.staging.db).
  4. Runs blocking CI quality gates (eval/eval_retrieval.py --enforce-gates).
  5. ONLY if gates exit 0, atomically swaps staging DB -> data/lcc_search.db and appends
     diffs (new pots, compliance transitions, expiring clawbacks) to data/daily_changelog.json.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, cast

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_DOC_EXTENSIONS = (".pdf", ".docx", ".html", ".xlsx", ".csv")


@contextmanager
def _production_promotion_lock(lock_path: Path) -> Iterator[None]:
    """Serialize the final production database replacement across processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_api = cast(Any, msvcrt)
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            lock_api.locking(lock_file.fileno(), lock_api.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                lock_api.locking(lock_file.fileno(), lock_api.LK_UNLCK, 1)
        else:
            import fcntl

            lock_api = cast(Any, fcntl)
            lock_api.flock(lock_file.fileno(), lock_api.LOCK_EX)
            try:
                yield
            finally:
                lock_api.flock(lock_file.fileno(), lock_api.LOCK_UN)


def has_downloaded_raw_files(raw_dir: Path) -> bool:
    """Return True if raw_dir contains downloaded council source binaries (gitignored in CI)."""
    if not raw_dir.exists():
        return False
    for p in raw_dir.rglob("*"):
        if p.is_file() and p.suffix.lower() in RAW_DOC_EXTENSIONS:
            return True
    return False


def check_remote_headers(lpas_csv: Path, manifest_path: Path) -> list[dict[str, Any]]:
    manifest: dict[str, Any] = (
        json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    )
    changes: list[dict[str, Any]] = []
    with lpas_csv.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            url = (row.get("seed_ifs_2025_26_url") or "").strip()
            if not url:
                continue
            code = row["lpa_code"]
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "LCC-IFS-DailyTracker/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    etag = resp.headers.get("ETag")
                    last_mod = resp.headers.get("Last-Modified")
                    prev = manifest.get(code)
                    had_prev = isinstance(prev, dict) and bool(prev)
                    prev_dict = prev if isinstance(prev, dict) else {}
                    known_etag = prev_dict.get("remote_etag") if "remote_etag" in prev_dict else prev_dict.get("etag")
                    known_last_mod = (
                        prev_dict.get("remote_last_modified")
                        if "remote_last_modified" in prev_dict
                        else prev_dict.get("last_modified")
                    )

                    if known_etag != etag or known_last_mod != last_mod:
                        changes.append(
                            {
                                "lpa_code": code,
                                "lpa_name": row["lpa_name"],
                                "url": url,
                                "event": "document_updated" if had_prev else "document_discovered",
                                "etag": etag,
                                "last_modified": last_mod,
                            }
                        )
                        # H5.1: Merge in place so sha256, local_path, bytes_written & status are preserved
                        entry = manifest.setdefault(code, {})
                        if not isinstance(entry, dict):
                            entry = {}
                            manifest[code] = entry
                        entry.setdefault("lpa_name", row["lpa_name"])
                        entry.update(
                            {
                                # Keep the artifact URL tied to its stored digest/path.
                                # The current registry URL is remote polling metadata only.
                                "remote_url": url,
                                "remote_etag": etag,
                                "remote_last_modified": last_mod,
                                "checked_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                            }
                        )
            except Exception as exc:
                changes.append(
                    {
                        "lpa_code": code,
                        "lpa_name": row["lpa_name"],
                        "url": url,
                        "event": "head_check_error",
                        "error": str(exc),
                    }
                )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return changes


def snapshot_db_summary(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        return {"pots": {}, "compliance": {}}
    conn = sqlite3.connect(str(db_path))
    pots = {
        r[0]: {"lpa_code": r[1], "amount_gbp": r[2], "status": r[3]}
        for r in conn.execute("SELECT pot_id, lpa_code, amount_gbp, status FROM pots")
    }
    comp = {r[0]: r[1] for r in conn.execute("SELECT lpa_code, compliance_status FROM lpas")}
    conn.close()
    return {"pots": pots, "compliance": comp}


def compute_diff(old_snap: dict[str, Any], new_snap: dict[str, Any]) -> dict[str, Any]:
    new_pots = sorted(set(new_snap["pots"]) - set(old_snap["pots"]))
    removed_pots = sorted(set(old_snap["pots"]) - set(new_snap["pots"]))
    status_changes = [
        {"lpa_code": code, "from": old_snap["compliance"].get(code), "to": status}
        for code, status in new_snap["compliance"].items()
        if old_snap["compliance"].get(code) and old_snap["compliance"].get(code) != status
    ]
    return {
        "new_pots_count": len(new_pots),
        "new_pot_ids": new_pots[:25],
        "removed_pots_count": len(removed_pots),
        "compliance_transitions": status_changes,
    }


def _snapshot_parsed_dir(parsed_dir: Path, snapshot_dir: Path) -> dict[str, str]:
    """Copy parsed JSON records into an immutable per-run snapshot and return filename->sha256 digests."""
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    for src in sorted(parsed_dir.glob("*.json")):
        dst = snapshot_dir / src.name
        shutil.copy2(src, dst)
        digests[src.name] = hashlib.sha256(dst.read_bytes()).hexdigest()
    return digests


def _verify_snapshot_unchanged(snapshot_dir: Path, expected_digests: dict[str, str]) -> None:
    current = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(snapshot_dir.glob("*.json"))
    }
    if current != expected_digests:
        raise RuntimeError("Parsed snapshot changed between validation and promotion; aborting promotion.")


def _validate_staging_db_path(
    staging_db: Path,
    prod_db: Path,
    reserved_paths: list[Path],
) -> None:
    """Reject staging DB collisions with production DB, lock file, reports, changelog, or SQLite sidecars."""
    staging_res = staging_db.resolve()
    staging_family = {staging_res} | {Path(f"{staging_res}{ext}") for ext in ("-wal", "-shm", "-journal")}

    forbidden: set[Path] = set()
    for base in [prod_db, *reserved_paths]:
        b_res = base.resolve()
        forbidden.add(b_res)
        for ext in ("-wal", "-shm", "-journal"):
            forbidden.add(Path(f"{b_res}{ext}"))

    for candidate in staging_family:
        if candidate in forbidden:
            raise RuntimeError(
                f"The staging database path ({staging_db}) must not collide with production or control files ({candidate.name})"
            )
        for target in forbidden:
            if candidate.exists() and target.exists() and os.path.samefile(candidate, target):
                raise RuntimeError(
                    f"The staging database path ({staging_db}) aliases a reserved file ({target.name})"
                )


def _load_and_precheck_changelog(changelog_path: Path) -> list[dict[str, Any]]:
    """Pre-read and validate changelog JSON & writability BEFORE replacing production DB."""
    changelog_path.parent.mkdir(parents=True, exist_ok=True)
    if changelog_path.exists():
        loaded = json.loads(changelog_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, list):
            raise RuntimeError(f"Changelog at {changelog_path} is not a JSON array; aborting promotion.")
        if not os.access(changelog_path, os.W_OK):
            raise RuntimeError(f"Changelog at {changelog_path} is not writable; aborting promotion.")
        return loaded
    if not os.access(changelog_path.parent, os.W_OK):
        raise RuntimeError(f"Changelog directory {changelog_path.parent} is not writable; aborting promotion.")
    return []


def run_step(cmd: list[str], label: str, cwd: Path = REPO_ROOT) -> None:
    print(f"\n>>> [{label}] {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(cwd))
    if proc.returncode != 0:
        raise RuntimeError(f"Step '{label}' failed with exit code {proc.returncode}")


def build_stage2_validation_commands(
    parsed_dir: Path,
    raw_dir: Path,
    cache_path: Path,
    *,
    is_fixture_run: bool = False,
    require_raw_audit: bool = False,
) -> list[tuple[list[str], str]]:
    """Construct Stage 2.2 validation & provenance commands (H5.2)."""
    raw_files_available = has_downloaded_raw_files(raw_dir)
    if require_raw_audit and not is_fixture_run and not raw_files_available:
        raise RuntimeError("Live promotion requires a strict raw-source audit, but no downloaded raw files are available")

    val_cmd = [
        sys.executable,
        "scripts/extract_and_validate.py",
        "--parsed-dir",
        str(parsed_dir),
        "--schema",
        "config/ifs_schema.json",
    ]
    if not is_fixture_run and raw_files_available:
        val_cmd.extend(["--raw-dir", str(raw_dir)])
        if require_raw_audit:
            val_cmd.append("--audit-strict")

    steps: list[tuple[list[str], str]] = [(val_cmd, "Stage 2.2a Schema & Reconciliation")]
    if not is_fixture_run:
        steps.append(
            (
                [
                    sys.executable,
                    "scripts/geocode_pots.py",
                    "--parsed-dir",
                    str(parsed_dir),
                    "--cache",
                    str(cache_path),
                    "--verify-cache",
                ],
                "Stage 2.2b Geocode Cache Provenance (--verify-cache)",
            )
        )
    return steps


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily LCC Developer Cash sync + gated index promotion")
    parser.add_argument("--parsed-dir", default="parsed", type=str)
    parser.add_argument(
        "--golden",
        default=None,
        type=str,
        help="Golden queries JSON (auto-selects fixtures suite for sample_data/parsed)",
    )
    parser.add_argument("--raw-dir", default="raw", type=str, help="Local raw/ directory for SHA-256 & page checks")
    parser.add_argument("--cache", default="data/geocode_cache.json", type=str, help="Geocode cache JSON path")
    parser.add_argument("--check-remote", action="store_true", help="Issue HEAD checks against seeded council URLs")
    parser.add_argument(
        "--no-promote",
        action="store_true",
        help="Build and gate a staging index without replacing the production database",
    )
    parser.add_argument(
        "--skip-evaluation",
        action="store_true",
        help="Leave retrieval evaluation to an orchestrating workflow; requires --no-promote",
    )
    parser.add_argument(
        "--staging-db",
        default=None,
        type=str,
        help="Staging database path (defaults to a unique file under data/)",
    )
    args = parser.parse_args()

    parsed_dir = REPO_ROOT / args.parsed_dir
    if not any(parsed_dir.glob("*.json")):
        print(f"No live JSONs in {parsed_dir}; falling back to sample_data/parsed for smoke sync.")
        parsed_dir = REPO_ROOT / "sample_data" / "parsed"

    is_fixture_run = parsed_dir.resolve() == (REPO_ROOT / "sample_data" / "parsed").resolve()

    if args.golden:
        golden_path = args.golden
    elif is_fixture_run:
        golden_path = "eval/golden_queries_fixtures.json"
    else:
        golden_path = "eval/golden_queries.json"

    if args.skip_evaluation and not args.no_promote:
        raise RuntimeError("--skip-evaluation requires --no-promote")
    if not is_fixture_run and not args.no_promote:
        requested_golden = Path(golden_path)
        if not requested_golden.is_absolute():
            requested_golden = REPO_ROOT / requested_golden
        canonical_golden = REPO_ROOT / "eval" / "golden_queries.json"
        if requested_golden.resolve() != canonical_golden.resolve():
            raise RuntimeError(f"Live database promotion requires the canonical golden suite at {canonical_golden}")

    raw_dir = REPO_ROOT / args.raw_dir
    cache_path = REPO_ROOT / args.cache
    staging_arg = (
        Path(args.staging_db)
        if args.staging_db
        else Path("data") / "staging" / f"lcc_search.staging.{uuid.uuid4().hex}.db"
    )
    staging_db = (staging_arg if staging_arg.is_absolute() else REPO_ROOT / staging_arg).resolve()
    prod_db = REPO_ROOT / "data" / "lcc_search.db"
    promotion_lock = REPO_ROOT / "data" / "lcc_search.promotion.lock"
    changelog_path = REPO_ROOT / "data" / "daily_changelog.json"
    eval_report_path = REPO_ROOT / "data" / "last_eval_report.json"

    _validate_staging_db_path(
        staging_db,
        prod_db,
        [promotion_lock, changelog_path, eval_report_path, cache_path],
    )
    staging_db.parent.mkdir(parents=True, exist_ok=True)

    if not is_fixture_run and not args.no_promote:
        if not has_downloaded_raw_files(raw_dir):
            raise RuntimeError("Live database promotion requires local downloaded raw documents for local-document audit")
        if not cache_path.exists():
            raise RuntimeError(f"Live database promotion requires geocode provenance cache at {cache_path}")

    remote_events = []
    if args.check_remote:
        remote_events = check_remote_headers(REPO_ROOT / "config" / "london_lpas.csv", raw_dir / "manifest.json")

    # Validate, build, evaluate, and promote from one immutable parsed snapshot under one lock
    # so the records built and promoted are byte-identical to those that passed local-document audit.
    with _production_promotion_lock(promotion_lock):
        with tempfile.TemporaryDirectory(prefix="lcc_sync_snapshot_") as snap_root:
            snapshot_parsed_dir = Path(snap_root) / "parsed"
            snapshot_digests = _snapshot_parsed_dir(parsed_dir, snapshot_parsed_dir)

            for cmd, label in build_stage2_validation_commands(
                snapshot_parsed_dir,
                raw_dir,
                cache_path,
                is_fixture_run=is_fixture_run,
                require_raw_audit=not is_fixture_run and not args.no_promote,
            ):
                run_step(cmd, label)

            run_step(
                [
                    sys.executable,
                    "scripts/retrieval_engine.py",
                    "build",
                    "--parsed-dir",
                    str(snapshot_parsed_dir),
                    "--lpas",
                    "config/london_lpas.csv",
                    "--hotspots",
                    "config/lcc_danger_hotspots_2026.json",
                    "--db",
                    str(staging_db),
                ],
                "Stage 2.3 Build Staging Hybrid Index",
            )

            if not args.skip_evaluation:
                run_step(
                    [
                        sys.executable,
                        "eval/eval_retrieval.py",
                        "--db",
                        str(staging_db),
                        "--golden",
                        golden_path,
                        "--enforce-gates",
                        "--report-out",
                        str(eval_report_path),
                    ],
                    "Stage 2.4 Retrieval CI Gates (--enforce-gates)",
                )
            else:
                print("Stage 2.4 evaluation delegated to the calling workflow.")

            if is_fixture_run or args.no_promote:
                label = "fixture smoke run" if is_fixture_run else "--no-promote requested"
                gate_status = (
                    "index build completed; evaluation delegated"
                    if args.skip_evaluation
                    else "staging build and gates passed"
                )
                print(f"\nSUCCESS: {gate_status}; production database was not replaced ({label}).")
                return 0

            # Re-verify snapshot integrity and pre-validate changelog before replacing production DB
            _verify_snapshot_unchanged(snapshot_parsed_dir, snapshot_digests)
            history = _load_and_precheck_changelog(changelog_path)

            old_snap = snapshot_db_summary(prod_db)
            new_snap = snapshot_db_summary(staging_db)
            diff = compute_diff(old_snap, new_snap)
            os.replace(staging_db, prod_db)

            history.insert(
                0,
                {
                    "run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "parsed_source": str(parsed_dir.relative_to(REPO_ROOT)),
                    "gates_passed": True,
                    "remote_events": remote_events,
                    "diff": diff,
                },
            )
            try:
                changelog_path.write_text(json.dumps(history[:90], indent=2), encoding="utf-8")
            except Exception as exc:
                raise RuntimeError(
                    f"POST-PROMOTION CHANGELOG WRITE FAILED (production DB was promoted to {prod_db}): {exc}"
                ) from exc
    print(f"\nSUCCESS: Promoted {staging_db.name} -> {prod_db.name}. Changelog updated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
