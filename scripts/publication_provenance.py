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
RAW_PATH_RE = re.compile(
    r'^raw/(?!/)(?!\.\.?(?:/|$))(?!.*?/\.\.?(?:/|$))(?!.*//)'
    r'[^\\:<>"|?*\x00-\x1f\x7f]+/[^\\/:<>"|?*\x00-\x1f\x7f]+$'
)
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def publication_timing_error(
    status: Any,
    publication_date: Any,
    reporting_year: Any,
    *,
    require_date: bool = False,
) -> str | None:
    """Validate publication_date consistency against status and Reg 121A deadline."""
    if status == "published_date_unknown":
        return None if publication_date in (None, "") else "published_date_unknown must not specify publication_date"
    if status not in ("published_on_time", "published_late"):
        return None
    if publication_date in (None, ""):
        return f"{status} requires an ISO publication_date" if require_date else None
    if not isinstance(publication_date, str) or not ISO_DATE_RE.fullmatch(publication_date):
        return f"{status} requires an ISO publication_date"
    try:
        published = dt.date.fromisoformat(publication_date)
    except ValueError:
        return f"{status} requires a valid ISO publication_date"
    year_match = re.fullmatch(r"(\d{4})/(\d{2}|\d{4})", reporting_year) if isinstance(reporting_year, str) else None
    if not year_match:
        return f"{status} requires a valid reporting_year"
    start_year = int(year_match.group(1))
    end_part = int(year_match.group(2))
    end_year = end_part if end_part > 99 else (start_year // 100) * 100 + end_part
    if end_year < start_year:
        end_year += 100
    deadline = dt.date(end_year, 12, 31)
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


def _parse_http_host(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str) or not raw_url or "\\" in raw_url or raw_url != raw_url.strip():
        return None
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in raw_url):
        return None
    try:
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return None
    return host


def _matches_domain(host: str, domain: str) -> bool:
    d = domain.lower().strip().rstrip(".")
    return bool(d) and (host == d or host.endswith("." + d))


def is_verified_main_ifs_source(
    doc: Any,
    lpa_code: str,
    primary_domain: str,
    reporting_year: Any,
    manifest_entry: Any,
    raw_dir: Path = DEFAULT_RAW_DIR,
) -> bool:
    """Match a 2025/26 main IFS doc to raw/manifest.json and verify local bytes when present."""
    if not isinstance(doc, dict) or not isinstance(manifest_entry, dict):
        return False
    if doc.get("doc_role") != "main_ifs" or doc.get("reporting_year") != "2025/26" or reporting_year != "2025/26":
        return False
    if manifest_entry.get("status") not in ("downloaded", "downloaded_manual"):
        return False
    if not isinstance(manifest_entry.get("bytes_written"), int) or manifest_entry["bytes_written"] <= 0:
        return False
    raw_url = doc.get("url")
    host = _parse_http_host(raw_url)
    if host is None:
        return False
    if not _matches_domain(host, primary_domain):
        sp_host = _parse_http_host(manifest_entry.get("source_page"))
        if sp_host is None or not _matches_domain(sp_host, primary_domain):
            return False
    local_path = doc.get("local_path")
    digest = doc.get("sha256")
    if not isinstance(local_path, str) or not RAW_PATH_RE.fullmatch(local_path):
        return False
    if not local_path.startswith(f"raw/{lpa_code}/"):
        return False
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        return False
    if raw_url not in ({manifest_entry.get("url"), manifest_entry.get("final_url")} - {None, ""}):
        return False
    if local_path != manifest_entry.get("local_path") or doc.get("file_type") != manifest_entry.get("file_type"):
        return False
    if digest.lower() != str(manifest_entry.get("sha256") or "").lower():
        return False
    source_bytes = raw_dir / Path(*local_path.split("/")[1:])
    if source_bytes.is_file():
        hasher = hashlib.sha256()
        with source_bytes.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                hasher.update(chunk)
        if hasher.hexdigest().lower() != digest.lower():
            return False
    return True
