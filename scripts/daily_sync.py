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
  3. Rebuilds a uniquely named staging hybrid index.
  4. Runs blocking CI quality gates against a locked SQLite snapshot.
  5. ONLY if gates exit 0, publishes the snapshot transactionally and appends
     coverage and conservative index diffs to data/daily_changelog.json.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import errno
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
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
                print(f"Source check failed for {code}: {exc}", file=sys.stderr)
                changes.append(
                    {
                        "lpa_code": code,
                        "lpa_name": row["lpa_name"],
                        "url": url,
                        "event": "head_check_error",
                        "error": "Source check failed; see operator logs.",
                    }
                )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return changes


def snapshot_db_summary(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        return {"pots": {}, "compliance": {}, "lpas": {}, "available": False}
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("BEGIN")
        return snapshot_connection_summary(conn)
    finally:
        conn.close()


def snapshot_connection_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
    if not tables:
        return {"pots": {}, "compliance": {}, "lpas": {}, "available": False}
    if not {"pots", "lpas"}.issubset(tables):
        raise ValueError("Production index has incomplete schema")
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


def _valid_amount(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


KNOWN_STREAMS = {"S106", "Borough_CIL", "Neighbourhood_CIL", "S278"}
KNOWN_STATUSES = {"unallocated", "allocated_unspent", "secured_not_received", "spent_in_year"}


def _has_monetary_scope(record: dict[str, Any]) -> bool:
    return (record.get("funding_stream") in KNOWN_STREAMS and record.get("status") in KNOWN_STATUSES
            and record.get("reporting_basis") in {"in_year", "cumulative"}
            and _valid_amount(record.get("amount_gbp")))


def _record_evidence(record: dict[str, Any]) -> dict[str, Any]:
    citation_complete = _has_complete_row_citation(record)
    return {
        "title": record.get("site_address") or record.get("verbatim_row_label"),
        "funding_stream": record.get("funding_stream"),
        "status": record.get("status"),
        "amount_gbp": record.get("amount_gbp") if citation_complete and _has_monetary_scope(record) else None,
        "reporting_basis": record.get("reporting_basis"),
        "citation": {field: record.get(field) for field in ("source_url", "page_number", "table_ref", "verbatim_row_label")},
    }


def _safe_source_url(value: Any) -> str | None:
    if not isinstance(value, str) or value != value.strip() or any(ord(char) < 33 or ord(char) == 127 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        _ = parsed.port  # Reject malformed or out-of-range ports.
        return value if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password else None
    except ValueError:
        return None


def _has_complete_row_citation(record: dict[str, Any]) -> bool:
    page = record.get("page_number")
    page_text = str(page).strip() if not isinstance(page, bool) and page is not None else ""
    match = re.fullmatch(r"([1-9]\d{0,5})(?:\s*[-–—]\s*([1-9]\d{0,5}))?", page_text) if len(page_text) <= 32 else None
    valid_page = bool(match and (not match.group(2) or 0 <= int(match.group(2)) - int(match.group(1)) <= 10))
    return bool(_safe_source_url(record.get("source_url")) and valid_page
                and isinstance(record.get("verbatim_row_label"), str) and record["verbatim_row_label"].strip())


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
        and _safe_source_url(old.get("source_url")) and old.get("source_url") == new.get("source_url")
        and old.get("reporting_year") and old.get("reporting_year") == new.get("reporting_year")
        and _years(previous).issubset({str(old["reporting_year"])})
        and _years(current).issubset({str(old["reporting_year"])})
        and all(record.get("reporting_year") for record in previous + current)
    )



def _unavailable_diff() -> dict[str, Any]:
    return {"new_pots_count": None, "new_pot_ids": [], "removed_pots_count": None,
            "record_counts_complete": False, "baseline_available": None, "events": []}

def compute_diff(old_snap: dict[str, Any], new_snap: dict[str, Any]) -> dict[str, Any]:
    old_lpas = old_snap.get("lpas") or {}
    new_lpas = new_snap.get("lpas") or {}
    status_changes = [
        {"lpa_code": code, "from": old_snap["compliance"].get(code), "to": status}
        for code, status in new_snap["compliance"].items()
        if old_snap["compliance"].get(code) and old_snap["compliance"].get(code) != status
        and (old_lpas.get(code) or {}).get("reporting_year")
        and (old_lpas.get(code) or {}).get("reporting_year") == (new_lpas.get(code) or {}).get("reporting_year")
    ]
    events: list[dict[str, Any]] = []
    incomplete: list[str] = []
    baseline_available = bool(old_snap.get("available", bool(old_lpas)))
    if not baseline_available:
        return {"new_pots_count": None, "new_pot_ids": [], "removed_pots_count": None,
                "compliance_transitions": [], "events": [],
                "identity_comparison_incomplete_lpas": sorted(new_lpas),
                "baseline_available": False, "record_counts_complete": False}
    for snap, lpas in ((old_snap, old_lpas), (new_snap, new_lpas)):
        for row in snap["pots"].values():
            if row.get("lpa_code") not in lpas:
                incomplete.append(str(row.get("lpa_code") or "unknown authority"))
    for code in sorted(set(old_lpas) | set(new_lpas)):
        old_lpa = old_lpas.get(code)
        current_lpa = new_lpas.get(code)
        if not old_lpa or not current_lpa:
            lpa = current_lpa or old_lpa or {}
            events.append({
                "lpa_code": code,
                "lpa_name": lpa.get("lpa_name") or code,
                "reporting_year": lpa.get("reporting_year"),
                "kind": "coverage_changed",
                "source_url": _safe_source_url(lpa.get("source_url")),
                "previous_status": old_lpa.get("compliance_status") if old_lpa else None,
                "current_status": current_lpa.get("compliance_status") if current_lpa else None,
            })
            incomplete.append(code)
            continue
        previous = [r for r in old_snap["pots"].values() if r.get("lpa_code") == code]
        current = [r for r in new_snap["pots"].values() if r.get("lpa_code") == code]
        common = {"lpa_code": code, "lpa_name": current_lpa.get("lpa_name") or code,
                  "reporting_year": current_lpa.get("reporting_year")}
        published = {"published_on_time", "published_late"}
        same_report_year = bool(old_lpa.get("reporting_year")
                                and old_lpa.get("reporting_year") == current_lpa.get("reporting_year"))
        if same_report_year and current_lpa.get("compliance_status") in published and old_lpa.get("compliance_status") not in published:
            events.append({**common, "kind": "report_recorded", "source_url": _safe_source_url(current_lpa.get("source_url")),
                           "previous_status": old_lpa.get("compliance_status"),
                           "current_status": current_lpa.get("compliance_status")})
        elif same_report_year and old_lpa.get("compliance_status") and current_lpa.get("compliance_status") and (
            old_lpa["compliance_status"] != current_lpa["compliance_status"]
        ):
            events.append({**common, "kind": "coverage_changed", "source_url": _safe_source_url(current_lpa.get("source_url")),
                           "previous_status": old_lpa.get("compliance_status"),
                           "current_status": current_lpa.get("compliance_status")})
        def coverage_details(lpa: dict[str, Any]) -> dict[str, Any]:
            raw = lpa.get("quarantined_funding_streams_json")
            try:
                streams = json.loads(raw) if isinstance(raw, str) else None
            except (TypeError, json.JSONDecodeError):
                streams = None
            if not isinstance(streams, list) or not all(isinstance(item, str) and item for item in streams):
                streams = None
            return {"source_url": _safe_source_url(lpa.get("source_url")),
                    "reporting_year": lpa.get("reporting_year"),
                    "quarantined_funding_streams": sorted(set(streams)) if streams is not None else None}

        before_coverage, after_coverage = coverage_details(old_lpa), coverage_details(current_lpa)
        changed_metadata = [field for field in before_coverage if before_coverage[field] is not None
                            and after_coverage[field] is not None and before_coverage[field] != after_coverage[field]]
        became_unknown = [field for field in before_coverage if before_coverage[field] is not None and after_coverage[field] is None]
        became_known = [field for field in before_coverage if before_coverage[field] is None and after_coverage[field] is not None]
        if any((before_coverage[field] is None) != (after_coverage[field] is None) for field in before_coverage):
            incomplete.append(code)
        if became_unknown:
            events.append({**common, "kind": "coverage_metadata_unknown", "changed_fields": became_unknown,
                           "source_url": _safe_source_url(current_lpa.get("source_url"))})
        if became_known:
            events.append({**common, "kind": "coverage_metadata_available", "changed_fields": became_known,
                           "source_url": _safe_source_url(current_lpa.get("source_url"))})
        if changed_metadata:
            events.append({**common, "kind": "coverage_changed", "source_url": _safe_source_url(current_lpa.get("source_url")),
                           "previous_status": old_lpa.get("compliance_status"),
                           "current_status": current_lpa.get("compliance_status"), "changed_fields": changed_metadata,
                           "before": before_coverage, "after": after_coverage})
        old_review, new_review = old_lpa.get("needs_human_review"), current_lpa.get("needs_human_review")
        if old_review not in (0, 1, False, True) or new_review not in (0, 1, False, True):
            incomplete.append(code)
        elif old_review != new_review:
            events.append({**common, "kind": "review_scope_changed", "source_url": _safe_source_url(current_lpa.get("source_url")),
                           "needs_review": current_lpa.get("needs_human_review")})
        if not _is_comparable(old_lpa, current_lpa, previous, current):
            incomplete.append(code)
            if Counter(map(_record_fingerprint, previous)) != Counter(map(_record_fingerprint, current)):
                events.append({**common, "kind": "index_details_changed", "source_url": _safe_source_url(current_lpa.get("source_url"))})
            continue
        if not previous or not current:
            # An empty extract cannot establish complete record-level coverage.
            incomplete.append(code)
        old_ids, new_ids = _verified_ids(previous), _verified_ids(current)
        complete_ids = (
            sum(len(rows) for rows in old_ids.values()) == len(previous)
            and sum(len(rows) for rows in new_ids.values()) == len(current)
            and all(len(rows) == 1 for rows in list(old_ids.values()) + list(new_ids.values()))
        )
        if not complete_ids:
            incomplete.append(code)
        if any(not _has_complete_row_citation(row) or not _has_monetary_scope(row)
               for row in previous + current):
            incomplete.append(code)
        if complete_ids:
            # Identity alone does not establish comparable scope or preserve the
            # historical source revision. Report only an index-level change.
            details_changed = old_ids.keys() != new_ids.keys() or any(
                _record_fingerprint(old_ids[identity][0]) != _record_fingerprint(new_ids[identity][0])
                for identity in old_ids.keys() & new_ids.keys()
            )
        else:
            details_changed = Counter(map(_record_fingerprint, previous)) != Counter(map(_record_fingerprint, current))
        if details_changed:
            incomplete.append(code)
            events.append({**common, "kind": "index_details_changed", "source_url": _safe_source_url(current_lpa.get("source_url"))})

    counts_known = baseline_available and bool(old_lpas) and bool(new_lpas) and set(old_lpas) == set(new_lpas) and not incomplete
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
    history = [entry, *_read_changelog_history(path)]
    retained = []
    successes = failures = 0
    for item in history:
        is_failure = isinstance(item, dict) and item.get("outcome") in {"failed", "interrupted"}
        if is_failure:
            failures += 1
        else:
            successes += 1
        if (is_failure and failures <= 30) or (not is_failure and successes <= 90):
            retained.append(item)
    _atomic_write_json(path, retained, preserve_mode=True)


def _read_changelog_history(path: Path) -> list[Any]:
    history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    if not isinstance(history, list):
        raise ValueError("Changelog must contain a list of sync runs")
    if any(not isinstance(row, dict) or (row.get("outcome") is not None and not isinstance(row.get("outcome"), str)) for row in history):
        raise ValueError("Changelog contains an invalid sync run")
    return history


def _sync_directory(path: Path) -> None:
    # Windows has no portable Python API for flushing a directory handle.
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write_json(path: Path, value: Any, *, preserve_mode: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (path.stat().st_mode & 0o777) if preserve_mode and path.exists() else 0o644
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    if preserve_mode and os.name != "nt":
        os.chmod(temp_name, mode)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            json.dump(value, temp_file, indent=2)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, path)
        _sync_directory(path.parent)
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
            while True:
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(exc, "winerror", None) not in (33, 36):
                        raise
                    time.sleep(0.1)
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



@contextmanager
def _try_stage_lease(path: Path):
    """Take a previously created builder lease without waiting for active builders."""
    if path.is_symlink() or not path.is_file():
        yield False
        return
    try:
        lease = path.open("r+b")
    except OSError as exc:
        print(f"Could not inspect staged build lease: {exc}", file=sys.stderr)
        yield False
        return
    with lease:
        if os.name == "nt":
            msvcrt: Any = __import__("msvcrt")
            if lease.seek(0, os.SEEK_END) == 0:
                yield False
                return
            lease.seek(0)
            try:
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                lease.seek(0)
                msvcrt.locking(lease.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl: Any = __import__("fcntl")
            try:
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(lease.fileno(), fcntl.LOCK_UN)


def _cleanup_staging_files(staging_db: Path) -> bool:
    """Best-effort cleanup never changes a completed publication's outcome."""
    complete = True
    for suffix in ("-wal", "-shm", "-journal", ""):
        target = Path(str(staging_db) + suffix)
        try:
            if target.is_symlink():
                complete = False
                continue
            target.unlink(missing_ok=True)
        except OSError as exc:
            complete = False
            print(f"Could not remove staged file {target.name}: {exc}", file=sys.stderr)
    return complete


def _reclaim_abandoned_staging_files(data_dir: Path) -> None:
    """Reclaim only leased builds whose builder is no longer holding its lease."""
    names: set[str] = set()
    for candidate in data_dir.glob("lcc_search.*.staging.db*"):
        match = re.fullmatch(r"(lcc_search\.([0-9a-f]{32})\.staging\.db)(?:-wal|-shm|-journal)?", candidate.name)
        if match:
            names.add(match.group(1))
    for name in sorted(names):
        marker = name.split(".")[1]
        stage = data_dir / name
        lease = data_dir / f".lcc-stage-{marker}.lock"
        with _try_stage_lease(lease) as acquired:
            complete = acquired and _cleanup_staging_files(stage)
        if complete:
            try:
                lease.unlink(missing_ok=True)
            except OSError as exc:
                print(f"Could not remove staged build lease: {exc}", file=sys.stderr)

def _serialize_daily_refresh(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        with _exclusive_refresh_lock(REPO_ROOT / "data" / ".daily_sync.lock"):
            _reclaim_abandoned_staging_files(REPO_ROOT / "data")
            return func(*args, **kwargs)

    return wrapped


class GateFailureError(RuntimeError):
    """The evaluated snapshot did not pass the retrieval gates."""


class PromotionFailedError(RuntimeError):
    def __init__(self, promotion_id: str, detail: str = "Staged index promotion failed"):
        super().__init__(detail)
        self.promotion_id = promotion_id


class ProductionPublicationPendingError(RuntimeError):
    """A database transaction may have committed; preserve its journal for recovery."""


def _set_promotion_id(db_path: Path, promotion_id: str) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_promotion_id', ?)", (promotion_id,))
        conn.commit()
    finally:
        conn.close()


def _get_promotion_id(db_path: Path) -> str | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=rw", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone():
            return None
        row = conn.execute("SELECT value FROM meta WHERE key = 'sync_promotion_id'").fetchone()
        return str(row[0]) if row else None
    finally:
        conn.close()



@contextmanager
def _verified_staging_snapshot(db_path: Path, promotion_id: str):
    """Freeze and retain the exact SQLite connection used for gates and publication."""
    conn = sqlite3.connect(str(db_path), timeout=1)
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode == "wal":
            checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint is None or checkpoint[0] != 0:
                raise RuntimeError("Staged database WAL is busy; cannot freeze the evaluated snapshot")
        mode = str(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
        if mode != "delete":
            raise RuntimeError("Staged database cannot be frozen in rollback mode")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT value FROM meta WHERE key = 'sync_promotion_id'").fetchone()
        if not row or row[0] != promotion_id:
            raise RuntimeError("Staged database marker changed before evaluation")
        yield conn
    finally:
        conn.close()



def run_retrieval_gates(snapshot: sqlite3.Connection, db_path: Path, golden_path: Path, report_path: Path) -> None:
    """Run the normal retrieval evaluator against the already-held source transaction."""
    evaluator_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if evaluator_dir not in sys.path:
        sys.path.insert(0, evaluator_dir)
    from eval_retrieval import evaluate
    from retrieval_engine import LCCRetrievalEngine

    engine = LCCRetrievalEngine.from_snapshot(snapshot, db_path)
    report = evaluate(db_path, golden_path, engine=engine)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("\n>>> [Stage 2.4 Retrieval CI Gates (--enforce-gates)]")
    for name, gate in report["gates"].items():
        print(f"  [{'PASS' if gate['passed'] else 'FAIL'}] {name}: {gate['value']} ({gate['rule']})")
    if not report["all_gates_passed"]:
        raise GateFailureError("Retrieval CI gates failed")


class PublicationPreflightError(RuntimeError):
    """Publication could not start because the live index is unsuitable."""


class UnsafeDestinationError(PublicationPreflightError):
    """A linked or non-regular live file cannot safely be updated in place."""


def _validate_live_files(destination: Path) -> None:
    # In-place SQLite backup must never follow links into another database.
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = Path(str(destination) + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UnsafeDestinationError(f"Live SQLite file {path.name} is linked or not a regular file")


def _check_live_writable(destination: Path) -> None:
    """Check that SQLite can start a real, rolled-back write before journaling a run."""
    if not destination.exists():
        return
    if not destination.stat().st_mode & 0o222:
        raise PublicationPreflightError("Live index must be writable by the refresh account")
    try:
        conn = sqlite3.connect(f"{destination.resolve().as_uri()}?mode=rw", uri=True, timeout=1)
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(f"PRAGMA user_version={version}")
            conn.rollback()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise PublicationPreflightError(f"Live index is not writable or is busy; check permissions and retry: {exc}") from exc


@contextmanager
def _locked_live_target(destination: Path, *, timeout: float = 30.0):
    """Hold SQLite's destination lock from the baseline read through publication."""
    _validate_live_files(destination)
    target = sqlite3.connect(str(destination), timeout=timeout)
    try:
        target.execute("PRAGMA synchronous=FULL")
        mode = str(target.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0]).lower()
        if mode != "exclusive":
            raise PublicationPreflightError("Could not exclusively lock the live index")
        target.execute("BEGIN EXCLUSIVE")
        baseline = snapshot_connection_summary(target)
        target.commit()
        yield target, baseline
    finally:
        target.close()

def _publish_snapshot(snapshot: sqlite3.Connection, destination: Path, *, timeout: float = 30.0,
                      target: sqlite3.Connection | None = None) -> None:
    """Commit a consistent source snapshot using SQLite's transactional backup API."""
    _validate_live_files(destination)
    deadline = time.monotonic() + timeout
    def progress(status: int, _remaining: int, _total: int) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() >= deadline:
            raise TimeoutError("Production database remained locked during publication")
    owns_target = target is None
    if target is None:
        target = sqlite3.connect(str(destination), timeout=1)
    try:
        target.execute("PRAGMA synchronous=FULL")
        destination_mode = str(target.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        source_page_size = int(snapshot.execute("PRAGMA page_size").fetchone()[0])
        destination_page_size = int(target.execute("PRAGMA page_size").fetchone()[0])
        if destination_mode == "wal" and source_page_size != destination_page_size:
            raise PublicationPreflightError(
                f"WAL index page size is {destination_page_size} bytes but the staged index uses {source_page_size}; "
                "rebuild with matching page sizes or safely migrate the live index before retrying."
            )
        snapshot.backup(target, pages=128, progress=progress, sleep=0.1)
    finally:
        if owns_target:
            target.close()

def recover_pending_changelog(prod_db: Path, changelog_path: Path, pending_path: Path) -> None:
    if not pending_path.exists():
        return
    _validate_live_files(prod_db)
    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    if not isinstance(pending, dict) or not isinstance(pending.get("entry"), dict):
        raise ValueError(f"Pending changelog record at {pending_path} is invalid")
    entry = pending["entry"]
    timestamp = entry.get("run_at_utc")
    if not isinstance(timestamp, str) or not timestamp.strip():
        raise ValueError(f"Pending changelog record at {pending_path} has no run time")
    marker = pending.get("promotion_id")
    valid_marker = isinstance(marker, str) and re.fullmatch(r"[0-9a-f]{32}", marker) is not None
    recovery_id = marker if valid_marker else f"legacy-pending:{timestamp}"
    promoted = (valid_marker and entry.get("sync_run_id") == marker and entry.get("gates_passed") is True
                and entry.get("outcome") in {"completed", "completed_with_warnings"}
                and isinstance(entry.get("diff"), dict) and _get_promotion_id(prod_db) == marker)
    history = _read_changelog_history(changelog_path)
    already_logged = any(isinstance(item, dict) and item.get("sync_run_id") == recovery_id for item in history)
    if not already_logged:
        if promoted:
            append_changelog(changelog_path, entry)
        else:
            append_changelog(changelog_path, {"run_at_utc": timestamp, "sync_run_id": recovery_id, "outcome": "interrupted",
                             "production_promoted": None, "gates_passed": None, "event_schema_version": 2,
                             "error": "Refresh interrupted; promotion could not be confirmed.", "remote_events": [], "diff": _unavailable_diff()})
    pending_path.unlink()
    _sync_directory(pending_path.parent)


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


def _run_daily_refresh() -> int:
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
    promotion_id = uuid.uuid4().hex
    staging_db = REPO_ROOT / "data" / f"lcc_search.{promotion_id}.staging.db"
    stage_lease = REPO_ROOT / "data" / f".lcc-stage-{promotion_id}.lock"
    prod_db = REPO_ROOT / "data" / "lcc_search.db"
    changelog_path = REPO_ROOT / "data" / "daily_changelog.json"
    pending_changelog_path = REPO_ROOT / "data" / ".daily_changelog.pending.json"

    _validate_live_files(prod_db)
    recover_pending_changelog(prod_db, changelog_path, pending_changelog_path)
    _check_live_writable(prod_db)
    _read_changelog_history(changelog_path)

    remote_events = []
    if args.check_remote:
        remote_events = check_remote_headers(REPO_ROOT / "config" / "london_lpas.csv", raw_dir / "manifest.json")

    # Stage 2.2: Validate schema, Reg 121A arithmetic, optional raw binaries & geocode cache provenance
    for cmd, label in build_stage2_validation_commands(
        parsed_dir,
        raw_dir,
        cache_path,
        is_fixture_run=is_fixture_run,
    ):
        run_step(cmd, label)

    try:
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
                "--lease",
                str(stage_lease),
            ],
            "Stage 2.3 Build Staging Hybrid Index",
        )

        # Stamp this exact staged database before evaluation so recovery can prove
        # promotion even when the previous index had otherwise identical bytes.
        _set_promotion_id(staging_db, promotion_id)

        with _verified_staging_snapshot(staging_db, promotion_id) as staged_snapshot:
            # Gates, diff and backup all read the same retained SQLite snapshot.
            run_retrieval_gates(staged_snapshot, staging_db, REPO_ROOT / golden_path,
                                REPO_ROOT / "data" / "last_eval_report.json")

            # Stage 2.5: Transactional publication ONLY after --enforce-gates passes
            new_snap = snapshot_connection_summary(staged_snapshot)
            _validate_live_files(prod_db)
            _check_live_writable(prod_db)
            with _locked_live_target(prod_db) as (live_target, old_snap):
                diff = compute_diff(old_snap, new_snap)
                entry = {
                    "run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "sync_run_id": promotion_id,
                    "parsed_source": str(parsed_dir.relative_to(REPO_ROOT)),
                    "gates_passed": True,
                    "outcome": "completed_with_warnings" if any(e.get("event") == "head_check_error" for e in remote_events) else "completed",
                    "event_schema_version": 2,
                    "remote_events": remote_events,
                    "diff": diff,
                }
                try:
                    _validate_live_files(prod_db)
                    _atomic_write_json(
                        pending_changelog_path,
                        {"promotion_id": promotion_id, "entry": entry},
                    )
                except Exception as exc:
                    raise PromotionFailedError(promotion_id, str(exc)) from exc
                try:
                    _publish_snapshot(staged_snapshot, prod_db, target=live_target)
                    _sync_directory(prod_db.parent)
                    append_changelog(changelog_path, entry)
                    pending_changelog_path.unlink(missing_ok=True)
                    _sync_directory(pending_changelog_path.parent)
                except PublicationPreflightError as exc:
                    raise PromotionFailedError(promotion_id, str(exc)) from exc
                except Exception as exc:
                    raise ProductionPublicationPendingError(
                        f"Production publication may have committed; changelog recovery is pending: {exc}"
                    ) from exc
                print(f"\nSUCCESS: Promoted {staging_db.name} -> {prod_db.name}. Changelog updated.")
                return 0
    finally:
        if _cleanup_staging_files(staging_db):
            try:
                stage_lease.unlink(missing_ok=True)
            except OSError as exc:
                print(f"Could not remove staged build lease: {exc}", file=sys.stderr)


@_serialize_daily_refresh
def main() -> int:
    return _run_daily_refresh()


@_serialize_daily_refresh
def main_recording_failures() -> int:
    try:
        return _run_daily_refresh()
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
                    "gates_passed": False if isinstance(exc, GateFailureError) else True if isinstance(exc, PromotionFailedError) else None,
                    "outcome": "failed",
                    "sync_run_id": exc.promotion_id if isinstance(exc, PromotionFailedError) else None,
                    "production_promoted": False,
                    "event_schema_version": 2,
                    "error": "Refresh did not complete; see operator logs.",
                    "remote_events": [],
                    "diff": _unavailable_diff(),
                },
            )
            if isinstance(exc, PromotionFailedError):
                pending_path = REPO_ROOT / "data" / ".daily_changelog.pending.json"
                pending_path.unlink(missing_ok=True)
                _sync_directory(pending_path.parent)
        except Exception as log_exc:
            print(f"Could not record failed refresh: {log_exc}", file=sys.stderr)
        print(f"Refresh did not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main_recording_failures())
