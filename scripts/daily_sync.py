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
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from collections import Counter, defaultdict
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_DOC_EXTENSIONS = (".pdf", ".docx", ".html", ".xlsx", ".csv")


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
        return {"pots": {}, "compliance": {}, "lpas": {}, "available": False}
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        pot_columns = {row[1] for row in conn.execute("PRAGMA table_info(pots)")}
        wanted = (
            "pot_id", "lpa_code", "lpa_name", "reporting_year", "funding_stream", "category",
            "status", "amount_gbp", "planning_ref", "site_address", "description", "source_url",
            "page_number", "table_ref", "verbatim_row_label", "reporting_basis", "stable_source_id",
            "source_identity_verified",
        )
        fields = [field for field in wanted if field in pot_columns]
        pots = {row["pot_id"]: dict(row) for row in conn.execute(f"SELECT {', '.join(fields)} FROM pots")}
        lpas = {row["lpa_code"]: dict(row) for row in conn.execute("SELECT * FROM lpas")}
        comp = {code: info["compliance_status"] for code, info in lpas.items()}
        return {"pots": pots, "compliance": comp, "lpas": lpas, "available": True}
    finally:
        conn.close()


def _record_evidence(record: dict[str, Any]) -> dict[str, Any]:
    citation_complete = _has_complete_row_citation(record)
    return {
        "title": record.get("site_address") or record.get("verbatim_row_label"),
        "funding_stream": record.get("funding_stream"),
        "status": record.get("status"),
        "amount_gbp": record.get("amount_gbp") if citation_complete else None,
        "reporting_basis": record.get("reporting_basis"),
        "citation": {field: record.get(field) for field in ("source_url", "page_number", "table_ref", "verbatim_row_label")},
    }


def _has_complete_row_citation(record: dict[str, Any]) -> bool:
    source_url = record.get("source_url")
    page = record.get("page_number")
    try:
        parsed_url = urlsplit(source_url) if isinstance(source_url, str) else None
    except ValueError:
        parsed_url = None
    valid_page = (
        isinstance(page, int) and not isinstance(page, bool) and page > 0
    ) or (isinstance(page, str) and bool(page.strip()))
    return bool(
        parsed_url is not None
        and parsed_url.scheme in {"http", "https"}
        and parsed_url.hostname
        and valid_page
        and isinstance(record.get("verbatim_row_label"), str)
        and record["verbatim_row_label"].strip()
    )


def _record_fingerprint(record: dict[str, Any]) -> tuple[Any, ...]:
    # Ordinal pot_id and geocoding are deliberately excluded.
    return tuple(record.get(field) for field in (
        "lpa_code", "reporting_year", "funding_stream", "category", "status", "amount_gbp", "planning_ref",
        "site_address", "description", "source_url", "page_number", "table_ref", "verbatim_row_label", "reporting_basis",
    ))


def _verified_ids(records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        identity = record.get("stable_source_id")
        if record.get("source_identity_verified") == 1 and isinstance(identity, str) and identity.strip():
            by_id[identity].append(record)
    return by_id


def _years(records: list[dict[str, Any]]) -> set[str]:
    return {str(record["reporting_year"]) for record in records if record.get("reporting_year")}


def _is_comparable(old: dict[str, Any], new: dict[str, Any], previous: list[dict], current: list[dict]) -> bool:
    published = {"published_on_time", "published_late"}

    def review_clear(lpa: dict[str, Any]) -> bool:
        if lpa.get("needs_human_review") not in (0, False):
            return False
        raw_quarantine = lpa.get("quarantined_funding_streams_json")
        if not isinstance(raw_quarantine, str):
            return False
        try:
            quarantine = json.loads(raw_quarantine)
        except (TypeError, json.JSONDecodeError):
            return False
        return isinstance(quarantine, list) and not quarantine

    return bool(
        old and new and old.get("compliance_status") in published and new.get("compliance_status") in published
        and review_clear(old) and review_clear(new)
        and old.get("source_url") and old.get("source_url") == new.get("source_url")
        and old.get("reporting_year") and old.get("reporting_year") == new.get("reporting_year")
        and len(_years(previous)) == 1 and _years(previous) == _years(current)
        and all(record.get("reporting_year") for record in previous + current)
    )


def compute_diff(old_snap: dict[str, Any], new_snap: dict[str, Any]) -> dict[str, Any]:
    status_changes = [
        {"lpa_code": code, "from": old_snap["compliance"].get(code), "to": status}
        for code, status in new_snap["compliance"].items()
        if old_snap["compliance"].get(code) and old_snap["compliance"].get(code) != status
    ]
    events: list[dict[str, Any]] = []
    incomplete: list[str] = []
    old_lpas = old_snap.get("lpas") or {}
    new_lpas = new_snap.get("lpas") or {}
    for code in sorted(set(old_lpas) | set(new_lpas)):
        old_lpa = old_lpas.get(code)
        current_lpa = new_lpas.get(code)
        if not old_lpa or not current_lpa:
            lpa = current_lpa or old_lpa or {}
            events.append({
                "lpa_code": code,
                "lpa_name": lpa.get("lpa_name") or code,
                "reporting_year": None,
                "kind": "coverage_changed",
                "source_url": lpa.get("source_url"),
                "previous_status": old_lpa.get("compliance_status") if old_lpa else None,
                "current_status": current_lpa.get("compliance_status") if current_lpa else None,
            })
            incomplete.append(code)
            continue
        previous = [r for r in old_snap["pots"].values() if r.get("lpa_code") == code]
        current = [r for r in new_snap["pots"].values() if r.get("lpa_code") == code]
        years = _years(current)
        common = {"lpa_code": code, "lpa_name": current_lpa.get("lpa_name") or code,
                  "reporting_year": next(iter(years)) if len(years) == 1 else None}
        published = {"published_on_time", "published_late"}
        if current_lpa.get("compliance_status") in published and old_lpa.get("compliance_status") not in published:
            events.append({**common, "kind": "report_recorded", "source_url": current_lpa.get("source_url"),
                           "previous_status": old_lpa.get("compliance_status"),
                           "current_status": current_lpa.get("compliance_status")})
        elif old_lpa.get("compliance_status") and current_lpa.get("compliance_status") and (
            old_lpa["compliance_status"] != current_lpa["compliance_status"]
        ):
            events.append({**common, "kind": "coverage_changed", "source_url": current_lpa.get("source_url"),
                           "previous_status": old_lpa.get("compliance_status"),
                           "current_status": current_lpa.get("compliance_status")})
        coverage_metadata_changed = any(
            old_lpa.get(field) != current_lpa.get(field)
            for field in ("source_url", "reporting_year", "quarantined_funding_streams_json")
        )
        if coverage_metadata_changed and not (
            current_lpa.get("compliance_status") in published and old_lpa.get("compliance_status") not in published
        ) and old_lpa.get("compliance_status") == current_lpa.get("compliance_status"):
            events.append({**common, "kind": "coverage_changed", "source_url": current_lpa.get("source_url"),
                           "previous_status": old_lpa.get("compliance_status"),
                           "current_status": current_lpa.get("compliance_status")})
        if old_lpa.get("needs_human_review") != current_lpa.get("needs_human_review"):
            events.append({**common, "kind": "review_scope_changed", "source_url": current_lpa.get("source_url"),
                           "needs_review": current_lpa.get("needs_human_review")})
        if not _is_comparable(old_lpa, current_lpa, previous, current):
            incomplete.append(code)
            continue
        old_ids, new_ids = _verified_ids(previous), _verified_ids(current)
        for stable_id in old_ids.keys() & new_ids.keys():
            if len(old_ids[stable_id]) != 1 or len(new_ids[stable_id]) != 1:
                continue
            old_record, new_record = old_ids[stable_id][0], new_ids[stable_id][0]
            changed = []
            if old_record.get("status") != new_record.get("status"):
                changed.append("status")
            basis = old_record.get("reporting_basis")
            same_amount_scope = bool(
                old_record.get("funding_stream") == new_record.get("funding_stream")
                and old_record.get("status") == new_record.get("status")
                and basis in {"in_year", "cumulative"}
                and basis == new_record.get("reporting_basis")
            )
            if (
                same_amount_scope
                and _has_complete_row_citation(old_record)
                and _has_complete_row_citation(new_record)
                and old_record.get("amount_gbp") is not None
                and new_record.get("amount_gbp") is not None
                and old_record["amount_gbp"] != new_record["amount_gbp"]
            ):
                changed.append("amount_gbp")
            citations_usable = _has_complete_row_citation(old_record) and _has_complete_row_citation(new_record)
            if changed and citations_usable:
                events.append({**common, "kind": "record_changed", "changed_fields": changed,
                               "amount_comparison": "comparable" if same_amount_scope else "unknown",
                               "before": _record_evidence(old_record), "after": _record_evidence(new_record)})
            elif changed:
                incomplete.append(code)
        complete_ids = (
            sum(len(rows) for rows in old_ids.values()) == len(previous)
            and sum(len(rows) for rows in new_ids.values()) == len(current)
            and all(len(rows) == 1 for rows in list(old_ids.values()) + list(new_ids.values()))
        )
        if complete_ids:
            for stable_id in sorted(new_ids.keys() - old_ids.keys()):
                record = new_ids[stable_id][0]
                if _has_complete_row_citation(record):
                    events.append({**common, "kind": "record_added", "record": _record_evidence(record)})
                else:
                    incomplete.append(code)
            for stable_id in sorted(old_ids.keys() - new_ids.keys()):
                record = old_ids[stable_id][0]
                if _has_complete_row_citation(record):
                    events.append({**common, "kind": "record_removed", "record": _record_evidence(record)})
                else:
                    incomplete.append(code)
        else:
            incomplete.append(code)
            matched_ids = {key for key in old_ids.keys() & new_ids.keys()
                           if len(old_ids[key]) == 1 and len(new_ids[key]) == 1}
            unmatched_old = [record for record in previous if not (
                record.get("source_identity_verified") == 1 and record.get("stable_source_id") in matched_ids
            )]
            unmatched_new = [record for record in current if not (
                record.get("source_identity_verified") == 1 and record.get("stable_source_id") in matched_ids
            )]
            if Counter(map(_record_fingerprint, unmatched_old)) != Counter(map(_record_fingerprint, unmatched_new)):
                events.append({**common, "kind": "index_details_changed", "source_url": current_lpa.get("source_url")})

    baseline_available = bool(old_lpas) and old_snap.get("available", True)
    counts_known = baseline_available and set(old_lpas) == set(new_lpas) and not incomplete
    return {
        # Compatibility keys: counts are null when comparison is incomplete.
        # Never expose ordinal pot IDs as evidence of additions.
        "new_pots_count": sum(event["kind"] == "record_added" for event in events) if counts_known else None,
        "new_pot_ids": [],
        "removed_pots_count": sum(event["kind"] == "record_removed" for event in events) if counts_known else None,
        "compliance_transitions": status_changes,
        "events": events,
        "identity_comparison_incomplete_lpas": sorted(set(incomplete)),
        "baseline_available": baseline_available,
        "record_counts_complete": counts_known,
    }


def run_step(cmd: list[str], label: str, cwd: Path = REPO_ROOT) -> None:
    print(f"\n>>> [{label}] {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(cwd))
    if proc.returncode != 0:
        raise RuntimeError(f"Step '{label}' failed with exit code {proc.returncode}")


def append_changelog(path: Path, entry: dict[str, Any]) -> None:
    history = _read_changelog_history(path)
    history.insert(0, entry)
    _atomic_write_json(path, history[:90])


def _read_changelog_history(path: Path) -> list[Any]:
    history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    if not isinstance(history, list):
        raise ValueError("Changelog must contain a list of sync runs")
    return history


def _atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            json.dump(value, temp_file, indent=2)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


@contextmanager
def _exclusive_refresh_lock(path: Path):
    """Serialize refresh, recovery, promotion and changelog transactions across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock_file:
        if os.name == "nt":
            msvcrt: Any = __import__("msvcrt")

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl: Any = __import__("fcntl")

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _serialize_daily_refresh(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        with _exclusive_refresh_lock(REPO_ROOT / "data" / ".daily_sync.lock"):
            return func(*args, **kwargs)

    return wrapped


class ProductionPublicationPendingError(RuntimeError):
    """The new production index is live and its pending changelog entry needs recovery."""


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def recover_pending_changelog(prod_db: Path, changelog_path: Path, pending_path: Path) -> None:
    if not pending_path.exists():
        return
    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    if not isinstance(pending, dict) or not isinstance(pending.get("entry"), dict):
        raise ValueError(f"Pending changelog record at {pending_path} is invalid")
    if prod_db.exists() and _file_sha256(prod_db) == pending.get("promoted_db_sha256"):
        run_id = pending["entry"].get("run_at_utc")
        history = _read_changelog_history(changelog_path)
        if not any(isinstance(item, dict) and item.get("run_at_utc") == run_id for item in history):
            append_changelog(changelog_path, pending["entry"])
    pending_path.unlink()


def build_stage2_validation_commands(
    parsed_dir: Path,
    raw_dir: Path,
    cache_path: Path,
    *,
    is_fixture_run: bool = False,
) -> list[tuple[list[str], str]]:
    """Construct Stage 2.2 validation & provenance commands (H5.2)."""
    val_cmd = [
        sys.executable,
        "scripts/extract_and_validate.py",
        "--parsed-dir",
        str(parsed_dir),
        "--schema",
        "config/ifs_schema.json",
    ]
    if not is_fixture_run and has_downloaded_raw_files(raw_dir):
        val_cmd.extend(["--raw-dir", str(raw_dir)])

    steps: list[tuple[list[str], str]] = [(val_cmd, "Stage 2.2a Schema & Reconciliation")]
    if not is_fixture_run and cache_path.exists():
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


@_serialize_daily_refresh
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

    raw_dir = REPO_ROOT / args.raw_dir
    cache_path = REPO_ROOT / args.cache
    staging_db = REPO_ROOT / "data" / "lcc_search.staging.db"
    prod_db = REPO_ROOT / "data" / "lcc_search.db"
    changelog_path = REPO_ROOT / "data" / "daily_changelog.json"
    pending_changelog_path = REPO_ROOT / "data" / ".daily_changelog.pending.json"

    remote_events = []
    if args.check_remote:
        remote_events = check_remote_headers(REPO_ROOT / "config" / "london_lpas.csv", raw_dir / "manifest.json")

    recover_pending_changelog(prod_db, changelog_path, pending_changelog_path)
    _read_changelog_history(changelog_path)
    old_snap = snapshot_db_summary(prod_db)

    # Stage 2.2: Validate schema, Reg 121A arithmetic, optional raw binaries & geocode cache provenance
    for cmd, label in build_stage2_validation_commands(
        parsed_dir,
        raw_dir,
        cache_path,
        is_fixture_run=is_fixture_run,
    ):
        run_step(cmd, label)

    # Stage 2.3: Build staging hybrid index
    run_step(
        [
            sys.executable,
            "scripts/retrieval_engine.py",
            "build",
            "--parsed-dir",
            str(parsed_dir),
            "--lpas",
            "config/london_lpas.csv",
            "--hotspots",
            "config/lcc_danger_hotspots_2026.json",
            "--db",
            str(staging_db),
        ],
        "Stage 2.3 Build Staging Hybrid Index",
    )

    # Stage 2.4: Enforce blocking CI retrieval gates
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
            "data/last_eval_report.json",
        ],
        "Stage 2.4 Retrieval CI Gates (--enforce-gates)",
    )

    # Stage 2.5: Atomic promotion ONLY after --enforce-gates passes
    new_snap = snapshot_db_summary(staging_db)
    diff = compute_diff(old_snap, new_snap)
    entry = {
        "run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "parsed_source": str(parsed_dir.relative_to(REPO_ROOT)),
        "gates_passed": True,
        "outcome": "completed_with_warnings" if any(e.get("event") == "head_check_error" for e in remote_events) else "completed",
        "event_schema_version": 2,
        "remote_events": remote_events,
        "diff": diff,
    }
    _atomic_write_json(
        pending_changelog_path,
        {"promoted_db_sha256": _file_sha256(staging_db), "entry": entry},
    )
    production_promoted = False
    try:
        os.replace(staging_db, prod_db)
        production_promoted = True
        append_changelog(changelog_path, entry)
        pending_changelog_path.unlink(missing_ok=True)
    except Exception as exc:
        if not production_promoted:
            raise
        raise ProductionPublicationPendingError(
            f"Production index was promoted; changelog publication is pending recovery: {exc}"
        ) from exc
    print(f"\nSUCCESS: Promoted {staging_db.name} -> {prod_db.name}. Changelog updated.")
    return 0


def main_recording_failures() -> int:
    try:
        return main()
    except Exception as exc:
        if isinstance(exc, ProductionPublicationPendingError):
            print(str(exc), file=sys.stderr)
            return 1
        try:
            append_changelog(
                REPO_ROOT / "data" / "daily_changelog.json",
                {
                    "run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "parsed_source": None,
                    "gates_passed": None,
                    "outcome": "failed",
                    "production_promoted": False,
                    "event_schema_version": 2,
                    "error": str(exc),
                    "remote_events": [],
                    "diff": {},
                },
            )
        except Exception as log_exc:
            print(f"Could not record failed refresh: {log_exc}", file=sys.stderr)
        print(f"Refresh did not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main_recording_failures())
