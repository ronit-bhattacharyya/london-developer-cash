#!/usr/bin/env python3
"""Fetch and checksum-verify the main IFS files used by published-status records."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

if __package__:
    from .extraction.fetch_provenance import MAX_FETCH_BYTES, fetch_with_fallback
    from .publication_provenance import RAW_PATH_RE, is_verified_main_ifs_source, load_manifest, load_primary_domains
else:
    from extraction.fetch_provenance import MAX_FETCH_BYTES, fetch_with_fallback
    from publication_provenance import RAW_PATH_RE, is_verified_main_ifs_source, load_manifest, load_primary_domains

PUBLISHED_STATUSES = {"published_on_time", "published_late", "published_date_unknown"}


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
        provenance = fetch_with_fallback(url, target, max_bytes=MAX_FETCH_BYTES)
        if provenance.sha256.lower() != digest.lower() or provenance.bytes_written != entry["bytes_written"]:
            raise ValueError(f"{code}: fetched main IFS does not match the manifest checksum and byte count")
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
