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
import atexit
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
import urllib.error
import urllib.request
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.promotion_lock import promotion_lock

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_DOC_EXTENSIONS = (".pdf", ".docx", ".html", ".xlsx", ".csv")


_production_promotion_lock = promotion_lock


def has_downloaded_raw_files(raw_dir: Path) -> bool:
    """Return True if raw_dir contains downloaded council source binaries (gitignored in CI)."""
    if not raw_dir.exists():
        return False
    for p in raw_dir.rglob("*"):
        if p.is_file() and p.suffix.lower() in RAW_DOC_EXTENSIONS:
            return True
    return False


def _json_snapshot(path: Path) -> tuple[dict[str, Any], str]:
    contents = path.read_bytes()
    data = json.loads(contents.decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"Expected a JSON object in {path}")
    return data, hashlib.sha256(contents).hexdigest()


def _citation_source_urls(record: Any) -> set[str]:
    urls: set[str] = set()
    if isinstance(record, dict):
        for key, value in record.items():
            if (key == "citation" or key.endswith("_citation")) and isinstance(value, dict):
                url = value.get("source_url")
                if isinstance(url, str) and url.strip():
                    urls.add(url.strip())
            urls.update(_citation_source_urls(value))
    elif isinstance(record, list):
        for value in record:
            urls.update(_citation_source_urls(value))
    return urls


def _is_unambiguous_https_url(value: str) -> bool:
    if not value or value != value.strip() or "\\" in value or any(ord(char) < 32 for char in value):
        return False
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        return False
    host = parsed.hostname or ""
    return (
        parsed.scheme == "https"
        and bool(host)
        and parsed.netloc.lower() == host.lower()
        and parsed.username is None
        and parsed.password is None
        and port is None
        and not parsed.fragment
    )


def validate_trusted_source_inventory(
    parsed_dir: Path,
    raw_dir: Path,
    lpas_csv: Path,
    manifest_path: Path,
    trusted_inventory_path: Path,
    *,
    trusted_snapshot: dict[str, Any] | None = None,
    manifest_snapshot: dict[str, Any] | None = None,
) -> None:
    """Bind every published record to a versioned, authority-scoped 2025/26 source inventory."""
    trusted = (
        trusted_snapshot
        if trusted_snapshot is not None
        else json.loads(trusted_inventory_path.read_text(encoding="utf-8"))
    )
    raw_manifest = (
        manifest_snapshot if manifest_snapshot is not None else json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    sources = trusted.get("sources")
    if trusted.get("inventory_version") != "2025/26-audit-1" or not isinstance(sources, dict):
        raise RuntimeError(f"Trusted IFS inventory at {trusted_inventory_path} has an unsupported version or shape")

    with lpas_csv.open(encoding="utf-8-sig") as csv_file:
        registry = {row["lpa_code"]: row for row in csv.DictReader(csv_file)}

    published: dict[str, dict[str, Any]] = {}
    for record_path in sorted(parsed_dir.glob("*.json")):
        record = json.loads(record_path.read_text(encoding="utf-8"))
        code = str(record.get("lpa_code") or "")
        if record.get("compliance_status") in {"published_on_time", "published_late"}:
            if code in published:
                raise RuntimeError(f"Duplicate published authority record for {code}; aborting promotion")
            published[code] = record

    if set(published) != set(sources):
        missing_inventory = sorted(set(published) - set(sources))
        stale_inventory = sorted(set(sources) - set(published))
        raise RuntimeError(
            "Trusted IFS inventory does not exactly cover published records "
            f"(missing={missing_inventory}, stale={stale_inventory})"
        )

    raw_root = raw_dir.resolve()
    for code, record in published.items():
        source = sources[code]
        lpa = registry.get(code)
        if lpa is None:
            raise RuntimeError(f"Trusted IFS source {code} has no LPA registry row")
        period = str(record.get("reporting_year") or "")
        if period != "2025/26" or source.get("reporting_year") != period:
            raise RuntimeError(f"Trusted IFS source {code} is not bound to reporting period 2025/26")

        publisher_domain = str(source.get("publisher_domain") or "").lower().strip(".")
        registry_domain = str(lpa.get("primary_domain") or "").lower().strip(".")
        if not publisher_domain or publisher_domain != registry_domain:
            raise RuntimeError(f"Trusted IFS source {code} publisher does not match config/london_lpas.csv")

        source_docs = record.get("source_documents", [])
        docs = [doc for doc in source_docs if doc.get("doc_role") == "main_ifs"]
        if len(docs) != 1 or len(source_docs) != 1:
            raise RuntimeError(
                f"Published record {code} needs one inventory-approved document for every monetary citation"
            )
        doc = docs[0]
        source_url = str(source.get("source_url") or "")
        parsed_url = urlparse(source_url)
        source_host = (parsed_url.hostname or "").lower()
        final_url = str(source.get("final_url") or source_url)
        if not _is_unambiguous_https_url(source_url) or not _is_unambiguous_https_url(final_url):
            raise RuntimeError(f"Trusted IFS source {code} URL is not canonical HTTPS without ambiguous syntax")
        allowed_host = source_host == publisher_domain or source_host.endswith(f".{publisher_domain}")
        override_host = str(source.get("source_host_override") or "").lower()
        if not allowed_host and source_host != override_host:
            raise RuntimeError(f"Trusted IFS source {code} URL is outside its publisher domain")
        if str(source.get("source_role") or "") != "main_ifs" or str(doc.get("url") or "") != source_url:
            raise RuntimeError(f"Published record {code} source URL does not match the trusted source inventory")
        if not allowed_host:
            evidence_url = urlparse(str(source.get("publisher_evidence_url") or ""))
            evidence_host = (evidence_url.hostname or "").lower()
            if evidence_url.scheme != "https" or not (
                evidence_host == publisher_domain or evidence_host.endswith(f".{publisher_domain}")
            ) or not str(source.get("publisher_document_id") or "") or str(
                source.get("publisher_document_id")
            ) not in source_url:
                raise RuntimeError(f"Trusted IFS source {code} cross-host document lacks publisher evidence")

        local_path = str(source.get("local_path") or "")
        expected_sha = str(source.get("sha256") or "").lower()
        if str(doc.get("local_path") or "") != local_path or str(doc.get("sha256") or "").lower() != expected_sha:
            raise RuntimeError(f"Published record {code} source path or digest differs from the trusted inventory")
        entry = raw_manifest.get(code)
        if not isinstance(entry, dict):
            raise RuntimeError(f"Trusted IFS source {code} is missing from raw/manifest.json")
        if entry.get("status") not in {"downloaded", "downloaded_manual"}:
            raise RuntimeError(f"Trusted IFS source {code} is not recorded as a completed download")
        if entry.get("status") == "downloaded_manual":
            evidence_url = urlparse(str(source.get("publisher_evidence_url") or ""))
            evidence_host = (evidence_url.hostname or "").lower()
            if (
                evidence_url.scheme != "https"
                or not (evidence_host == publisher_domain or evidence_host.endswith(f".{publisher_domain}"))
                or not str(source.get("publisher_document_id") or "")
                or str(source.get("publisher_document_id")) not in source_url
            ):
                raise RuntimeError(f"Trusted IFS source {code} manual download lacks exact authority publication evidence")
        if entry.get("http_status") not in (None, 200):
            raise RuntimeError(f"Trusted IFS source {code} download did not return HTTP 200")
        if str(entry.get("url") or "") != source_url:
            raise RuntimeError(f"Trusted IFS source {code} manifest URL differs from the trusted inventory")
        if str(entry.get("final_url") or source_url) != final_url:
            raise RuntimeError(f"Trusted IFS source {code} manifest redirect target differs from the trusted inventory")
        if str(entry.get("local_path") or "") != local_path or str(entry.get("sha256") or "").lower() != expected_sha:
            raise RuntimeError(f"Trusted IFS source {code} manifest path or digest differs from the trusted inventory")
        resolved = (REPO_ROOT / local_path).resolve()
        if raw_root not in resolved.parents or not resolved.is_file():
            raise RuntimeError(f"Trusted IFS source {code} raw file is missing or outside the raw directory")
        actual_sha = hashlib.sha256(resolved.read_bytes()).hexdigest().lower()
        if actual_sha != expected_sha:
            raise RuntimeError(f"Trusted IFS source {code} raw bytes do not match the versioned source digest")

        cited_urls = _citation_source_urls(record)
        approved_urls = {source_url, str(source.get("final_url") or source_url)}
        unapproved_urls = sorted(cited_urls - approved_urls)
        if unapproved_urls:
            raise RuntimeError(
                f"Published record {code} uses monetary citation URLs outside its trusted document inventory: {unapproved_urls}"
            )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _read_pinned_remote(url: str, final_url: str, *, method: str, timeout: int) -> Any:
    """Open only the pinned URL and one explicitly reviewed redirect destination."""
    opener = urllib.request.build_opener(_NoRedirectHandler)

    def open_exact(target: str) -> Any:
        request = urllib.request.Request(
            target,
            method=method,
            headers={"User-Agent": "LCC-IFS-DailyTracker/1.0"},
        )
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                raise
            location = exc.headers.get("Location")
            destination = urljoin(target, location) if location else ""
            exc.close()
            if target != url or destination != final_url:
                raise RuntimeError(
                    f"Trusted source redirect from {target} is not the exact pinned destination"
                ) from None
            return open_exact(final_url)
        if response.geturl() != target:
            response.close()
            raise RuntimeError(f"Remote request for {target} returned an unexpected destination")
        return response

    return open_exact(url)


def _host_is_domain(host: str, domain: str) -> bool:
    folded_host = host.rstrip(".").casefold()
    folded_domain = domain.rstrip(".").casefold()
    return bool(folded_domain and (folded_host == folded_domain or folded_host.endswith(f".{folded_domain}")))


def check_trusted_source_remotes(
    trusted_inventory: Path | dict[str, Any], manifest: Path | dict[str, Any], registry_path: Path
) -> None:
    """Compare current publisher bytes with the exact versioned source digest."""
    trusted = (
        trusted_inventory
        if isinstance(trusted_inventory, dict)
        else json.loads(trusted_inventory.read_text(encoding="utf-8"))
    )
    raw_manifest = manifest if isinstance(manifest, dict) else json.loads(manifest.read_text(encoding="utf-8"))
    with registry_path.open(encoding="utf-8") as registry_file:
        registry = {row["lpa_code"]: row for row in csv.DictReader(registry_file)}
    for code, source in trusted.get("sources", {}).items():
        source_url = str(source.get("source_url") or "")
        final_url = str(source.get("final_url") or source_url)
        if not _is_unambiguous_https_url(source_url) or not _is_unambiguous_https_url(final_url):
            raise RuntimeError(f"Trusted IFS source {code} URL is not canonical HTTPS without ambiguous syntax")
        lpa = registry.get(code)
        publisher_domain = str(source.get("publisher_domain") or "").casefold()
        if not lpa or publisher_domain != str(lpa.get("primary_domain") or "").casefold():
            raise RuntimeError(f"Trusted IFS source {code} publisher domain does not match the London LPA registry")
        source_host = str(urlparse(source_url).hostname or "").casefold()
        final_host = str(urlparse(final_url).hostname or "").casefold()
        source_host_override = str(source.get("source_host_override") or "").casefold()
        if not (_host_is_domain(source_host, publisher_domain) or source_host == source_host_override):
            raise RuntimeError(f"Trusted IFS source {code} host is not the registered publisher or reviewed override")
        if not _host_is_domain(final_host, publisher_domain):
            document_id = str(source.get("publisher_document_id") or "").casefold()
            if not document_id or document_id not in final_url.casefold():
                raise RuntimeError(f"Trusted IFS source {code} final host lacks a publisher-linked document ID")
        entry = raw_manifest.get(code)
        if not isinstance(entry, dict) or str(entry.get("sha256") or "").lower() != str(
            source.get("sha256") or ""
        ).lower():
            raise RuntimeError(f"Trusted IFS source {code} manifest digest differs from the reviewed inventory")
        with _read_pinned_remote(source_url, final_url, method="HEAD", timeout=30):
            pass
        digest = hashlib.sha256()
        with _read_pinned_remote(source_url, final_url, method="GET", timeout=60) as response:
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest().lower() != str(source.get("sha256") or "").lower():
            raise RuntimeError(f"Trusted IFS source {code} remote bytes differ from the reviewed inventory digest")
        evidence_url = str(source.get("publisher_evidence_url") or "")
        document_id = str(source.get("publisher_document_id") or "")
        if evidence_url or document_id:
            if not evidence_url or not document_id or not _is_unambiguous_https_url(evidence_url):
                raise RuntimeError(f"Trusted IFS source {code} publisher evidence is incomplete or invalid")
            if not _host_is_domain(str(urlparse(evidence_url).hostname or ""), publisher_domain):
                raise RuntimeError(f"Trusted IFS source {code} publisher evidence is outside the official authority domain")
            with _read_pinned_remote(evidence_url, evidence_url, method="GET", timeout=30) as response:
                evidence_page = response.read().decode("utf-8", errors="replace").casefold()
            if document_id.casefold() not in evidence_page:
                raise RuntimeError(f"Trusted IFS source {code} publisher page does not link the pinned document ID")


def check_remote_headers(
    lpas_csv: Path, manifest_path: Path, *, exclude_lpa_codes: set[str] | None = None
) -> list[dict[str, Any]]:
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
            if code in (exclude_lpa_codes or set()):
                continue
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


def _staging_db_digest(db_path: Path) -> str:
    if db_path.is_symlink() or not db_path.is_file():
        raise RuntimeError("The evaluated staging database is missing or was replaced by a non-file; aborting promotion.")
    digest = hashlib.sha256()
    with db_path.open("rb") as database:
        while chunk := database.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_staging_db_unchanged(db_path: Path, expected_digest: str) -> None:
    if _staging_db_digest(db_path) != expected_digest:
        raise RuntimeError("The staging database changed after evaluation; aborting promotion.")


def _require_sqlite_quiescent(db_path: Path) -> None:
    sidecars = [Path(f"{db_path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
    present = [str(path) for path in sidecars if path.exists()]
    if present:
        raise RuntimeError(
            "Production SQLite sidecars exist; stop database consumers and checkpoint SQLite before promotion: "
            + ", ".join(present)
        )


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


def _recover_interrupted_promotion(recovery_path: Path) -> None:
    """Roll both promotion outputs back when a prior process stopped between atomic replacements."""
    if not recovery_path.exists():
        return
    state = json.loads(recovery_path.read_text(encoding="utf-8"))
    prod_db = Path(state["production_db"])
    changelog_path = Path(state["changelog_path"])
    db_backup = Path(state["database_backup"])
    changelog_backup = Path(state["changelog_backup"])
    if (
        recovery_path.parent.resolve() != prod_db.parent.resolve()
        or db_backup.parent.resolve() != prod_db.parent.resolve()
        or changelog_backup.parent.resolve() != changelog_path.parent.resolve()
    ):
        raise RuntimeError(f"Promotion recovery paths in {recovery_path} are outside their output directories")
    _require_sqlite_quiescent(prod_db)
    if state["production_existed"]:
        if not db_backup.is_file():
            raise RuntimeError(f"Interrupted promotion is missing production DB backup {db_backup}")
        restore_db = prod_db.with_name(f".{prod_db.name}.{uuid.uuid4().hex}.restore")
        shutil.copy2(db_backup, restore_db)
        os.replace(restore_db, prod_db)
    else:
        prod_db.unlink(missing_ok=True)
    if state["changelog_existed"]:
        if not changelog_backup.is_file():
            raise RuntimeError(f"Interrupted promotion is missing changelog backup {changelog_backup}")
        restore_changelog = changelog_path.with_name(f".{changelog_path.name}.{uuid.uuid4().hex}.restore")
        shutil.copy2(changelog_backup, restore_changelog)
        os.replace(restore_changelog, changelog_path)
    else:
        changelog_path.unlink(missing_ok=True)
    recovery_path.unlink()
    for backup in (db_backup, changelog_backup):
        try:
            backup.unlink(missing_ok=True)
        except OSError as cleanup_exc:
            print(f"WARNING: Recovered production state; could not remove rollback backup {backup}: {cleanup_exc}")


def _promote_db_with_changelog(
    staging_db: Path,
    prod_db: Path,
    changelog_path: Path,
    history: list[dict[str, Any]],
    recovery_path: Path | None = None,
) -> None:
    """Atomically replace outputs and retain a durable rollback journal across process interruption."""
    changelog_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{changelog_path.name}.", suffix=".tmp", dir=changelog_path.parent)
    temp_changelog = Path(temp_name)
    recovery = recovery_path or prod_db.with_name(f".{prod_db.name}.promotion-recovery.json")
    backup_db = prod_db.with_name(f".{prod_db.name}.{uuid.uuid4().hex}.rollback")
    backup_changelog = changelog_path.with_name(f".{changelog_path.name}.{uuid.uuid4().hex}.rollback")
    production_existed = prod_db.exists()
    changelog_existed = changelog_path.exists()
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            temp_file.write(json.dumps(history[:90], indent=2))
            temp_file.flush()
            os.fsync(temp_file.fileno())
        if production_existed:
            shutil.copy2(prod_db, backup_db)
        if changelog_existed:
            shutil.copy2(changelog_path, backup_changelog)
        fd, journal_temp_name = tempfile.mkstemp(prefix=f".{recovery.name}.", suffix=".tmp", dir=recovery.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as journal_file:
            json.dump(
                {
                    "production_db": str(prod_db),
                    "changelog_path": str(changelog_path),
                    "database_backup": str(backup_db),
                    "changelog_backup": str(backup_changelog),
                    "production_existed": production_existed,
                    "changelog_existed": changelog_existed,
                },
                journal_file,
            )
            journal_file.flush()
            os.fsync(journal_file.fileno())
        os.replace(journal_temp_name, recovery)
        os.replace(staging_db, prod_db)
        os.replace(temp_changelog, changelog_path)
        recovery.unlink()
        for backup in (backup_db, backup_changelog):
            try:
                backup.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                print(f"WARNING: Promotion committed; could not remove rollback backup {backup}: {cleanup_exc}")
    except Exception as exc:
        try:
            _recover_interrupted_promotion(recovery)
        except Exception as rollback_exc:
            raise RuntimeError(
                f"Promotion failed and recovery could not restore both outputs: {rollback_exc}"
            ) from exc
        raise RuntimeError(f"Promotion failed; production DB and changelog were restored: {exc}") from exc
    finally:
        temp_changelog.unlink(missing_ok=True)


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
    parser.add_argument("--check-remote", action="store_true", help="Verify the trusted 2025/26 source inventory remotely")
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
    prod_db = REPO_ROOT / "data" / "lcc_search.db"
    promotion_lock = REPO_ROOT / "data" / "lcc_search.promotion.lock"
    promotion_recovery = REPO_ROOT / "data" / ".lcc_search.promotion-recovery.json"
    changelog_path = REPO_ROOT / "data" / "daily_changelog.json"
    eval_report_path = REPO_ROOT / "data" / "last_eval_report.json"
    live_promotion = not is_fixture_run and not args.no_promote
    trusted_inventory_path = REPO_ROOT / "config" / "trusted_ifs_sources.json"
    if live_promotion:
        if args.staging_db:
            raise RuntimeError("Live promotion owns a private staging path; --staging-db is only allowed with --no-promote")
        private_stage_dir = Path(tempfile.mkdtemp(prefix=".lcc-promotion-", dir=prod_db.parent))
        atexit.register(shutil.rmtree, private_stage_dir, ignore_errors=True)
        if os.name != "nt":
            os.chmod(private_stage_dir, 0o700)
        staging_db = private_stage_dir / "lcc_search.staging.db"
    else:
        staging_arg = (
            Path(args.staging_db)
            if args.staging_db
            else Path("data") / "staging" / f"lcc_search.staging.{uuid.uuid4().hex}.db"
        )
        staging_db = (staging_arg if staging_arg.is_absolute() else REPO_ROOT / staging_arg).resolve()
        if args.staging_db:
            dedicated_staging_root = (REPO_ROOT / "data" / "staging").resolve()
            if dedicated_staging_root not in staging_db.parents:
                raise RuntimeError(f"Caller-selected staging DB must be a new file under {dedicated_staging_root}")
            if staging_db.exists() or any(Path(f"{staging_db}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
                raise RuntimeError(f"Caller-selected staging DB must be a new path; refusing existing output {staging_db}")

    _validate_staging_db_path(
        staging_db,
        prod_db,
        [
            promotion_lock,
            promotion_recovery,
            changelog_path,
            eval_report_path,
            cache_path,
            trusted_inventory_path,
            raw_dir / "manifest.json",
            REPO_ROOT / golden_path,
        ],
    )
    staging_db.parent.mkdir(parents=True, exist_ok=True)

    if live_promotion:
        if not has_downloaded_raw_files(raw_dir):
            raise RuntimeError("Live database promotion requires local downloaded raw documents for local-document audit")
        if not cache_path.exists():
            raise RuntimeError(f"Live database promotion requires geocode provenance cache at {cache_path}")
        if not args.check_remote:
            raise RuntimeError("Live database promotion requires --check-remote against the trusted 2025/26 source inventory")

    remote_events = []
    trusted_source_snapshot: dict[str, Any] | None = None
    raw_manifest_snapshot: dict[str, Any] | None = None
    trusted_inventory_digest: str | None = None
    raw_manifest_digest: str | None = None
    if args.check_remote:
        trusted_codes: set[str] = set()
        if live_promotion:
            trusted_source_snapshot, trusted_inventory_digest = _json_snapshot(trusted_inventory_path)
            raw_manifest_snapshot, raw_manifest_digest = _json_snapshot(raw_dir / "manifest.json")
            trusted_codes = set(trusted_source_snapshot.get("sources", {}))
        remote_events = check_remote_headers(
            REPO_ROOT / "config" / "london_lpas.csv",
            raw_dir / "manifest.json",
            exclude_lpa_codes=trusted_codes,
        )
        if live_promotion:
            if trusted_source_snapshot is None or raw_manifest_snapshot is None:
                raise RuntimeError("Trusted source verification snapshots were not created; aborting promotion")
            check_trusted_source_remotes(
                trusted_source_snapshot,
                raw_manifest_snapshot,
                REPO_ROOT / "config" / "london_lpas.csv",
            )
            if remote_events:
                raise RuntimeError(f"Remote seed checks found changed or unavailable documents: {remote_events}")

    # Validate, build, evaluate, and promote from one immutable parsed snapshot under one lock
    # so the records built and promoted are byte-identical to those that passed local-document audit.
    staging_lock_path = staging_db.with_name(f".{staging_db.name}.lock") if args.staging_db else None
    staging_lock = _production_promotion_lock(staging_lock_path) if staging_lock_path is not None else nullcontext()
    with staging_lock:
        if args.staging_db and (
            staging_db.exists()
            or any(Path(f"{staging_db}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))
        ):
            raise RuntimeError(f"Caller-selected staging DB was claimed by another run: {staging_db}")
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

            if live_promotion:
                if hashlib.sha256(trusted_inventory_path.read_bytes()).hexdigest() != trusted_inventory_digest:
                    raise RuntimeError("Trusted IFS inventory changed while waiting for promotion lock; aborting")
                if hashlib.sha256((raw_dir / "manifest.json").read_bytes()).hexdigest() != raw_manifest_digest:
                    raise RuntimeError("Raw source manifest changed while waiting for promotion lock; aborting")
                validate_trusted_source_inventory(
                    snapshot_parsed_dir,
                    raw_dir,
                    REPO_ROOT / "config" / "london_lpas.csv",
                    raw_dir / "manifest.json",
                    trusted_inventory_path,
                    trusted_snapshot=trusted_source_snapshot,
                    manifest_snapshot=raw_manifest_snapshot,
                )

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
            evaluated_staging_digest = _staging_db_digest(staging_db) if live_promotion else None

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

            # Re-verify every input and output that passed validation and evaluation before replacement.
            _verify_snapshot_unchanged(snapshot_parsed_dir, snapshot_digests)
            _verify_staging_db_unchanged(staging_db, str(evaluated_staging_digest))
            if any(Path(f"{staging_db}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
                raise RuntimeError("Staging SQLite sidecars remain after evaluation; aborting promotion.")
            parsed_source = str(parsed_dir.resolve().relative_to(REPO_ROOT))
            new_snap = snapshot_db_summary(staging_db)
            with _production_promotion_lock(promotion_lock):
                _recover_interrupted_promotion(promotion_recovery)
                _require_sqlite_quiescent(prod_db)
                history = _load_and_precheck_changelog(changelog_path)
                old_snap = snapshot_db_summary(prod_db)
                diff = compute_diff(old_snap, new_snap)
                history.insert(
                    0,
                    {
                        "run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "parsed_source": parsed_source,
                        "gates_passed": True,
                        "remote_events": remote_events,
                        "diff": diff,
                    },
                )
                _promote_db_with_changelog(staging_db, prod_db, changelog_path, history, promotion_recovery)
    if live_promotion:
        shutil.rmtree(private_stage_dir, ignore_errors=True)
    print(f"\nSUCCESS: Promoted {staging_db.name} -> {prod_db.name}. Changelog updated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
