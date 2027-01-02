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


def _expected_amount_for_page(page: str) -> float | None:
    return {"27": 12796.34, "28": 4762.67}.get(page)


def is_cited_city_s106_spend(lpa_code: str, pot: dict[str, Any]) -> bool:
    """Identify the exact source-backed rows in an indexed search result."""
    cit = pot.get("citation") or {}
    page = str(cit.get("page_number") or "")
    expected = _expected_amount_for_page(page)
    return (
        lpa_code == "E09000001"
        and pot.get("funding_stream") == "S106"
        and pot.get("status") == "spent_in_year"
        and pot.get("category") == "healthy_streets_public_realm"
        and pot.get("site_address") == "Moorgate"
        and pot.get("planning_ref") is None
        and pot.get("postcode") is None
        and pot.get("ward") is None
        and pot.get("lat") is None
        and pot.get("lon") is None
        and pot.get("description") == DESCRIPTION
        and cit.get("source_url") == SOURCE
        and cit.get("table_ref") == TABLE
        and cit.get("verbatim_row_label") == LABEL
        and expected is not None
        and pot.get("amount_gbp") == expected
    )


def city_s106_indexed_exception_key(lpa_code: str, hit: dict[str, Any]) -> tuple[str, float] | None:
    """Verify full provenance on an indexed search result before returning its unique key."""
    if not (
        is_cited_city_s106_spend(lpa_code, hit)
        and hit.get("source_table_type") == "in_year_spend"
        and hit.get("source_doc_sha256") == SHA256
    ):
        return None
    page = str((hit.get("citation") or {}).get("page_number") or "")
    amount = _expected_amount_for_page(page)
    return (page, amount) if amount is not None else None


def city_s106_exception_key(lpa_code: str, documents: list[dict[str, Any]], pot: dict[str, Any]) -> tuple[str, float] | None:
    """Return a unique (page, amount) key when a pot matches the pinned exception."""
    if not is_verified_city_s106_spend(lpa_code, documents, pot):
        return None
    page = str((pot.get("citation") or {}).get("page_number") or "")
    amount = _expected_amount_for_page(page)
    return (page, amount) if amount is not None else None


def is_verified_city_s106_spend(lpa_code: str, documents: list[dict[str, Any]], pot: dict[str, Any]) -> bool:
    """Also require the pinned source document and source table type at ingestion."""
    return (
        is_cited_city_s106_spend(lpa_code, pot)
        and pot.get("source_table_type") == "in_year_spend"
        and any(d.get("url") == SOURCE and d.get("sha256") == SHA256 for d in documents)
    )
