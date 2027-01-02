#!/usr/bin/env python3
"""Regenerate the seed corpus' pinned source PDFs from the parsed fixtures.

`sample_data/*` is the offline fixture corpus used by the CI smoke gate. It has to be
self-consistent: each `sample_data/parsed/*.json` record cites a page, a verbatim row label
and an amount, so the pinned PDF under `sample_data/raw/` must actually contain those pages
for `extract_and_validate.py --raw-dir` to verify anything. Placeholder stubs make every
citation cross-check warn, which silently turns the gate into a no-op.

This script writes a minimal but genuine multi-page PDF per authority, with each cited page
carrying the cited label and amount, then re-pins the SHA-256 in both the parsed record and
`sample_data/raw/manifest.json`. Output is deterministic, so re-running it is a no-op.

Usage:
    python scripts/build_fixture_sources.py            # rewrite sources in place
    python scripts/build_fixture_sources.py --check    # fail if they are out of date
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PARSED_DIR = REPO_ROOT / "sample_data" / "parsed"
RAW_DIR = REPO_ROOT / "sample_data" / "raw"


def _iter_citations(node: Any, out: list[tuple[dict[str, Any], float]]) -> None:
    """Collect every (citation, amount) pair, including sibling `<field>_citation` keys."""
    if isinstance(node, dict):
        if isinstance(node.get("amount_gbp"), (int, float)) and isinstance(node.get("citation"), dict):
            out.append((node["citation"], float(node["amount_gbp"])))
        for key, value in node.items():
            if key.endswith("_citation") and isinstance(value, dict):
                amount = node.get(key[: -len("_citation")])
                if isinstance(amount, (int, float)):
                    out.append((value, float(amount)))
        for value in node.values():
            _iter_citations(value, out)
    elif isinstance(node, list):
        for value in node:
            _iter_citations(value, out)


def cited_pages(record: dict[str, Any]) -> dict[int, list[str]]:
    """Map each cited page number to the lines that must appear on it."""
    pairs: list[tuple[dict[str, Any], float]] = []
    _iter_citations(record, pairs)
    pages: dict[int, list[str]] = {}
    for citation, amount in pairs:
        page = citation.get("page_number")
        if not isinstance(page, int):
            continue
        label = str(citation.get("verbatim_row_label") or "")
        pages.setdefault(page, []).append(f"{label} | £{amount:,.2f} |")
    return pages


def _pdf_escape(text: str) -> str:
    # The page font declares /WinAnsiEncoding, so map to cp1252 rather than dropping to
    # ASCII: that preserves '£', which the amount matcher depends on.
    encoded = text.encode("cp1252", "replace").decode("latin-1")
    return encoded.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def build_pdf(pages: dict[int, list[str]], total_pages: int) -> bytes:
    """Render cited pages (and blanks for the rest) as a valid, text-bearing PDF."""
    font_id = 3 + total_pages * 2
    objects: list[bytes] = [b"", b""]  # placeholders: catalog, page tree
    kids: list[str] = []
    for page_no in range(1, total_pages + 1):
        lines = pages.get(page_no, [f"London IFS 2025/26 — page {page_no}"])
        # Real IFS pages carry a title block. Without one, a page holding a single short
        # table row falls under the near-empty threshold and is flagged ocr_required.
        header = f"Infrastructure Funding Statement 2025/26 — page {page_no}"
        content = ["BT", "/F1 11 Tf", "40 800 Td", "14 TL"]
        content.append(f"({_pdf_escape(header)}) Tj T*")
        content.extend(f"({_pdf_escape(line)}) Tj T*" for line in lines)
        content.append("ET")
        stream = "\n".join(content).encode("latin-1", "replace")
        page_id = len(objects) + 1
        content_id = len(objects) + 2
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode()
        )
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
        )
        kids.append(f"{page_id} 0 R")

    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {total_pages} >>".encode()
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, payload in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + payload + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    return bytes(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify the pinned sources are current instead of rewriting them",
    )
    args = parser.parse_args()

    manifest_path = RAW_DIR / "manifest.json"
    manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    stale: list[str] = []
    written = 0

    for parsed_path in sorted(PARSED_DIR.glob("*.json")):
        record: dict[str, Any] = json.loads(parsed_path.read_text(encoding="utf-8"))
        docs = [doc for doc in record.get("source_documents") or [] if isinstance(doc, dict)]
        main_docs = [doc for doc in docs if doc.get("doc_role") == "main_ifs"]
        if not main_docs:
            continue
        code = str(record["lpa_code"])
        pages = cited_pages(record)
        payload = build_pdf(pages, max(pages) if pages else 1)
        digest = hashlib.sha256(payload).hexdigest()
        local_path = f"raw/{code}/ifs_2025_26.pdf"
        dest = RAW_DIR / code / "ifs_2025_26.pdf"

        current = dest.read_bytes() if dest.is_file() else b""
        if hashlib.sha256(current).hexdigest() == digest:
            continue
        if args.check:
            stale.append(code)
            continue

        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        doc = main_docs[0]
        doc.update(sha256=digest, local_path=local_path, file_type="pdf", reporting_year="2025/26")
        parsed_path.write_bytes(
            json.dumps(record, indent=2, ensure_ascii=True).encode("ascii")
        )
        entry = manifest.setdefault(code, {})
        entry.update(
            bytes_written=len(payload),
            capture_method="generated_from_parsed_citations",
            file_type="pdf",
            local_path=local_path,
            sha256=digest,
            status="downloaded",
            url=doc["url"],
            final_url=doc["url"],
            lpa_name=entry.get("lpa_name") or record.get("lpa_name", ""),
        )
        written += 1
        print(f"rebuilt {code}: {max(pages) if pages else 1} pages, {len(payload)} bytes, sha256={digest[:12]}")

    if args.check:
        if stale:
            print(f"ERROR: pinned fixture sources are stale for {sorted(stale)}", file=sys.stderr)
            return 1
        print(f"Pinned fixture sources are current for {len(list(PARSED_DIR.glob('*.json')))} records")
        return 0

    if written:
        # write_bytes, not write_text: write_text translates "\n" to os.linesep, which made
        # the output CRLF on Windows and LF on Linux, so the pinned files could never be
        # byte-identical across platforms.
        manifest_path.write_bytes(
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        )
    print(f"{written} fixture source(s) rebuilt, {len(manifest)} manifest entries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
