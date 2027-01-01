"""Reproduce selected Barking and Dagenham source evidence from the pinned PDF."""

from __future__ import annotations

import hashlib
import re
import sys
from decimal import Decimal
from pathlib import Path

import pypdfium2

EXPECTED_SHA256 = "b8fc0b1959558dc784fce53992254da4f85a3c7b05fa1738332b0f2c719bb9a0"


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
            if number == 31:
                amounts = re.findall(r"£\s*([\d,]+(?:\.\d{2})?)", text)
                total = sum((Decimal(value.replace(",", "")) for value in amounts), Decimal("0"))
                print(f"Page 31 category rows: {len(amounts)}; sum: £{total:,.2f}")
                if len(amounts) != 15 or total != Decimal("5528068.59"):
                    raise ValueError("Page 31 category extraction does not match the recorded evidence")
    finally:
        document.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python audits/extract_barking_cited_pages.py <source-pdf>")
    main(Path(sys.argv[1]))
