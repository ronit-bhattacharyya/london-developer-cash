"""Tests for deterministic HTML section parsing and DOCX pagination normalization."""
from __future__ import annotations

import hashlib
from pathlib import Path

from docx import Document
from pypdf import PdfWriter
from scripts.extract_and_validate import validate_record
from scripts.extraction.pagination import extract_html_sections, normalize_docx_pagination
from tests.test_properties import _rec


def test_extract_html_sections_anchors_implicit_close_and_collisions() -> None:
    html = (
        "<html><head><style>.x{color:red}</style><script>var s=1;</script></head>"
        "<body><section id='section-cil' data-page='p2'>CIL retained £100,000</section>"
        "<section id='section-s106'>S106 cycling £50,000</section></body></html>"
    )
    sections = extract_html_sections(html)
    assert "CIL retained" in sections["p2"] and "CIL retained" in sections["section-cil"]
    assert "S106 cycling" in sections["section-s106"] and "S106 cycling" in sections["all"]
    assert "var s=1" not in sections["all"] and "color:red" not in sections["all"]

    implicit = extract_html_sections("<p id='cil'>CIL<p id='s106'>S106 £50,000")
    assert implicit["cil"] == "CIL" and "50,000" not in implicit["cil"] and "50,000" in implicit["s106"]

    clash = extract_html_sections("<div id='p2'>ID text</div><div data-page='p2'>DP text</div>")
    assert "p2" not in clash and clash["id:p2"] == "ID text" and clash["data-page:p2"] == "DP text"

    reserved = extract_html_sections("<div id='html'>bad</div><div data-page='all'>also bad</div>")
    assert "html" not in reserved and reserved["all"] == "bad also bad"


def test_validate_record_fails_closed_on_missing_html_anchor(tmp_path: Path) -> None:
    html = (
        "<html><body><section id='section-cil' data-page='p2'>CIL retained £100,000</section>"
        "<section id='section-s106'>S106 cycling £50,000</section></body></html>"
    )
    doc = tmp_path / "raw" / "E09000099" / "ifs.html"
    doc.parent.mkdir(parents=True)
    raw_bytes = html.encode("utf-8")
    doc.write_bytes(raw_bytes)
    rec = _rec()
    rec["source_documents"][0]["sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    rec["transport_and_active_travel_pots"][0]["citation"]["page_number"] = "missing-anchor"
    manifest = {"E09000099": rec["source_documents"][0]}
    _, errors, _ = validate_record(rec, raw_dir=tmp_path / "raw", manifest=manifest, audit_strict=True)
    assert any("cited HTML anchor 'missing-anchor' not found" in e for e in errors)

    # Explicit prefixed anchor fails closed even on an anchorless HTML document.
    plain_html = b"<html><body>High Rd Cycleway \xc2\xa3250,000</body></html>"
    doc.write_bytes(plain_html)
    rec2 = _rec()
    rec2["source_documents"][0]["sha256"] = hashlib.sha256(plain_html).hexdigest()
    rec2["transport_and_active_travel_pots"][0]["citation"]["page_number"] = "id:missing"
    _, errors2, _ = validate_record(rec2, raw_dir=tmp_path / "raw", manifest={"E09000099": rec2["source_documents"][0]}, audit_strict=True)
    assert any("cited HTML anchor 'id:missing' not found" in e for e in errors2)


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
