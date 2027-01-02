#!/usr/bin/env python3
"""Fetch and checksum-verify the main IFS files used by published-status records."""

from __future__ import annotations

import argparse
import json
import tempfile
import urllib.error
from pathlib import Path
from typing import Any

if __package__:
    from .extraction.fetch_provenance import MAX_FETCH_BYTES, FetchProvenance, fetch_with_fallback
    from .publication_provenance import RAW_PATH_RE, is_verified_main_ifs_source, load_manifest, load_primary_domains
else:
    from extraction.fetch_provenance import MAX_FETCH_BYTES, FetchProvenance, fetch_with_fallback
    from publication_provenance import RAW_PATH_RE, is_verified_main_ifs_source, load_manifest, load_primary_domains

PUBLISHED_STATUSES = {"published_on_time", "published_late", "published_date_unknown"}
CITY_IFS_URL = "https://www.cityoflondon.gov.uk/assets/Services-Environment/infrastructure-funding-statement-2025-26.pdf"
LBBD_IFS_URL = "https://www.lbbd.gov.uk/sites/default/files/2026-10/260930_AMR_2025_26.pdf"
SOURCE_FETCH_MIRRORS = {
    CITY_IFS_URL: "https://live-cityoflondon.cloud.contensis.com/assets/Services-Environment/infrastructure-funding-statement-2025-26.pdf",
}
SOURCE_FETCH_RETRY_HEADERS = {LBBD_IFS_URL: {"User-Agent": "Mozilla/5.0"}}


def _fetch_pinned_source(url: str, target: Path, digest: str, expected_bytes: int) -> FetchProvenance:
    """Fetch pinned bytes, using the City origin only when its public edge returns 403."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".lcc_published_source_", dir=target.parent) as staging_dir:
        staged_target = Path(staging_dir) / "source"
        try:
            provenance = fetch_with_fallback(url, staged_target, max_bytes=MAX_FETCH_BYTES)
        except urllib.error.HTTPError as error:
            mirror_url = SOURCE_FETCH_MIRRORS.get(url)
            if error.code != 403 or mirror_url is None:
                retry_headers = SOURCE_FETCH_RETRY_HEADERS.get(url)
                if error.code != 403 or retry_headers is None:
                    error.add_note(f"pinned_source_url={url}")
                    raise
                try:
                    provenance = fetch_with_fallback(
                        url,
                        staged_target,
                        max_bytes=MAX_FETCH_BYTES,
                        request_headers=retry_headers,
                    )
                except urllib.error.HTTPError as retry_error:
                    retry_error.add_note(f"primary_source_url={url}")
                    retry_error.add_note(f"retry_user_agent={retry_headers.get('User-Agent', '')}")
                    raise
            else:
                try:
                    provenance = fetch_with_fallback(mirror_url, staged_target, max_bytes=MAX_FETCH_BYTES)
                except urllib.error.HTTPError as retry_error:
                    retry_error.add_note(f"primary_source_url={url}")
                    retry_error.add_note(f"retry_source_url={mirror_url}")
                    raise

        if provenance.sha256.lower() != digest.lower() or provenance.bytes_written != expected_bytes:
            raise ValueError("fetched main IFS does not match the manifest checksum and byte count")
        staged_target.replace(target)
        return provenance


def fetch_publication_sources(parsed_dir: Path, raw_dir: Path) -> int:
    manifest = load_manifest(raw_dir)
    domains = load_primary_domains()
    verified = 0
    for record_path in sorted(parsed_dir.glob("*.json")):
        record: dict[str, Any] = json.loads(record_path.read_text(encoding="utf-8"))
        status = record.get("compliance_status")
        if status not in PUBLISHED_STATUSES:
            continue
        code = str(record.get("lpa_code") or "")
        entry = manifest.get(code)
        docs = record.get("source_documents")
        main_docs = [doc for doc in docs if isinstance(doc, dict) and doc.get("doc_role") == "main_ifs"] if isinstance(docs, list) else []
        if not isinstance(entry, dict) or len(main_docs) != 1:
            raise ValueError(f"{code}: expected one main IFS and one manifest entry")
        doc = main_docs[0]
        if is_verified_main_ifs_source(doc, code, domains.get(code, ""), record.get("reporting_year"), entry, raw_dir):
            verified += 1
            continue

        local_path = doc.get("local_path")
        url = doc.get("url")
        digest = doc.get("sha256")
        relative_parts = local_path.split("/") if isinstance(local_path, str) else []
        if (
            not isinstance(local_path, str)
            or not RAW_PATH_RE.fullmatch(local_path)
            or not local_path.startswith(f"raw/{code}/")
            or not isinstance(url, str)
            or url not in {entry.get("url"), entry.get("final_url")}
            or not isinstance(digest, str)
            or digest.lower() != str(entry.get("sha256") or "").lower()
            or not isinstance(entry.get("bytes_written"), int)
            or entry["bytes_written"] <= 0
        ):
            raise ValueError(f"{code}: invalid main IFS manifest metadata")

        target = raw_dir.joinpath(*relative_parts[1:])
        if target.exists():
            raise ValueError(f"{code}: local source exists but does not match the manifest checksum")
        try:
            _fetch_pinned_source(url, target, digest, entry["bytes_written"])
        except ValueError as error:
            raise ValueError(f"{code}: {error}") from error
        if not is_verified_main_ifs_source(doc, code, domains.get(code, ""), record.get("reporting_year"), entry, raw_dir):
            raise ValueError(f"{code}: fetched main IFS failed source provenance verification")
        verified += 1
    return verified


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parsed-dir", type=Path, default=Path("parsed"))
    parser.add_argument("--raw-dir", type=Path, default=Path("raw"))
    args = parser.parse_args()
    count = fetch_publication_sources(args.parsed_dir, args.raw_dir)
    print(f"Verified {count} main IFS source files for published-status records")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
