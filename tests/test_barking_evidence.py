"""The Barking evidence extractor must reject an unpinned source."""

import hashlib
from decimal import Decimal
from pathlib import Path

import pytest
from audits import extract_barking_cited_pages as evidence
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def test_documented_pairs_match_the_pinned_extraction_expectations() -> None:
    document = (Path(__file__).resolve().parent.parent / "audits" / "barking-raw-evidence.md").read_text(encoding="utf-8")
    table = document.split("| Page 31 category | Amount (£) |", 1)[1].split("\n\n", 1)[0]
    pairs = [line.split("|")[1:3] for line in table.splitlines() if line.startswith("|")][1:]
    actual = [(label.strip(), Decimal(amount.strip().replace(",", ""))) for label, amount in pairs]
    expected = [(label, Decimal(amount)) for label, amount in evidence.EXPECTED_CATEGORIES.items()]
    assert actual == expected


def test_rejects_pdf_with_wrong_digest(tmp_path: Path) -> None:
    source = tmp_path / "untrusted.pdf"
    source.write_bytes(b"not the pinned source")
    with pytest.raises(ValueError, match="SHA-256"):
        evidence.main(source)


@pytest.mark.parametrize("tamper", ["none", "swap", "page23", "page30", "page30suffix"])
def test_extracts_selected_pages_and_checks_fixture_label_amount_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tamper: str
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
        if number == 31:
            pairs = list(evidence.EXPECTED_CATEGORIES.items())
            if tamper == "swap":
                pairs[0] = (pairs[0][0], pairs[1][1])
                pairs[1] = (pairs[1][0], evidence.EXPECTED_CATEGORIES[pairs[0][0]])
            lines = [f"{label} \\243{value}" for label, value in pairs]
        else:
            lines = [f"{label} \\243{amount[1:]}" for label, amount in evidence.EXPECTED_SOURCE_ROWS[number]]
            if tamper == f"page{number}":
                lines[0] = lines[0].replace("\\243", "\\2439", 1)
            if tamper == f"page{number}suffix":
                lines[0] += "0"
        operators = [f"({line}) Tj 0 -18 Td" for line in lines]
        stream = DecodedStreamObject()
        stream.set_data(("BT /F1 4 Tf 72 750 Td " + " ".join(operators) + " ET").encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    source = tmp_path / "synthetic.pdf"
    with source.open("wb") as out:
        writer.write(out)
    monkeypatch.setattr(evidence, "EXPECTED_SHA256", hashlib.sha256(source.read_bytes()).hexdigest())
    if tamper != "none":
        with pytest.raises(ValueError, match="label–amount|source row"):
            evidence.main(source)
        return
    evidence.main(source)
    output = capsys.readouterr().out
    assert "--- PDF page 23 ---" in output and "--- PDF page 30 ---" in output
    assert "Page 31 label–amount pairs: 15; sum: £5,528,068.59" in output
