"""Shared publication-date and source-provenance checks."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RAW_DIR = REPO_ROOT / "raw"
DEFAULT_LPAS_CSV = REPO_ROOT / "config" / "london_lpas.csv"
RAW_PATH_RE = re.compile(r'^raw/(?!/)(?!\.\.?(?:/|$))(?!.*?/\.\.?(?:/|$))(?!.*//)[^\\:<>"|?*\x00-\x1f\x7f]+/[^\\/:<>"|?*\x00-\x1f\x7f]+$')
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def publication_timing_error(status: Any, publication_date: Any, reporting_year: Any) -> str | None:
    """Require timed statuses to carry a date within the publication window."""
    if status == "published_date_unknown":
        return None if publication_date in (None, "") else "published_date_unknown must not specify publication_date"
    if status not in ("published_on_time", "published_late"):
        return None
    if not isinstance(publication_date, str) or not ISO_DATE_RE.fullmatch(publication_date):
        return f"{status} requires an ISO publication_date"
    try:
        published = dt.date.fromisoformat(publication_date)
    except ValueError:
        return f"{status} requires a valid ISO publication_date"
    if not isinstance(reporting_year, str):
        return f"{status} requires reporting_year"
    year_match = re.fullmatch(r"(\d{4})/(\d{2}|\d{4})", reporting_year)
    if not year_match:
        return f"{status} requires a valid reporting_year"
    start_year = int(year_match.group(1))
    short_or_full_end = int(year_match.group(2))
    end_year = short_or_full_end if short_or_full_end > 99 else (start_year // 100) * 100 + short_or_full_end
    if end_year < start_year:
        end_year += 100
    first_publication_day = dt.date(end_year, 4, 1)
    deadline = dt.date(end_year, 12, 31)
    if published < first_publication_day:
        return f"publication_date {publication_date} is before the end of reporting year {reporting_year}"
    expected = "published_on_time" if published <= deadline else "published_late"
    if status != expected:
        return f"publication_date {publication_date} requires compliance_status {expected} (deadline {deadline.isoformat()})"
    return None


def load_manifest(raw_dir: Path = DEFAULT_RAW_DIR) -> dict[str, Any]:
    try:
        value = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def load_primary_domains(lpas_csv: Path = DEFAULT_LPAS_CSV) -> dict[str, str]:
    with lpas_csv.open(encoding="utf-8", newline="") as fh:
        return {row["lpa_code"]: row["primary_domain"] for row in csv.DictReader(fh)}


def main_ifs_source_error(
    doc: Any,
    lpa_code: str,
    primary_domain: str,
    reporting_year: Any,
    manifest_entry: Any,
) -> str | None:
    """Return why a main IFS record's metadata is untrusted, or None when it is sound.

    Covers only record/manifest agreement: role, reporting year, council origin, path
    containment and digest format/equality. It never touches the filesystem, so callers
    can distinguish a malformed or tampered record (never downgrade silently) from an
    environment that simply lacks the bytes.
    """
    if not isinstance(doc, dict) or not isinstance(manifest_entry, dict):
        return "no matching manifest entry"
    if (
        doc.get("doc_role") != "main_ifs"
        or doc.get("reporting_year") != "2025/26"
        or reporting_year != "2025/26"
    ):
        return "source document is not a 2025/26 main IFS"
    if manifest_entry.get("status") not in ("downloaded", "downloaded_manual"):
        return f"manifest status is {manifest_entry.get('status')!r}, not a downloaded source"
    if not isinstance(manifest_entry.get("bytes_written"), int) or manifest_entry["bytes_written"] <= 0:
        return "manifest entry has no positive byte count"
    raw_url = doc.get("url")
    if not isinstance(raw_url, str) or not raw_url or "\\" in raw_url or raw_url != raw_url.strip():
        return "source URL is malformed"
    if any(ord(char) < 0x21 or ord(char) == 0x7F for char in raw_url):
        return "source URL contains control or whitespace characters"
    try:
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        _ = parsed.port
    except ValueError:
        return "source URL is unparseable"
    domain = primary_domain.lower().strip().rstrip(".")
    direct_council_host = host == domain or host.endswith("." + domain)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return "source URL is not a plain council http(s) URL"
    if not direct_council_host:
        source_page = manifest_entry.get("source_page")
        if not isinstance(source_page, str) or not source_page or "\\" in source_page or source_page != source_page.strip():
            return "off-domain source URL has no trusted source_page"
        try:
            source_page_url = urlsplit(source_page)
            source_page_host = (source_page_url.hostname or "").lower().rstrip(".")
            _ = source_page_url.port
        except ValueError:
            return "manifest source_page is unparseable"
        if (
            source_page_url.scheme.lower() not in ("http", "https")
            or source_page_url.username is not None
            or source_page_url.password is not None
            or source_page_url.fragment
            or not (source_page_host == domain or source_page_host.endswith("." + domain))
        ):
            return "manifest source_page is not on the council domain"

    local_path = doc.get("local_path")
    digest = doc.get("sha256")
    if not isinstance(local_path, str) or not RAW_PATH_RE.fullmatch(local_path):
        return "local_path is not a contained raw/ path"
    if not local_path.startswith(f"raw/{lpa_code}/"):
        return f"local_path is not inside raw/{lpa_code}/"
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        return "sha256 is not a 64-character hex digest"
    manifest_urls = {manifest_entry.get("url"), manifest_entry.get("final_url")} - {None, ""}
    if raw_url not in manifest_urls:
        return "source URL does not match the manifest"
    if local_path != manifest_entry.get("local_path"):
        return "local_path does not match the manifest"
    if digest.lower() != str(manifest_entry.get("sha256") or "").lower():
        return "sha256 does not match the manifest"
    if doc.get("file_type") != manifest_entry.get("file_type"):
        return "file_type does not match the manifest"
    return None


def source_bytes_error(local_path: str, digest: str, raw_dir: Path = DEFAULT_RAW_DIR) -> str | None:
    """Return why the local source bytes cannot be verified, or None when they hash-match.

    A non-None result means the bytes are absent or have drifted from the manifest: a
    harvest/environment condition. Callers should quarantine the affected authority and
    keep the run alive, rather than aborting or fabricating the document.
    """
    source_bytes = raw_dir / Path(*local_path.split("/")[1:])
    if not source_bytes.is_file():
        return f"local source bytes are missing at {local_path}"
    hasher = hashlib.sha256()
    with source_bytes.open("rb") as source_file:
        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
            hasher.update(chunk)
    if hasher.hexdigest().lower() != digest.lower():
        return f"local source bytes at {local_path} do not match the manifest sha256"
    return None


def is_verified_main_ifs_source(
    doc: Any,
    lpa_code: str,
    primary_domain: str,
    reporting_year: Any,
    manifest_entry: Any,
    raw_dir: Path = DEFAULT_RAW_DIR,
) -> bool:
    """Match a main IFS record to the versioned checksum manifest and verify its local bytes."""
    if main_ifs_source_error(doc, lpa_code, primary_domain, reporting_year, manifest_entry) is not None:
        return False
    local_path, digest = doc.get("local_path"), doc.get("sha256")
    if not isinstance(local_path, str) or not isinstance(digest, str):
        return False
    return source_bytes_error(local_path, digest, raw_dir) is None
