"""Tests for Layer 1/2 fetch provenance and deterministic HTML/DOCX pagination."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from docx import Document
from pypdf import PdfWriter
from scripts.extract_and_validate import validate_record
from scripts.extraction.fetch_provenance import (
    extract_html_sections,
    fetch_with_fallback,
    normalize_docx_pagination,
    record_fetch_provenance,
)
from tests.test_properties import _rec


def test_fetch_with_fallback_records_http_provenance(tmp_path: Path) -> None:
    dest, payload = tmp_path / "ifs.pdf", b"%PDF-1.4 fake bytes"
    prov = fetch_with_fallback(
        "https://council.gov.uk/ifs", dest,
        http_fetcher=lambda _u, _t: (payload, "https://council.gov.uk/final/ifs.pdf", 200, "application/pdf", '"etag-1"', "Tue, 01 Dec 2026 00:00:00 GMT"),
    )
    assert (prov.capture_method, prov.http_status, prov.bytes_written) == ("http", 200, len(payload))
    assert prov.final_url == "https://council.gov.uk/final/ifs.pdf" and prov.sha256 == hashlib.sha256(payload).hexdigest()
    manifest: dict[str, object] = {"E09000004": {"existing_note": "keep"}}
    merged = record_fetch_provenance(manifest, "E09000004", "Bexley", prov, "E09000004/ifs.pdf")
    assert merged["existing_note"] == "keep" and merged["capture_method"] == "http" and merged["final_url"] == prov.final_url


def test_fetch_with_fallback_uses_browser_on_bot_gate(tmp_path: Path) -> None:
    dest, rendered = tmp_path / "challenge.pdf", b"%PDF-1.4 rendered"

    def fake_browser(_u: str, out_path: Path) -> tuple[str, int, str]:
        out_path.write_bytes(rendered)
        return "https://council.gov.uk/ifs.pdf", 200, "application/pdf"
    prov = fetch_with_fallback(
        "https://council.gov.uk/hub", dest,
        http_fetcher=lambda _u, _t: (b"<html>Just a moment... enable javascript</html>", "https://council.gov.uk/hub", 200, "text/html", None, None),
        browser_fallback=fake_browser,
    )
    assert prov.capture_method == "browser_render" and prov.sha256 == hashlib.sha256(rendered).hexdigest()


def test_fetch_with_fallback_rejects_bad_browser_scheme_and_oversized(tmp_path: Path) -> None:
    dest = tmp_path / "stale.pdf"
    dest.write_bytes(b"stale")
    blocked = lambda _u, _t: (b"blocked", "https://council.gov.uk/ifs", 403, "text/html", None, None)  # noqa: E731
    with pytest.raises(RuntimeError, match="no fresh file"):
        fetch_with_fallback("https://council.gov.uk/ifs", dest, http_fetcher=blocked, browser_fallback=lambda _u, _p: ("https://council.gov.uk/ifs", 200, "application/pdf"))
    with pytest.raises(RuntimeError, match="HTTP 403"):
        fetch_with_fallback("https://council.gov.uk/ifs", dest, http_fetcher=blocked, browser_fallback=lambda _u, p: (p.write_bytes(b"x") and "https://council.gov.uk/ifs", 403, "text/html"))
    assert dest.read_bytes() == b"stale"
    with pytest.raises(ValueError, match="Disallowed URL scheme"):
        fetch_with_fallback("file:///etc/passwd", dest)
    with pytest.raises(ValueError, match="exceeded"):
        fetch_with_fallback("https://council.gov.uk/big", dest, max_bytes=4, http_fetcher=lambda _u, _t: (b"12345", "https://council.gov.uk/big", 200, "application/pdf", None, None))


def test_extract_html_sections_and_missing_anchor_fails_closed(tmp_path: Path) -> None:
    html = "<html><body><section id='section-cil' data-page='p2'>CIL retained £100,000</section><section id='section-s106'>S106 cycling £50,000</section></body></html>"
    sections = extract_html_sections(html)
    assert "CIL retained" in sections["p2"] and "CIL retained" in sections["section-cil"]
    assert "S106 cycling" in sections["section-s106"] and "S106 cycling" in sections["all"]
    clash = extract_html_sections("<div id='p2'>ID text</div><div data-page='p2'>DP text</div>")
    assert "p2" not in clash and clash["id:p2"] == "ID text" and clash["data-page:p2"] == "DP text"

    raw = tmp_path / "raw"
    doc = raw / "E09000099" / "ifs.html"
    doc.parent.mkdir(parents=True)
    doc.write_bytes(html.encode())
    rec = _rec()
    rec["source_documents"][0]["sha256"] = hashlib.sha256(html.encode()).hexdigest()
    rec["transport_and_active_travel_pots"][0]["citation"]["page_number"] = "missing-anchor"
    _, errors, _ = validate_record(rec, raw_dir=raw, audit_strict=True)
    assert any("cited HTML anchor 'missing-anchor' not found" in e for e in errors)


def test_normalize_docx_pagination_modes(tmp_path: Path) -> None:
    docx_path = tmp_path / "th.docx"
    doc = Document()
    doc.add_paragraph("Page one content")
    doc.add_page_break()
    doc.add_paragraph("Page two content")
    doc.save(str(docx_path))
    pages, mode = normalize_docx_pagination(docx_path)
    assert mode == "ooxml_breaks" and "Page one" in pages[1] and "Page two" in pages[2]

    def fake_converter(_src: Path, dst: Path) -> Path:
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        with dst.open("wb") as fh:
            writer.write(fh)
        return dst
    pdf_pages, pdf_mode = normalize_docx_pagination(docx_path, pdf_converter=fake_converter)
    assert pdf_mode == "converted_pdf" and list(pdf_pages.keys()) == [1]
