"""Identify two independently cited City S106 spend rows with Crossrail in the project name.

This is an exact source-specific exception, not an exemption for other Crossrail
projects. The normal raw audit must still verify the source hash and page text.
"""
from __future__ import annotations

from typing import Any

SOURCE = "https://www.cityoflondon.gov.uk/assets/Services-Environment/infrastructure-funding-statement-2025-26.pdf"
SHA256 = "ffecbd62a302acc13ec3a689aa7b411dc3af739f43cd58f154073a7bab274d31"
LABEL = "L5-Crossrail Moorgate Urban Integration"
TABLE = "Table 6 – Details of S106 spend in 2025-26"
DESCRIPTION = "S106 expenditure on Crossrail Moorgate urban integration; not an unspent balance."


def is_cited_city_s106_spend(lpa_code: str, pot: dict[str, Any]) -> bool:
    """Identify the exact source-backed rows in an indexed search result."""
    cit = pot.get("citation") or {}
    page = str(cit.get("page_number") or "")
    amount_by_page = {"27": 12796.34, "28": 4762.67}
    return (
        lpa_code == "E09000001"
        and pot.get("funding_stream") == "S106"
        and pot.get("status") == "spent_in_year"
        and pot.get("category") == "healthy_streets_public_realm"
        and pot.get("description") == DESCRIPTION
        and cit.get("source_url") == SOURCE
        and cit.get("table_ref") == TABLE
        and cit.get("verbatim_row_label") == LABEL
        and page in amount_by_page
        and pot.get("amount_gbp") == amount_by_page[page]
    )


def is_verified_city_s106_spend(lpa_code: str, documents: list[dict[str, Any]], pot: dict[str, Any]) -> bool:
    """Also require the pinned source document and source table type at ingestion."""
    return (
        is_cited_city_s106_spend(lpa_code, pot)
        and pot.get("source_table_type") == "in_year_spend"
        and any(d.get("url") == SOURCE and d.get("sha256") == SHA256 for d in documents)
    )
