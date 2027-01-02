"""Reproduce selected Barking and Dagenham source evidence from the pinned PDF."""

from __future__ import annotations

import hashlib
import re
import sys
from decimal import Decimal
from pathlib import Path

import pypdfium2

EXPECTED_SHA256 = "b8fc0b1959558dc784fce53992254da4f85a3c7b05fa1738332b0f2c719bb9a0"
EXPECTED_CATEGORIES = {
    "Air Quality Monitoring": "100631.82", "Car clubs": "47337.58", "Carbon Offset": "1561758.95",
    "CCTV": "5000", "Education": "444501.90", "Electric Vehicle Infrastructure": "14738",
    "Employment and skills": "84876.97", "Environmental Improvements": "424690.80",
    "Food sector": "547219.70", "Highways": "592180.01", "Parking": "43771.34",
    "Parks": "663099.61", "Public transport": "703608.25", "TfL Highways": "167853.66",
    "Travel Plans": "126800",
}
EXPECTED_SOURCE_ROWS = {
    23: [
        ("Total amount of all CIL receipts collected including Mayoral CIL", "£1,771,608.71"),
        ("Total amount of CIL receipts collected excluding Mayoral CIL", "£1,040,978.03"),
        ("The total amount of CIL expenditure (excluding administrative expenses)", "£1,413,489.04"),
        ("Summary details of the amount of CIL spent on administrative expenses pursuant to regulation 61, and that amount expressed as a percentage of CIL collected in that year in accordance with that regulation", "£81,274.14"),
        ("The total amount of CIL receipts received in 2025/26 retained at the end of the year (including CIL that has been allocated)", "£832,782.42"),
        ("CIL receipts from previous years retained at the end of 2025/26 (including CIL that has been allocated)", "£7,507,018.15"),
    ],
    30: [("The total amount of S106 receipts money which was allocated but not spent during 2025/26", "£5,528,068.59")],
}


def main(path: Path) -> None:
    with path.open("rb") as source:
        content = source.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise ValueError("Source PDF exceeds the 10 MiB evidence limit")
    actual = hashlib.sha256(content).hexdigest()
    if actual != EXPECTED_SHA256:
        raise ValueError("Source PDF SHA-256 does not match the pinned manifest")
    document = pypdfium2.PdfDocument(content)
    try:
        for number in (23, 30, 31):
            page = document[number - 1]
            text_page = page.get_textpage()
            try:
                text = text_page.get_text_range()
            finally:
                text_page.close()
                page.close()
            print(f"\n--- PDF page {number} ---\n{text}")
            normalized = " ".join(text.split())
            for label, amount in EXPECTED_SOURCE_ROWS.get(number, []):
                if not re.search(re.escape(f"{label} {amount}") + r"(?![\d,]|\.\d)", normalized):
                    raise ValueError(f"Page {number} source row did not match: {label}")
            if number == 31:
                pairs = re.findall(r"(?m)^([^\r\n£]+?)\s+£\s*([\d,]+(?:\.\d{2})?)\s*$", text)
                actual = [(label.strip(), Decimal(value.replace(",", ""))) for label, value in pairs]
                expected = [(label, Decimal(value)) for label, value in EXPECTED_CATEGORIES.items()]
                if actual != expected:
                    raise ValueError("Page 31 label–amount pairs do not match the recorded evidence")
                total = sum((amount for _, amount in actual), Decimal("0"))
                print(f"Page 31 label–amount pairs: {len(actual)}; sum: £{total:,.2f}")
    finally:
        document.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python audits/extract_barking_cited_pages.py <source-pdf>")
    main(Path(sys.argv[1]))
