"""Tests for deterministic HTML section parsing and DOCX pagination normalization."""
from __future__ import annotations

import hashlib
from pathlib import Path

from docx import Document
from pypdf import PdfWriter
from scripts.extract_and_validate import validate_record
from scripts.extraction.pagination import extract_html_sections, normalize_docx_pagination
from tests.test_properties import URL, _rec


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


def test_html_block_closes_p_prefix_collision_and_duplicates() -> None:
    blocks = ("div", "section", "article", "aside", "header", "footer", "main", "nav", "table", "ul", "ol", "dl", "blockquote", "pre", "form", "hr", "h1", "h2", "h3", "h4", "h5", "h6")
    for tag in blocks:
        end = "" if tag == "hr" else f"</{tag}>"
        parsed = extract_html_sections(f"<p id='lead'>Intro<{tag}>Block text{end}")
        assert parsed["lead"] == "Intro", tag

    ns = extract_html_sections("<div id='id:cil'>Evil</div><div id='cil'>Real ID</div><div data-page='cil'>Real DP</div><div data-page='data-page:p2'>DP Lit</div><div id='p2'>P2 ID</div><div data-page='p2'>P2 DP</div>")
    assert ns["id:cil"] == "Real ID" and ns["data-page:cil"] == "Real DP" and ns["id:id:cil"] == "Evil"
    assert ns["data-page:p2"] == "P2 DP" and ns["id:p2"] == "P2 ID" and ns["data-page:data-page:p2"] == "DP Lit"

    dup_id = extract_html_sections("<div id='dup'>First £1</div><div id='dup'>Second £2</div>")
    assert "dup" not in dup_id and "id:dup" not in dup_id
    dup_id_same = extract_html_sections("<div id='same'>X</div><div id='same'>X</div><br id='vb'><div id='vb'>Y</div>")
    assert "same" not in dup_id_same and "vb" not in dup_id_same
    dup_dp = extract_html_sections("<div data-page='d'>A</div><div data-page='d'>B</div><div data-page='ok'>C</div><div data-page='ok'>C</div>")
    assert "d" not in dup_dp and "data-page:d" not in dup_dp and dup_dp["ok"] == "C"
    mixed = extract_html_sections("<div id='m'>1</div><div id='m'>2</div><div data-page='m'>3</div>")
    assert "m" not in mixed and "id:m" not in mixed and mixed["data-page:m"] == "3"
    tg = extract_html_sections("<table><thead id='th'><tr><th>H<tbody id='tb1'><tr><td>One<tbody id='tb2'><tr><td>Two<tfoot id='tf'><tr><td>End</table>")
    assert tg["th"] == "H" and tg["tb1"] == "One" and tg["tb2"] == "Two" and tg["tf"] == "End"


def test_validate_record_fails_closed_on_missing_html_anchor(tmp_path: Path) -> None:
    doc = tmp_path / "raw" / "E09000033" / "ifs.html"
    doc.parent.mkdir(parents=True)

    def _audit(html_bytes: bytes, pnum: object) -> list[str]:
        doc.write_bytes(html_bytes)
        rec = _rec()
        digest = hashlib.sha256(html_bytes).hexdigest()
        source_doc = rec["source_documents"][0]
        source_doc.update(file_type="html", local_path="raw/E09000033/ifs.html", sha256=digest)
        manifest = {"E09000033": {"status": "downloaded", "bytes_written": len(html_bytes), "url": URL, "final_url": URL, "file_type": "html", "local_path": source_doc["local_path"], "sha256": digest}}
        rec["transport_and_active_travel_pots"][0]["citation"]["page_number"] = pnum
        return validate_record(rec, raw_dir=tmp_path / "raw", manifest=manifest, audit_strict=True)[1]

    anchored = b"<html><body><section id='section-cil' data-page='p2'>CIL retained \xc2\xa3100,000</section><div id='dup'>A \xc2\xa31</div><div id='dup'>B \xc2\xa32</div></body></html>"
    for bad in ("missing-anchor", "all", "html", "__had_anchors__", "1", "dup", "id:dup"):
        assert any("[H1.2]" in e for e in _audit(anchored, bad)), bad

    # Dropped duplicate data-page='1' must NOT make the doc look anchorless.
    dup_one = b"<html><body><div data-page='1'>A \xc2\xa31</div><div data-page='1'>B \xc2\xa32</div></body></html>"
    assert any("cited HTML anchor '1' not found" in e for e in _audit(dup_one, "1"))

    # Anchorless HTML allows integer page_number 1 only; synthetic/missing anchors fail closed.
    plain = b"<html><body>High Rd Cycleway \xc2\xa3250,000</body></html>"
    for bad in ("missing-anchor", "id:missing", "all", "html", "2"):
        assert any("[H1.2]" in e for e in _audit(plain, bad)), bad
    assert not any("anchor" in e or "synthetic" in e for e in _audit(plain, 1))

    # Bundled HTML must reject missing/other-page anchors rather than falling back to 'all'.
    a, b = "https://www.westminster.gov.uk/ifs/a", "https://www.westminster.gov.uk/ifs/b"
    bundle = (f"<!-- PAGE: a ({a}) --><html><head><link rel='canonical' href='{a}'></head><body>High Rd Cycleway \xc2\xa3250,000</body></html>"
              f"<!-- PAGE: b ({b}) --><html><head><link rel='canonical' href='{b}'></head><body>Other \xc2\xa31</body></html>").encode()
    doc.write_bytes(bundle)
    rec = _rec()
    rec["source_documents"][0].update(url="https://www.westminster.gov.uk/ifs", local_path="raw/E09000033/ifs.html", sha256=hashlib.sha256(bundle).hexdigest())
    rec["transport_and_active_travel_pots"][0]["citation"].update(source_url=a, page_number="b")
    mf = {"E09000033": {**rec["source_documents"][0], "status": "downloaded", "bytes_written": len(bundle), "final_url": "https://www.westminster.gov.uk/ifs", "subpage_urls": [a, b]}}
    assert any("cited HTML anchor 'b' not found" in e for e in validate_record(rec, raw_dir=tmp_path / "raw", manifest=mf, audit_strict=True)[1])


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
