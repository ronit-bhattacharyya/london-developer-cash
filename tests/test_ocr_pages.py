"""Tests for Layer 3 image-only page detection and selective OCR fallback."""
from __future__ import annotations

import hashlib
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter
from scripts.extract_and_validate import validate_record
from scripts.extraction.ocr_pages import (
    _default_tesseract_backend,
    _has_tesseract,
    _safe_render_scale,
    detect_image_only_pages,
    run_selective_ocr,
    summarize_ocr_flags,
)
from tests.test_validator import _valid_base_record


def _write_minimal_pdf(path: Path, page_texts: list[str]) -> None:
    objs: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids: list[str] = []
    for text in page_texts:
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1") if text else b""
        objs.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
        kids.append(f"{len(objs) + 1} 0 R")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {len(objs)} 0 R >>".encode())
    objs[0], objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    out, offsets = bytearray(b"%PDF-1.4\n"), [0]
    for idx, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets[1:]) + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    path.write_bytes(bytes(out))


def test_detect_image_only_bounds_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_path = tmp_path / "enfield_like.pdf"
    _write_minimal_pdf(pdf_path, ["", "", "Infrastructure Funding Statement 2025/26 Borough CIL Total £100,000.00"])
    audits = detect_image_only_pages(pdf_path)
    assert [a.ocr_required for a in audits] == [True, True, False] and summarize_ocr_flags(audits) == ["OCR_REQUIRED_PAGES:1,2"]
    with pytest.raises(ValueError, match="MAX_AUDIT_BYTES"):
        detect_image_only_pages(pdf_path, max_bytes=10)
    with pytest.raises(ValueError, match="MAX_AUDIT_PAGES"):
        detect_image_only_pages(pdf_path, max_pages=2)
    bad_plumber = types.SimpleNamespace(open=lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setitem(sys.modules, "pdfplumber", bad_plumber)
    fb = detect_image_only_pages(pdf_path)
    assert len(fb) == 3 and all(a.engine == "pypdf" for a in fb)
    with pytest.raises(ValueError, match="MAX_AUDIT_PAGES"):
        detect_image_only_pages(pdf_path, max_pages=2)


def test_selective_ocr_timeout_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_path = tmp_path / "scan.pdf"
    _write_minimal_pdf(pdf_path, ["", "Readable body text with far more than twenty-five non-whitespace chars."])
    called: list[int] = []
    res = run_selective_ocr(pdf_path, detect_image_only_pages(pdf_path), backend=lambda _p, n: (called.append(n) or "Published December 2026", 0.92))
    assert called == [1] and res[0].ocr_applied and res[0].ocr_confidence == 0.92 and not res[1].ocr_applied
    seen: dict[str, Any] = {}
    fake_img = types.SimpleNamespace(close=lambda: None)
    fake_page = types.SimpleNamespace(get_size=lambda: (600, 800), render=lambda scale: types.SimpleNamespace(to_pil=lambda: fake_img), close=lambda: None)
    class _FakeDoc:
        def __getitem__(self, _i: int) -> Any: return fake_page
        def close(self) -> None: pass
    monkeypatch.setitem(sys.modules, "pypdfium2", types.SimpleNamespace(PdfDocument=lambda _p: _FakeDoc()))
    monkeypatch.setitem(sys.modules, "pytesseract", types.SimpleNamespace(Output=types.SimpleNamespace(DICT="dict"), image_to_data=lambda _i, **kw: (seen.update(kw) or {"text": ["Total"], "conf": ["91"]})))
    assert _default_tesseract_backend(pdf_path, 1) == ("Total", 0.91) and seen.get("timeout") == 15
    blank, writer = tmp_path / "blank.pdf", PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with blank.open("wb") as fh:
        writer.write(fh)
    monkeypatch.setattr("scripts.extraction.ocr_pages.shutil.which", lambda _cmd: None)
    assert not _has_tesseract() and run_selective_ocr(blank, detect_image_only_pages(blank), backend=None)[0].engine == "unavailable"
    monkeypatch.setattr("scripts.extraction.ocr_pages._has_tesseract", lambda: True)
    monkeypatch.setattr("scripts.extraction.ocr_pages._default_tesseract_backend", lambda _p, _n: (_ for _ in ()).throw(OSError("missing")))
    fc2 = run_selective_ocr(blank, detect_image_only_pages(blank), backend=None)
    assert not fc2[0].ocr_applied and fc2[0].engine == "unavailable"
    assert _safe_render_scale(600, 800) == 2.0 and _safe_render_scale(10000, 10000) < 1.0 and _safe_render_scale(0, 100) == 0.0


def _make_pdf_rec(tmp_path: Path, pages: list[str]) -> tuple[dict[str, Any], dict[str, Any], Path]:
    schema = json.loads(Path("config/ifs_schema.json").read_text(encoding="utf-8"))
    raw = tmp_path / "raw" / "E09000010"
    raw.mkdir(parents=True, exist_ok=True)
    pdf = raw / "ifs.pdf"
    _write_minimal_pdf(pdf, pages)
    rec = _valid_base_record()
    rec["lpa_code"], rec["publication_date"] = "E09000010", None
    rec["source_documents"][0] = {"url": "https://example.gov.uk/e.pdf", "file_type": "pdf", "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(), "local_path": "E09000010/ifs.pdf"}
    rec["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["citation"]["source_url"] = "https://example.gov.uk/e.pdf"
    return rec, schema, tmp_path / "raw"


def test_validate_record_flags_image_only_pages(tmp_path: Path) -> None:
    rec, schema, raw_root = _make_pdf_rec(tmp_path, ["", ""])
    ok, errs, warns = validate_record(rec, schema, audit_strict=True, raw_dir=raw_root)
    assert not ok and any("ocr_required" in e for e in errs) and any("Cover page(s)" in w for w in warns)


def test_validate_record_ocr_never_primary_and_sparse_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scripts.extraction.ocr_pages._has_tesseract", lambda: False)
    rec, schema, raw_root = _make_pdf_rec(tmp_path, [""])
    ok_hi, errs_hi, _ = validate_record(rec, schema, audit_strict=True, raw_dir=raw_root, ocr_backend=lambda _p, _n: ("Total CIL receipts 1,000,000.00", 0.95))
    assert not ok_hi and any("para_1b_receipts_in_year" in e and "ocr_required" in e and "human review" in e and "0.95" in e for e in errs_hi)
    _, errs_low, _ = validate_record(rec, schema, audit_strict=True, raw_dir=raw_root, ocr_backend=lambda _p, _n: ("1,000,000.00", 0.3))
    assert any("para_1b_receipts_in_year" in e and "low confidence" in e and "ocr_required" in e for e in errs_low)
    rec_mp, schema_mp, raw_mp = _make_pdf_rec(tmp_path / "mp", ["Total CIL receipts 1,000,000.00 printed", ""])
    p1b = rec_mp["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]
    p1b["citation"]["page_number"], p1b["is_derived"], p1b["derivation_note"] = "1-2", True, "500,000 + 500,000 = 1,000,000"
    _, errs_mp, _ = validate_record(rec_mp, schema_mp, audit_strict=True, raw_dir=raw_mp)
    assert any("para_1b_receipts_in_year" in e and "cited page 2" in e and "ocr_required" in e for e in errs_mp)
    rec_sp, schema_sp, raw_sp = _make_pdf_rec(tmp_path / "sp", ["Total 1,000,000.00"])
    rec_sp["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["citation"]["verbatim_row_label"] = "Total"
    _, errs_sp, _ = validate_record(rec_sp, schema_sp, audit_strict=True, raw_dir=raw_sp)
    assert any("para_1b_receipts_in_year" in e and "ocr_required" in e for e in errs_sp)
