"""Tests for Layer 1/2 fetch provenance and deterministic HTML/DOCX pagination."""
from __future__ import annotations

import hashlib
from pathlib import Path

from docx import Document
from pypdf import PdfWriter
from scripts.extraction.fetch_provenance import (
    extract_html_sections,
    fetch_with_fallback,
    normalize_docx_pagination,
    record_fetch_provenance,
)


def test_fetch_with_fallback_records_http_provenance(tmp_path: Path) -> None:
    dest = tmp_path / "ifs.pdf"
    payload = b"%PDF-1.4 fake bytes"

    def fake_http(_url: str, _timeout: int) -> tuple[bytes, str, int, str, str | None, str | None]:
        return payload, "https://council.gov.uk/final/ifs.pdf", 200, "application/pdf", '"etag-1"', "Tue, 01 Dec 2026 00:00:00 GMT"

    prov = fetch_with_fallback("https://council.gov.uk/ifs", dest, http_fetcher=fake_http)
    assert prov.capture_method == "http"
    assert prov.final_url == "https://council.gov.uk/final/ifs.pdf"
    assert prov.http_status == 200
    assert prov.sha256 == hashlib.sha256(payload).hexdigest()
    assert prov.bytes_written == len(payload)

    manifest: dict[str, object] = {"E09000004": {"existing_note": "keep"}}
    merged = record_fetch_provenance(manifest, "E09000004", "Bexley", prov, "E09000004/ifs.pdf")
    assert merged["existing_note"] == "keep"
    assert merged["capture_method"] == "http"
    assert merged["final_url"] == "https://council.gov.uk/final/ifs.pdf"


def test_fetch_with_fallback_uses_browser_on_bot_gate(tmp_path: Path) -> None:
    dest = tmp_path / "challenge.pdf"
    rendered = b"%PDF-1.4 rendered"

    def blocked_http(_url: str, _timeout: int) -> tuple[bytes, str, int, str, str | None, str | None]:
        return b"<html>Just a moment... enable javascript</html>", "https://council.gov.uk/hub", 200, "text/html", None, None

    def fake_browser(_url: str, out_path: Path) -> tuple[str, int, str]:
        out_path.write_bytes(rendered)
        return "https://council.gov.uk/ifs.pdf", 200, "application/pdf"

    prov = fetch_with_fallback("https://council.gov.uk/hub", dest, http_fetcher=blocked_http, browser_fallback=fake_browser)
    assert prov.capture_method == "browser_render"
    assert prov.sha256 == hashlib.sha256(rendered).hexdigest()


def test_extract_html_sections_binds_anchors_and_data_page() -> None:
    html = (
        "<html><body>"
        "<section id='section-cil' data-page='p2'>CIL retained £100,000</section>"
        "<section id='section-s106'>S106 cycling £50,000</section>"
        "</body></html>"
    )
    sections = extract_html_sections(html)
    assert "CIL retained" in sections["p2"]
    assert "CIL retained" in sections["section-cil"]
    assert "S106 cycling" in sections["section-s106"]
    assert "S106 cycling" in sections["all"]


def test_normalize_docx_pagination_modes(tmp_path: Path) -> None:
    docx_path = tmp_path / "th.docx"
    doc = Document()
    doc.add_paragraph("Page one content")
    doc.add_page_break()
    doc.add_paragraph("Page two content")
    doc.save(str(docx_path))

    pages, mode = normalize_docx_pagination(docx_path)
    assert mode == "ooxml_breaks"
    assert "Page one" in pages[1] and "Page two" in pages[2]

    def fake_converter(_src: Path, dst: Path) -> Path:
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        with dst.open("wb") as fh:
            writer.write(fh)
        return dst

    pdf_pages, pdf_mode = normalize_docx_pagination(docx_path, pdf_converter=fake_converter)
    assert pdf_mode == "converted_pdf"
    assert list(pdf_pages.keys()) == [1]
