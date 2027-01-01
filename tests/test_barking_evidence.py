"""The Barking evidence extractor must reject an unpinned source."""

import hashlib
from pathlib import Path

import pytest
from audits import extract_barking_cited_pages as evidence
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def test_rejects_pdf_with_wrong_digest(tmp_path: Path) -> None:
    source = tmp_path / "untrusted.pdf"
    source.write_bytes(b"not the pinned source")
    with pytest.raises(ValueError, match="SHA-256"):
        evidence.main(source)


def test_extracts_selected_pages_and_reconciles_fixture_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica"), NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})
    font_ref = writer._add_object(font)
    for number in range(1, 32):
        page = writer.add_blank_page(width=612, height=792)
        if number not in (23, 30, 31):
            continue
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
        lines = (["1.00"] * 14 + ["5,528,054.59"]) if number == 31 else [str(number)]
        operators = [f"(\\243{line}) Tj 0 -18 Td" for line in lines]
        stream = DecodedStreamObject()
        stream.set_data(("BT /F1 12 Tf 72 750 Td " + " ".join(operators) + " ET").encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    source = tmp_path / "synthetic.pdf"
    with source.open("wb") as out:
        writer.write(out)
    monkeypatch.setattr(evidence, "EXPECTED_SHA256", hashlib.sha256(source.read_bytes()).hexdigest())
    evidence.main(source)
    output = capsys.readouterr().out
    assert "--- PDF page 23 ---" in output and "--- PDF page 30 ---" in output
    assert "Page 31 currency tokens: 15; sum: £5,528,068.59" in output
