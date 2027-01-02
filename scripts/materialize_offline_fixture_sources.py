#!/usr/bin/env python3
"""Create deterministic source bytes for the offline retrieval fixture gate."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_CODES = ("E09000001", "E09000012", "E09000028", "E09000032")


def _fixture_pdf_bytes() -> bytes:
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Resources << >> /Contents 4 0 R >>",
        b"<< /Length 0 >>\nstream\n\nendstream",
    )
    payload = b"%PDF-1.4\n"
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(payload))
        payload += f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n"
    xref_offset = len(payload)
    payload += b"xref\n0 5\n0000000000 65535 f\n"
    payload += b"".join(f"{offset:010d} 00000 n\n".encode("ascii") for offset in offsets[1:])
    payload += b"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n"
    return payload + str(xref_offset).encode("ascii") + b"\n%%EOF\n"


def _write_if_matching(path: Path, payload: bytes) -> None:
    if path.is_symlink():
        raise ValueError(f"Fixture source path must not be a symlink: {path}")
    if path.exists():
        if not path.is_file() or path.read_bytes() != payload:
            raise ValueError(f"Fixture source already exists with different bytes: {path}")
        return
    path.write_bytes(payload)


def materialize_offline_fixture_sources(raw_dir: Path) -> int:
    """Write fixture PDFs only when their pinned fixture hashes match the source bytes."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_root = raw_dir.resolve()
    payload = _fixture_pdf_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    manifest: dict[str, dict[str, Any]] = {}

    for code in FIXTURE_CODES:
        fixture_path = REPO_ROOT / "sample_data" / "parsed" / f"{code}.json"
        record = json.loads(fixture_path.read_text(encoding="utf-8"))
        docs = record.get("source_documents")
        if not isinstance(docs, list):
            raise ValueError(f"{code}: fixture source_documents must be a list.")
        matches = [
            doc
            for doc in docs
            if isinstance(doc, dict)
            and doc.get("doc_role") == "main_ifs"
            and doc.get("reporting_year") == "2025/26"
        ]
        if len(matches) != 1:
            raise ValueError(f"{code}: expected exactly one 2025/26 main IFS fixture.")
        doc = matches[0]
        local_path = doc.get("local_path")
        if (
            not isinstance(local_path, str)
            or local_path.split("/") != ["raw", code, "ifs_2025_26.pdf"]
            or doc.get("sha256") != digest
            or doc.get("file_type") != "pdf"
        ):
            raise ValueError(f"{code}: fixture source metadata does not match the pinned synthetic PDF.")

        target = raw_dir / code / "ifs_2025_26.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.resolve().is_relative_to(raw_root):
            raise ValueError(f"{code}: fixture source path escapes the raw directory.")
        _write_if_matching(target, payload)
        url = doc.get("url")
        if not isinstance(url, str) or not url:
            raise ValueError(f"{code}: fixture source URL is missing.")
        manifest[code] = {
            "status": "downloaded",
            "bytes_written": len(payload),
            "url": url,
            "final_url": url,
            "sha256": digest,
            "local_path": local_path,
            "file_type": "pdf",
            "source_page": None,
            "subpage_urls": [],
        }

    manifest_path = raw_dir / "manifest.json"
    if manifest_path.exists():
        current = json.loads(manifest_path.read_text(encoding="utf-8"))
        if current != manifest:
            raise ValueError(f"Fixture manifest already exists with different entries: {manifest_path}")
    else:
        _write_if_matching(manifest_path, (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
    return len(manifest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, default=Path("sample_data/raw"))
    args = parser.parse_args()
    count = materialize_offline_fixture_sources(args.raw_dir)
    print(f"Materialized {count} checksum-pinned offline fixture sources in {args.raw_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
