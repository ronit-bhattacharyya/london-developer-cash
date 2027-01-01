"""Rounded HTML amounts must match their section, row and reporting-year column."""
import pytest
from scripts.extract_and_validate import _html_section_proves_rounded_millions

HTML = """<html><body>
<p>2.4.6 CIL receipts retained: £0.200m</p>
<p>3.1.1 Section 106 receipts in £m, rounded</p>
<table><tr><td>Infrastructure Type</td><td>2024/25 £m</td><td>2025/26 £m</td></tr>
<tr><td>Highways</td><td>1.509</td><td>0.037</td></tr>
<tr><td>Total</td><td>0.763</td><td>1.509</td></tr></table>
<p>3.3.1 Section 106 expenditure in £m, rounded</p>
<table><tr><td>Infrastructure Type</td><td>2024/25 £m</td><td>2025/26 £m</td></tr>
<tr><td>Total</td><td>1.509</td><td>0.603</td></tr></table>
</body></html>"""


def test_rounded_values_are_accepted_only_from_the_cited_section_and_row() -> None:
    check = _html_section_proves_rounded_millions
    assert check(HTML, "Section 2.4.6", "CIL receipts retained: £0.200m", 200_000, "2025/26")
    assert check(HTML, "Section 3.1.1", "Total", 1_509_000, "2025/26")
    assert check(HTML, "Section 3.3.1", "Total", 603_000, "2025/26")
    assert not check(HTML, "Section 3.1.1", "Highways", 1_509_000, "2025/26")
    assert not check(HTML, "Section 3.3.1", "Total", 1_509_000, "2025/26")
    assert not check(HTML, "Section 3.1.2", "Total", 1_509_000, "2025/26")
    assert not check(HTML, "Section 3.1.1", "Total", 1_509_000, "2026/27")
    assert not check("<p>2.4.6 Total was unrelated; a separate amount was £0.200m</p>",
                     "Section 2.4.6", "Total", 200_000, "2025/26")
    assert not check(HTML.replace("2025/26 £m", "2025/26 £"), "Section 3.1.1", "Total", 1_509_000, "2025/26")


@pytest.mark.parametrize("suffix", ["<p>3.1.1 repeated section</p>", ""])
def test_duplicate_sections_and_rows_are_rejected(suffix: str) -> None:
    body = HTML + suffix if suffix else HTML.replace("</table>", "<tr><td>Total</td><td>0.1</td><td>1.509</td></tr></table>", 1)
    assert not _html_section_proves_rounded_millions(body, "Section 3.1.1", "Total", 1_509_000, "2025/26")
