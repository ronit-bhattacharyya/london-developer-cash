"""Unit & adversarial regression tests for Story H1 validator & Story H2 schema."""

from __future__ import annotations

import copy
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
import scripts.extract_and_validate as validator
from scripts.extract_and_validate import (
    _amount_appears_on_page,
    _citation_row_contains,
    _extract_document_pages,
    extract_docx_pages_with_table_breaks,
    validate_record,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((REPO_ROOT / "config" / "ifs_schema.json").read_text(encoding="utf-8"))


def _money(
    amount: float | None,
    basis: str = "in_year",
    label: str = "Printed row",
    page: int | str = 1,
    *,
    excl_mcil: bool | None = True,
    table_ref: str | None = "Table 1",
    is_derived: bool | None = None,
    derivation_note: str | None = None,
) -> dict[str, Any]:
    cit: dict[str, Any] = {
        "source_url": "https://example.gov.uk/ifs-2025-26.pdf",
        "page_number": page if amount is not None else None,
        "table_ref": table_ref,
        "verbatim_row_label": label if amount is not None else None,
    }
    if amount is None:
        cit["source_url"] = ""
    obj: dict[str, Any] = {
        "amount_gbp": amount,
        "reporting_basis": basis if amount is not None else "not_reported",
        "excludes_mayoral_cil": excl_mcil if amount is not None else None,
        "citation": cit,
    }
    if is_derived is not None:
        obj["is_derived"] = is_derived
    if derivation_note is not None:
        obj["derivation_note"] = derivation_note
    return obj


def _valid_base_record() -> dict[str, Any]:
    return {
        "lpa_code": "E09000099",
        "lpa_name": "Test Borough",
        "reporting_year": "2025/26",
        "compliance_status": "published_on_time",
        "publication_date": "2026-12-15",
        "source_documents": [
            {
                "url": "https://example.gov.uk/ifs-2025-26.pdf",
                "file_type": "html",
                "sha256": "0" * 64,
                "local_path": "raw/E09000099/ifs_2025_26.html",
                "doc_role": "main_ifs",
            }
        ],
        "cil_schedule_2_para_1": {
            "para_1a_demand_notices_issued": _money(1_200_000.0, "in_year", "Borough CIL demand notices"),
            "para_1b_receipts_in_year": _money(1_000_000.0, "in_year", "Total Borough CIL receipts"),
            "para_1c_prior_receipts_unallocated": _money(200_000.0, "cumulative", "Prior unallocated Borough CIL"),
            "para_1e_expenditure_in_year": _money(300_000.0, "in_year", "Total Borough CIL expenditure"),
            "para_1f_allocated_not_spent": _money(
                500_000.0,
                "in_year",
                "Borough CIL receipts, whenever collected, allocated but not spent during the reported year",
            ),
            "para_1g_iii_admin_expenses": _money(50_000.0, "in_year", "Borough CIL admin expenses (5%)"),
            "para_1l_i_retained_in_year_strategic": _money(600_000.0, "in_year", "Retained strategic CIL in-year"),
            "para_1l_ii_retained_prior_strategic": _money(400_000.0, "cumulative", "Retained strategic CIL prior years"),
            "para_1l_iii_retained_in_year_ncil": _money(150_000.0, "in_year", "Retained NCIL in-year"),
            "para_1l_iv_retained_prior_ncil": _money(100_000.0, "cumulative", "Retained NCIL prior years"),
            "mayoral_cil_excluded_gbp": 700_000.0,
            "mayoral_cil_excluded_gbp_citation": {
                "source_url": "https://example.gov.uk/ifs-2025-26.pdf",
                "page_number": 1,
                "table_ref": "Table 1",
                "verbatim_row_label": "Mayoral CIL excluded £700,000.00",
            },
            "total_unspent_borough_cil_gbp": 1_250_000.0,
            "total_unspent_borough_cil_gbp_citation": {
                "source_url": "https://example.gov.uk/ifs-2025-26.pdf",
                "page_number": 1,
                "table_ref": "Table 1",
                "verbatim_row_label": "Total unspent Borough CIL £1,250,000.00",
            },
            "ncil_open_bidding_window": null_or_str(None),
        },
        "s106_schedule_2_para_3": {
            "para_3a_secured_in_year": _money(2_000_000.0, "in_year", "Secured S106", excl_mcil=None),
            "para_3b_received_in_year": _money(900_000.0, "in_year", "Received S106", excl_mcil=None),
            "para_3c_prior_received_unallocated": _money(500_000.0, "cumulative", "Prior unallocated S106", excl_mcil=None),
            "para_3e_allocated_not_spent": _money(1_500_000.0, "in_year", "S106 allocated but unspent at year-end", excl_mcil=None),
            "para_3f_spent_in_year": _money(400_000.0, "in_year", "Spent S106", excl_mcil=None),
            "para_3i_total_retained_end_of_year": _money(2_000_000.0, "cumulative", "Total retained S106", excl_mcil=None),
        },
        "transport_and_active_travel_pots": [
            {
                "funding_stream": "S106",
                "category": "cycling_active_travel",
                "status": "allocated_unspent",
                "source_table_type": "remaining_balance",
                "amount_gbp": 250_000.0,
                "description": "Segregated cycleway along High Road.",
                "citation": {
                    "source_url": "https://example.gov.uk/ifs-2025-26.pdf",
                    "page_number": 1,
                    "table_ref": "Table 4",
                    "verbatim_row_label": "S106 High Road Segregated Cycleway allocated but not spent",
                },
            }
        ],
        "reconciliation_checks": {
            "cil_retained_sum_diff_gbp": 0.0,
            "s106_retained_sum_diff_gbp": 0.0,
            "arithmetic_passed": True,
            "needs_human_review": False,
            "flags": [],
        },
    }


def null_or_str(val: str | None) -> str | None:
    return val


def test_clean_record_and_story_h2_schema_extensions() -> None:
    rec = _valid_base_record()
    rec["cil_schedule_2_para_1"]["para_1l_ii_retained_prior_strategic"]["is_derived"] = True
    rec["cil_schedule_2_para_1"]["para_1l_ii_retained_prior_strategic"]["derivation_note"] = (
        "Derived from authority-wide cumulative totals: £1,000,000 cumulative - £600,000 cumulative = £400,000 prior-only"
    )
    rec["cil_schedule_2_para_1"]["para_1l_ii_retained_prior_strategic"]["derivation_components"] = [
        {
            "amount_gbp": 1_000_000.0,
            "reporting_basis": "cumulative",
            "cohort": "E09000099|Borough_CIL|2025/26|cumulative|authority_total",
            "funding_stream": "Borough_CIL",
            "scope": "authority_total",
            "citation": copy.deepcopy(rec["cil_schedule_2_para_1"]["para_1l_ii_retained_prior_strategic"]["citation"]),
        },
        {
            "amount_gbp": 600_000.0,
            "reporting_basis": "cumulative",
            "cohort": "E09000099|Borough_CIL|2025/26|cumulative|authority_total",
            "funding_stream": "Borough_CIL",
            "scope": "authority_total",
            "citation": copy.deepcopy(rec["cil_schedule_2_para_1"]["para_1l_ii_retained_prior_strategic"]["citation"]),
        },
    ]
    ok, errs, warns = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok is True, errs
    assert warns == []

    # Invalid source_table_type enum value must be rejected by JSON Schema
    bad = copy.deepcopy(rec)
    bad["transport_and_active_travel_pots"][0]["source_table_type"] = "made_up_table_type"
    ok_bad, errs_bad, _ = validate_record(bad, SCHEMA, audit_strict=True)
    assert ok_bad is False
    assert any("Schema error" in e for e in errs_bad)


@pytest.mark.parametrize("lpa_code", ["E09000006", "E09000016"])
def test_withheld_balance_records_mark_arithmetic_as_untestable(lpa_code: str) -> None:
    record = json.loads((REPO_ROOT / "parsed" / f"{lpa_code}.json").read_text(encoding="utf-8"))
    assert record["reconciliation_checks"]["arithmetic_passed"] is None
    assert any("ARITHMETIC_NOT_FULLY_TESTABLE" in flag for flag in record["reconciliation_checks"]["flags"])
    assert validator.jsonschema.Draft202012Validator(SCHEMA).is_valid(record)


def test_records_with_unreported_retained_components_do_not_claim_an_arithmetic_pass() -> None:
    for path in (REPO_ROOT / "parsed").glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        checks = record.get("reconciliation_checks") or {}
        if checks.get("cil_retained_sum_diff_gbp") is None or checks.get("s106_retained_sum_diff_gbp") is None:
            assert checks.get("arithmetic_passed") is not True, path.name


def test_validator_rejects_arithmetic_pass_with_an_unreported_retained_sum() -> None:
    record = _valid_base_record()
    record["reconciliation_checks"]["s106_retained_sum_diff_gbp"] = None
    ok, errors, _ = validate_record(record, SCHEMA, audit_strict=True)
    assert ok is False
    assert any("arithmetic_passed cannot be true" in error for error in errors)


def test_h1_1_catches_issue_34_mcil_4pct_admin_coincidence_and_reg61_cap() -> None:
    """#34 / #129 / #84: Barking & Dagenham 5% BCIL + 4% MCIL admin fee leak."""
    rec = _valid_base_record()
    rec["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["amount_gbp"] = 1_040_978.03
    rec["cil_schedule_2_para_1"]["mayoral_cil_excluded_gbp"] = 730_630.68
    rec["cil_schedule_2_para_1"]["para_1g_iii_admin_expenses"]["amount_gbp"] = 81_274.14
    rec["cil_schedule_2_para_1"]["para_1g_iii_admin_expenses"]["excludes_mayoral_cil"] = True

    # MCIL contamination and a statutory admin cap breach must fail the normal CI gate.
    ok_default, errs_default, warns_default = validate_record(rec, SCHEMA, audit_strict=False)
    assert ok_default is False
    assert any("5% BCIL + 4% MCIL" in e for e in errs_default)
    assert any("exceeds Reg 61 5% cap" in e for e in errs_default)

    ok_strict, errs_strict, _ = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok_strict is False
    assert any("5% BCIL + 4% MCIL" in e for e in errs_strict)


def test_h1_2_strict_requires_field_level_citations_for_headline_amounts() -> None:
    rec = _valid_base_record()
    rec["cil_schedule_2_para_1"].pop("total_unspent_borough_cil_gbp_citation")
    ok, errors, _ = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok is False
    assert any("total_unspent_borough_cil_gbp" in error and "field-level citation" in error for error in errors)

    ok_default, default_errors, _ = validate_record(rec, SCHEMA, audit_strict=False)
    assert ok_default is False
    assert any("field-level citation" in error for error in default_errors)


def test_h1_2_raw_amount_boundaries_and_same_row_label_matching() -> None:
    assert _amount_appears_on_page(1500.0, "North Battersea — Wandsworth Bridge Cycleways £1,500.00")
    assert not _amount_appears_on_page(1500.0, "North Battersea — Wandsworth Bridge Cycleways £11,500.00")
    assert not _amount_appears_on_page(1500.0, "North Battersea — Wandsworth Bridge Cycleways £1,500.01")
    assert not _amount_appears_on_page(1500.0, "North Battersea — Wandsworth Bridge Cycleways -£1,500.00")
    assert not _amount_appears_on_page(2025.0, "Total CIL receipts £2,025/26")
    assert not _amount_appears_on_page(2025.0, "CIL receipts for 2025 were £6,000.00")
    assert not _amount_appears_on_page(5.0, "Admin expenses 5%")
    assert not _amount_appears_on_page(5.0, "Admin expenses 5.00 %")
    assert _amount_appears_on_page(1500.0, "Headline balance £1,500.00.")
    assert not _amount_appears_on_page(1500.0, "Total (£1,500.00)")
    assert _amount_appears_on_page(-1500.0, "North Battersea — Wandsworth Bridge Cycleways -£1,500.00")
    assert not _amount_appears_on_page(1_500_100.0, "Total £1.5m")
    assert not _amount_appears_on_page(1.5, "Total £1.5m")
    assert _amount_appears_on_page(1_500_000.0, "Total £1.5m")
    assert _amount_appears_on_page(1_500_000.0, "Total £1.5 m")
    assert not _amount_appears_on_page(1.5, "Total £1.5 m")
    assert not _amount_appears_on_page(1_500_000.0, "Total -£1.5m")
    assert _amount_appears_on_page(-1_500_000.0, "Total -£1.5m")
    assert not _amount_appears_on_page(500.0, "Total £11 500.00")

    for non_zero_evidence in ("n/a", "no", "no contribution", "—", "-", "not available"):
        assert not _amount_appears_on_page(0.0, non_zero_evidence)
    assert _amount_appears_on_page(0.0, "Balance £0.00")
    assert _amount_appears_on_page(0.0, "Nil")

    assert _citation_row_contains("Cycleways", 1500.0, "North Battersea — Wandsworth Bridge Cycleways £1,500.00")
    assert not _citation_row_contains(
        "Cycleways",
        1500.0,
        "North Battersea — Wandsworth Bridge Cycleways\nStatus: allocated\nOther unrelated row £1,500.00",
    )
    assert not _citation_row_contains(
        "North Battersea Cycleways",
        1500.0,
        "<tr><td>North Battersea Cycleways</td></tr>\n<tr><td>Other project</td><td>£1,500.00</td></tr>",
    )
    assert not _citation_row_contains("Previous years total", 1500.0, "Current years total £1,500.00")
    assert not _citation_row_contains("CIL spent in year", 1500.0, "CIL spent in prior year £1,500.00")
    assert not _citation_row_contains("Borough CIL retained", 1500.0, "Mayoral CIL retained £1,500.00")
    assert not _citation_row_contains("CIL retained", 1500.0, "Mayoral CIL retained\t£1,500.00")
    assert not _citation_row_contains(
        "Total CIL receipts",
        20.0,
        "Total CIL receipts £100.00; administration £20.00",
    )
    assert not _citation_row_contains(
        "CIL retained",
        1500.0,
        "Funding stream\tBorough CIL\tMayoral pass-through\n"
        "Reporting basis\tCurrent year\tCurrent year TfL pass-through\n"
        "Published table\tTable 1\tTable 2\n"
        "Printed page\t6\t6\n"
        "Data source\tCouncil\tTfL\n"
        "CIL retained\t£100.00\t£1,500.00",
        reporting_basis="in_year",
    )
    assert not _citation_row_contains(
        "Borough CIL retained",
        1500.0,
        "Mayoral CIL retained £1,500.00",
        expected_funding_stream="Local_CIL",
    )
    assert not _citation_row_contains(
        "Borough CIL retained",
        1500.0,
        "Crossrail CIL retained £1,500.00",
        expected_funding_stream="Local_CIL",
    )
    assert _citation_row_contains(
        "Borough CIL retained",
        1500.0,
        "London Borough CIL retained £1,500.00",
        expected_funding_stream="Borough_CIL",
    )
    assert _citation_row_contains(
        "Section 278 cycleway contribution",
        1500.0,
        "Section 278 cycleway contribution £1,500.00",
        expected_funding_stream="S278",
    )
    assert not _citation_row_contains(
        "Section 278 cycleway contribution",
        1500.0,
        "Section 106 cycleway contribution £1,500.00",
        expected_funding_stream="S278",
    )
    long_header = "__TABLE_BOUNDARY__\nFunding stream\tMCIL2\n" + "\t\n" * 13 + "CIL retained\t£1,500.00"
    assert not _citation_row_contains(
        "Borough CIL retained",
        1500.0,
        long_header,
        expected_funding_stream="Local_CIL",
    )
    assert not _citation_row_contains(
        "Borough CIL retained",
        1500.0,
        "Funding stream\tIn-year cumulative total\nBorough CIL\t£1,500.00",
        reporting_basis="in_year",
    )
    bromley_spend_text = (
        "The total amount of money from planning obligations spent during the reported year was £7,732,470. "
        "Of this amount £0 was spent by a third party on behalf of London Borough of Bromley CIL. "
        "However, £7,732,470 includes £330,422.53 which was collected by Bromley for TfL and this amount was transferred to TfL."
    )
    headline_spend_label = "The total amount of money from planning obligations spent during the reported year was £7,732,470."
    assert _citation_row_contains(headline_spend_label, 7_732_470.0, bromley_spend_text)
    assert not _citation_row_contains(headline_spend_label, 330_422.53, bromley_spend_text)
    assert not _citation_row_contains(bromley_spend_text, 330_422.53, bromley_spend_text)
    prior_receipts_allocated_in_year = (
        "CIL receipts collected prior to 2025/26, which have been allocated in 2025/26 — "
        "Total: £20,725,623.53"
    )
    assert _citation_row_contains(
        prior_receipts_allocated_in_year,
        20_725_623.53,
        prior_receipts_allocated_in_year,
        reporting_basis="in_year",
    )
    assert not _citation_row_contains(
        "CIL retained",
        1500.0,
        "Funding stream\tIn-year Borough CIL\tIn-year MCIL2\nCIL retained\t£100.00\t£1,500.00",
        reporting_basis="in_year",
    )
    assert not _citation_row_contains(
        "CIL retained", 1500.0, "Funding stream\tMCIL2\nCIL retained\t£1,500.00", reporting_basis="in_year"
    )
    table_rows = "Funding stream\tCurrent year\tPrior years\nBorough CIL\t£1,500.00\t£500.00"
    assert _citation_row_contains("Borough CIL", 1500.0, table_rows, reporting_basis="in_year")
    assert not _citation_row_contains("Borough CIL", 500.0, table_rows, reporting_basis="in_year")
    assert _citation_row_contains("Borough CIL", 500.0, table_rows, reporting_basis="cumulative")
    assert not _citation_row_contains(
        "Borough CIL", 500.0, "Funding stream\tValue 1\tValue 2\nBorough CIL\t1500\t500", reporting_basis="in_year"
    )
    assert not _citation_row_contains(
        "Borough CIL", 1500.0, "Funding stream\tCumulative\nBorough CIL\t£1,500.00", reporting_basis="in_year"
    )
    assert not _citation_row_contains(
        "Borough CIL", 1500.0, "Funding stream\tCurrent year\nOther\t£100.00\n__TABLE_BOUNDARY__\nBorough CIL\t£1,500.00", reporting_basis="in_year"
    )
    assert _citation_row_contains("Wandsworth Bridge Cycleways", 1500.0, "Wandsworth Bridge Cycleways\n£1,500.00", allow_pdf_wrap=True)
    assert not _citation_row_contains("Wandsworth Bridge Cycleways", 1500.0, "Wandsworth Bridge Cycleways\n£1,500.00")
    assert _citation_row_contains("Wandsworth Bridge Cycleways", 1500.0, "Wandsworth Bridge\nCycleways\n£1,500.00", allow_pdf_wrap=True)
    assert not _citation_row_contains(
        "Wandsworth Bridge Cycleways", 1500.0, "Wandsworth Bridge Cycleways\n£700.00\n£1,500.00", allow_pdf_wrap=True
    )
    assert not _citation_row_contains(
        "Wandsworth Bridge Cycleways", 1500.0, "Wandsworth Bridge Cycleways\n£700.00\t£1,500.00", allow_pdf_wrap=True
    )
    assert not _citation_row_contains(
        "Wandsworth Bridge Cycleways", 1500.0, "Current year cumulative\nWandsworth Bridge Cycleways\n£1,500.00", allow_pdf_wrap=True, reporting_basis="in_year"
    )
    assert not _citation_row_contains(
        "Wandsworth Bridge Cycleways",
        1500.0,
        "Wandsworth Bridge Cycleways\nBattersea Footbridge\n£1,500.00",
        allow_pdf_wrap=True,
    )
    assert not _citation_row_contains(
        "Borough CIL retained", 1500.0, "Other project balance\n£1,500.00\nBorough CIL retained", allow_pdf_wrap=True
    )


def test_html_extraction_keeps_prose_when_tables_are_present(tmp_path: Path) -> None:
    html_file = tmp_path / "source.html"
    html_file.write_text(
        "<p>Headline balance <strong>£1,500.00</strong></p>"
        "<table><tr><td>Table row</td><td>£2,500.00</td></tr></table>"
        "<div>Borough CIL retained</div><div>Mayoral payment £3,500.00</div>",
        encoding="utf-8",
    )
    extracted = _extract_document_pages(html_file, "html")["all"]
    assert "Headline balance £1,500.00" in " ".join(extracted.split())
    assert "Table row £2,500.00" in " ".join(extracted.split())
    assert "Borough CIL retained Mayoral payment £3,500.00" in " ".join(extracted.split())
    assert not _citation_row_contains("CIL retained", 3500.0, extracted)
    container_file = tmp_path / "container-prose.html"
    container_file.write_text(
        "<div>Container headline <strong>balance £4,500.00</strong><table>"
        "<tr><td>Nested table</td><td>£5,500.00</td></tr></table></div>",
        encoding="utf-8",
    )
    container_text = _extract_document_pages(container_file, "html")["all"]
    assert "Container headline balance £4,500.00" in " ".join(container_text.split())
    assert _citation_row_contains("Container headline balance", 4500.0, container_text)
    multi_table_file = tmp_path / "multiple-tables.html"
    multi_table_file.write_text(
        "<table><tr><th>Funding stream</th><th>Current year</th></tr><tr><td>Other</td><td>£100.00</td></tr></table>"
        "<table><tr><td>Borough CIL</td><td>£1,500.00</td></tr></table>",
        encoding="utf-8",
    )
    multi_table_text = _extract_document_pages(multi_table_file, "html")["all"]
    assert not _citation_row_contains("Borough CIL", 1500.0, multi_table_text, reporting_basis="in_year")

    spanning_header_file = tmp_path / "spanning-header.html"
    spanning_header_file.write_text(
        "<table>"
        "<tr><th rowspan='2'>Funding</th><th colspan='2'>MCIL2</th><th colspan='2'>Borough CIL</th></tr>"
        "<tr><th>Current year</th><th>Prior years</th><th>Current year</th><th>Prior years</th></tr>"
        "<tr><td>CIL</td><td>£100.00</td><td>£50.00</td><td>£200.00</td><td>£30.00</td></tr>"
        "</table>",
        encoding="utf-8",
    )
    spanning_header_text = _extract_document_pages(spanning_header_file, "html")["all"]
    assert not _citation_row_contains(
        "CIL", 100.0, spanning_header_text, reporting_basis="in_year", expected_funding_stream="Local_CIL"
    )
    assert _citation_row_contains(
        "CIL", 200.0, spanning_header_text, reporting_basis="in_year", expected_funding_stream="Borough_CIL"
    )


def test_raw_citation_binds_measure_status_and_competing_amounts_to_selected_amount() -> None:
    assert not _citation_row_contains(
        "S106 receipts",
        20.0,
        "S106 receipts £100.00; administration (GBP) 20.00",
        expected_funding_stream="S106",
    )
    assert not _citation_row_contains(
        "S106 allocation",
        100.0,
        "S106 allocation\t£100.00\tFully spent\tRemaining balance nil",
        expected_funding_stream="S106",
        expected_status="allocated_unspent",
    )
    assert not _citation_row_contains(
        "Total Borough CIL allocation",
        100.0,
        "Total Borough CIL allocation £100.00; fully spent, remaining balance nil",
        expected_funding_stream="Borough_CIL",
        expected_measure="unspent_balance",
    )


def test_html_header_detection_ignores_percentages_and_prefers_selected_stream_header(tmp_path: Path) -> None:
    html_file = tmp_path / "percentage-header.html"
    html_file.write_text(
        "<table><tr><th>Funding</th><th>Mayoral CIL (4.00% admin)</th><th>Borough CIL</th></tr>"
        "<tr><td>CIL</td><td>£100.00</td><td>£200.00</td></tr></table>",
        encoding="utf-8",
    )
    table_text = _extract_document_pages(html_file, "html")["all"]
    assert not _citation_row_contains("CIL", 100.0, table_text, expected_funding_stream="Borough_CIL")
    assert _citation_row_contains("CIL", 200.0, table_text, expected_funding_stream="Borough_CIL")

    caption = (
        "Borough CIL and S106 allocations\n"
        "Funding\tS106 Current year\tBorough CIL Current year\n"
        "CIL\t£100.00\t£200.00\n__TABLE_BOUNDARY__\n"
    )
    assert not _citation_row_contains(
        "CIL", 100.0, caption, reporting_basis="in_year", expected_funding_stream="Local_CIL"
    )
    assert _citation_row_contains(
        "CIL", 200.0, caption, reporting_basis="in_year", expected_funding_stream="Local_CIL"
    )


def test_raw_citation_funding_and_status_evidence_stays_row_and_page_local() -> None:
    page_boundary = "__PAGE_CONTEXT_BOUNDARY__"
    assert not _citation_row_contains(
        "Total expenditure",
        1500.0,
        f"Total expenditure £1,500.00\n{page_boundary}\nSection 106 contributions",
        expected_funding_stream="S106",
    )
    assert not _citation_row_contains(
        "Total expenditure",
        1500.0,
        f"Funding stream\tSection 106\n{page_boundary}\nTotal expenditure\t£1,500.00",
        expected_funding_stream="S106",
    )
    assert not _citation_row_contains(
        "Grand Union Canal Bridge",
        500.0,
        "Grand Union Canal Bridge\t£500.00",
        expected_status="allocated_unspent",
    )
    assert _citation_row_contains(
        "Grand Union Canal Bridge",
        500.0,
        "Grand Union Canal Bridge\tAllocated but not spent\t£500.00",
        expected_status="allocated_unspent",
    )
    assert not _citation_row_contains(
        "Grand Union Canal Bridge",
        500.0,
        "Grand Union Canal Bridge\tUnspent balance\t£500.00",
        expected_status="spent_in_year",
    )
    assert _citation_row_contains(
        "Grand Union Canal Bridge",
        500.0,
        "Grand Union Canal Bridge\tExpenditure in 2025/26\t£500.00",
        expected_status="spent_in_year",
    )


def test_brent_allocated_not_spent_composite_is_withheld() -> None:
    record = json.loads((REPO_ROOT / "parsed" / "E09000005.json").read_text(encoding="utf-8"))
    field = record["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]
    assert field["amount_gbp"] is None
    assert field["reporting_basis"] == "not_reported"
    assert any("CIL_PARA_1F_WITHHELD" in flag for flag in record["reconciliation_checks"]["flags"])


def test_raw_row_match_does_not_join_cited_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw_file = tmp_path / "source.html"
    raw_file.write_text("verified fixture", encoding="utf-8")
    rec = _valid_base_record()
    rec["source_documents"][0]["local_path"] = "source.html"
    rec["source_documents"][0]["sha256"] = hashlib.sha256(raw_file.read_bytes()).hexdigest()
    rec["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["citation"]["page_number"] = "1-2"

    monkeypatch.setattr(validator, "_extract_document_pages", lambda *_: {1: "Total Borough CIL receipts", 2: "£1,000,000.00"})
    _, errors, _ = validate_record(rec, SCHEMA, audit_strict=True, raw_dir=tmp_path)
    assert any("cil.para_1b_receipts_in_year" in error and "not found together" in error for error in errors)

    monkeypatch.setattr(validator, "_extract_document_pages", lambda *_: {1: "Total Borough CIL receipts £1,000,000.00", 2: ""})
    _, errors, _ = validate_record(rec, SCHEMA, audit_strict=True, raw_dir=tmp_path)
    assert not any("cil.para_1b_receipts_in_year" in error and "not found together" in error for error in errors)

    derived = copy.deepcopy(rec["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"])
    derived.update({
        "is_derived": True,
        "reporting_basis": "in_year",
        "derivation_note": "Derived from authority-wide Borough CIL allocation and expenditure for 2025/26: £1,000,000.00 - £500,000.00 = £500,000.00",
    })
    derived["citation"]["verbatim_row_label"] = "Derived from separately cited authority-wide Borough CIL totals"
    derived["derivation_components"] = [
        {
            "amount_gbp": 1_000_000.0,
            "reporting_basis": "in_year",
            "cohort": "E09000099|Borough_CIL|2025/26|in_year|authority_total",
            "funding_stream": "Borough_CIL",
            "scope": "authority_total",
            "citation": {"source_url": "https://example.gov.uk/ifs-2025-26.pdf", "page_number": 1, "verbatim_row_label": "Total Borough CIL allocated during the reported year"},
        },
        {
            "amount_gbp": 500_000.0,
            "reporting_basis": "in_year",
            "cohort": "E09000099|Borough_CIL|2025/26|in_year|authority_total",
            "funding_stream": "Borough_CIL",
            "scope": "authority_total",
            "citation": {"source_url": "https://example.gov.uk/ifs-2025-26.pdf", "page_number": 2, "verbatim_row_label": "Total Borough CIL expenditure against reported-year allocations"},
        },
    ]
    derived["citation"]["page_number"] = "1-2"
    monkeypatch.setattr(
        validator,
        "_extract_document_pages",
        lambda *_: {1: derived["citation"]["verbatim_row_label"], 2: "£1,000,000.00 - £500,000.00"},
    )
    split_page_record = {**rec, "cil_schedule_2_para_1": {**rec["cil_schedule_2_para_1"], "para_1f_allocated_not_spent": derived}}
    _, errors, _ = validate_record(split_page_record, SCHEMA, audit_strict=True, raw_dir=tmp_path)
    assert any("derivation component" in error and "own cited row label" in error for error in errors)

    bad_first_operand = copy.deepcopy(derived)
    bad_first_operand["derivation_components"][0]["citation"]["verbatim_row_label"] = (
        "Total Borough CIL allocated but not spent during the reported year"
    )
    monkeypatch.setattr(
        validator,
        "_extract_document_pages",
        lambda *_: {
            1: "Total Borough CIL allocated but not spent during the reported year £1,000,000.00",
            2: "Total Borough CIL expenditure against reported-year allocations £500,000.00",
        },
    )
    bad_first_record = {
        **rec,
        "cil_schedule_2_para_1": {**rec["cil_schedule_2_para_1"], "para_1f_allocated_not_spent": bad_first_operand},
    }
    _, errors, _ = validate_record(bad_first_record, SCHEMA, audit_strict=True, raw_dir=tmp_path)
    assert any("first operand must cite gross authority-wide" in error for error in errors)


@pytest.mark.parametrize(
    "mutator,expected_substring",
    [
        # #78: OPDC ringfenced unspent admin > expenditure
        (
            lambda r: (
                r["cil_schedule_2_para_1"]["para_1e_expenditure_in_year"].update({"amount_gbp": 0.0}),
                r["cil_schedule_2_para_1"]["para_1g_iii_admin_expenses"].update({"amount_gbp": 3_075.17}),
            ),
            "exceeds cil.para_1e_expenditure_in_year",
        ),
        # #77: Croydon in-year retained (1l_i + 1l_iii) > 1b + 1000
        (
            lambda r: (
                r["cil_schedule_2_para_1"]["para_1b_receipts_in_year"].update({"amount_gbp": 3_706_696.73}),
                r["cil_schedule_2_para_1"]["para_1l_i_retained_in_year_strategic"].update({"amount_gbp": 3_191_111.08}),
                r["cil_schedule_2_para_1"]["para_1l_iii_retained_in_year_ncil"].update({"amount_gbp": 1_576_630.00}),
                r["cil_schedule_2_para_1"].update({"total_unspent_borough_cil_gbp": 5_267_741.08}),
            ),
            "In-year retained CIL",
        ),
        # #84: Partial 1(l) sum > total_unspent + 1000 (when 1l_ii is null)
        (
            lambda r: (
                r["cil_schedule_2_para_1"].update({"para_1l_ii_retained_prior_strategic": _money(None)}),
                r["cil_schedule_2_para_1"].update({"total_unspent_borough_cil_gbp": 500_000.0}),
            ),
            "Partial para_1l sum",
        ),
        # Circular 3(i) == 3(e) while 3(c) is null without flag
        (
            lambda r: (
                r["s106_schedule_2_para_3"].update({"para_3c_prior_received_unallocated": _money(None, excl_mcil=None)}),
                r["s106_schedule_2_para_3"]["para_3e_allocated_not_spent"].update({"amount_gbp": 13_895_680.69}),
                r["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"].update({"amount_gbp": 13_895_680.69}),
            ),
            "Circular S106 para_3i == para_3e",
        ),
        # excludes_mayoral_cil == false without explicit flag
        (
            lambda r: r["cil_schedule_2_para_1"]["para_1a_demand_notices_issued"].update({"excludes_mayoral_cil": False}),
            "excludes_mayoral_cil=false",
        ),
    ],
)
def test_h1_1_statutory_invariants(mutator: Any, expected_substring: str) -> None:
    rec = _valid_base_record()
    mutator(rec)
    ok, errs, _ = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok is False
    assert any(expected_substring in e for e in errs), errs


def test_h1_2_raw_dir_catches_fabricated_hackney_35_sha_mismatch_and_docx_table_breaks(tmp_path: Path) -> None:
    """#35 / #130: --raw-dir verifies SHA-256, verbatim amount presence, editorial brackets & DOCX <w:tbl> breaks."""
    raw_dir = tmp_path / "raw"
    lpa_raw = raw_dir / "E09000099"
    lpa_raw.mkdir(parents=True)

    html_content = (
        "<html><body><p>Community Infrastructure Levy Matters</p>"
        "<p>Borough CIL demand notices £1,200,000.00</p><p>Total Borough CIL receipts £1,000,000.00</p>"
        "<p>Prior unallocated Borough CIL £200,000.00</p><p>Mayoral CIL excluded £700,000.00</p>"
        "<p>Total unspent Borough CIL £1,250,000.00</p><p>Total Borough CIL expenditure £300,000.00</p>"
        "<p>Borough CIL receipts whenever collected allocated but not spent during the reported year £500,000.00</p>"
        "<p>Printed components £1,000,000.00 - £500,000.00 = £500,000.00</p>"
        "<p>Total Borough CIL allocated during the reported year £1,000,000.00</p>"
        "<p>Total Borough CIL receipts during the reported year £1,000,000.00</p>"
        "<p>Total Borough CIL expenditure against reported-year allocations £500,000.00</p>"
        "<p>Borough CIL admin expenses (5%) £50,000.00</p><p>Retained strategic CIL in-year £600,000.00</p>"
        "<p>Retained strategic CIL prior years £400,000.00</p><p>London Neighbourhood CIL retained in-year £150,000.00</p>"
        "<p>Retained NCIL prior years £100,000.00</p><p>Secured S106 £2,000,000.00</p>"
        "<p>Received S106 £900,000.00</p><p>Prior unallocated S106 £500,000.00</p>"
        "<p>S106 allocated but unspent at year-end £1,500,000.00</p><p>Spent S106 £400,000.00</p>"
        "<p>Total retained S106 £2,000,000.00</p><p>S106 retained balances</p>"
        "<p>S106 High Road Segregated Cycleway allocated but not spent £250,000.00</p>"
        "</body></html>"
    )
    html_file = lpa_raw / "ifs_2025_26.html"
    html_file.write_text(html_content, encoding="utf-8")
    sha = hashlib.sha256(html_file.read_bytes()).hexdigest()

    rec = _valid_base_record()
    rec["cil_schedule_2_para_1"]["para_1l_iii_retained_in_year_ncil"]["citation"]["verbatim_row_label"] = (
        "London Neighbourhood CIL retained in-year"
    )
    rec["source_documents"][0]["sha256"] = sha
    manifest = {"E09000099": {"sha256": sha, "local_path": "raw/E09000099/ifs_2025_26.html"}}

    ok_clean, errs_clean, _ = validate_record(rec, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_clean is True, errs_clean

    # 1. Unprinted/fabricated figure like Hackney's 3,670,085.96 (#35) fails unless is_derived=True
    fab = copy.deepcopy(rec)
    fab["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["amount_gbp"] = 3_670_085.96
    ok_fab, errs_fab, _ = validate_record(fab, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_fab is False
    assert any("3,670,085.96" in e and "not found together" in e for e in errs_fab)

    # A derived amount must not bypass raw verification with a note lacking arithmetic.
    fab["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["is_derived"] = True
    fab["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_note"] = "Derived from Table 2 allocations minus spend"
    ok_der, errs_der, _ = validate_record(fab, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_der is False
    assert any("explicit, valid arithmetic formula" in e for e in errs_der)

    # A valid, printed-component formula succeeds only when it matches the reported amount.
    derived = copy.deepcopy(rec)
    derived["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["is_derived"] = True
    derived["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_note"] = (
        "Derived from authority-wide Borough CIL allocation and expenditure for 2025/26: £1,000,000.00 - £500,000.00 = £500,000.00"
    )
    derived["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["reporting_basis"] = "in_year"
    derived["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["citation"]["verbatim_row_label"] = (
        "Derived from separately cited authority-wide Borough CIL totals"
    )
    derived["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_components"] = [
        {
            "amount_gbp": 1_000_000.0,
            "reporting_basis": "in_year",
            "cohort": "E09000099|Borough_CIL|2025/26|in_year|authority_total",
            "funding_stream": "Borough_CIL",
            "scope": "authority_total",
            "citation": {
                "source_url": rec["source_documents"][0]["url"],
                "page_number": 1,
                "verbatim_row_label": "Total Borough CIL allocated during the reported year",
            },
        },
        {
            "amount_gbp": 500_000.0,
            "reporting_basis": "in_year",
            "cohort": "E09000099|Borough_CIL|2025/26|in_year|authority_total",
            "funding_stream": "Borough_CIL",
            "scope": "authority_total",
            "citation": {
                "source_url": rec["source_documents"][0]["url"],
                "page_number": 1,
                "verbatim_row_label": "Total Borough CIL expenditure against reported-year allocations",
            },
        },
    ]
    ok_formula, errs_formula, _ = validate_record(derived, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_formula is True, errs_formula

    valid_derived = copy.deepcopy(derived)
    wrong_measure = copy.deepcopy(valid_derived)
    wrong_measure["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_components"][0]["citation"]["verbatim_row_label"] = (
        "Total Borough CIL receipts during the reported year"
    )
    ok_wrong_measure, errs_wrong_measure, _ = validate_record(
        wrong_measure, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest
    )
    assert ok_wrong_measure is False
    assert any("first operand must cite gross authority-wide Borough CIL allocations" in error for error in errs_wrong_measure)

    bad_project = copy.deepcopy(valid_derived)
    bad_project["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_components"][0]["citation"]["verbatim_row_label"] = (
        "Total Borough CIL expenditure for highways"
    )
    ok_project_scope, errs_project_scope, _ = validate_record(
        bad_project, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest
    )
    assert ok_project_scope is False
    assert any("authority-wide aggregate" in error for error in errs_project_scope)

    bad_year = copy.deepcopy(valid_derived)
    bad_year["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_components"][1]["cohort"] = (
        "E09000099|Borough_CIL|2024/25|in_year|authority_total"
    )
    ok_year, errs_year, _ = validate_record(bad_year, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_year is False
    assert any("cohort must match this authority, fund, period" in error for error in errs_year)

    bad_unspent_operand = copy.deepcopy(valid_derived)
    bad_unspent_operand["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_components"][1]["citation"]["verbatim_row_label"] = (
        "Total Borough CIL expenditure not spent during the year"
    )
    ok_unspent_operand, errs_unspent_operand, _ = validate_record(
        bad_unspent_operand, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest
    )
    assert ok_unspent_operand is False
    assert any("not an unspent balance" in error for error in errs_unspent_operand)

    bad_cohort = copy.deepcopy(valid_derived)
    bad_cohort["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["derivation_components"][1]["cohort"] = "E09000099|Borough_CIL|2025/26|cumulative|authority_total"
    ok_cohort, errs_cohort, _ = validate_record(bad_cohort, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_cohort is False
    assert any("authority, fund, period, and authority-wide total scope" in error for error in errs_cohort)

    formula_mismatch = copy.deepcopy(valid_derived)
    formula_mismatch["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["amount_gbp"] = 500_000.01
    ok_formula_mismatch, errs_formula_mismatch, _ = validate_record(
        formula_mismatch, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest
    )
    assert ok_formula_mismatch is False
    assert any("derivation_note result" in error and "does not match amount_gbp" in error for error in errs_formula_mismatch)

    # 2. Editorial brackets [...] inside verbatim_row_label are rejected
    ed = copy.deepcopy(rec)
    ed["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"]["citation"]["verbatim_row_label"] = (
        "Total retained S106 [NOTE: printed £0.00]"
    )
    ok_ed, errs_ed, _ = validate_record(ed, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_ed is False
    assert any("editorial commentary" in e for e in errs_ed)

    # 3. SHA-256 mismatch against manifest.json is caught
    bad_manifest = {"E09000099": {"sha256": "f" * 64, "local_path": "raw/E09000099/ifs_2025_26.html"}}
    ok_sha, errs_sha, _ = validate_record(rec, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=bad_manifest)
    assert ok_sha is False
    assert any("SHA-256 mismatch vs raw/manifest.json" in e for e in errs_sha)

    # Citation URLs must resolve to their own verified document, without a fallback.
    wrong_url = copy.deepcopy(rec)
    wrong_url["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["citation"]["source_url"] = (
        "https://example.gov.uk/other-document.pdf"
    )
    ok_url, errs_url, _ = validate_record(wrong_url, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_url is False
    assert any("source_url does not match a verified source document" in error for error in errs_url)

    # 4. Absolute and parent-traversal paths cannot escape the configured raw tree.
    escaped = copy.deepcopy(rec)
    escaped["source_documents"][0]["local_path"] = str(tmp_path / "outside.html")
    Path(escaped["source_documents"][0]["local_path"]).write_text("outside", encoding="utf-8")
    ok_escape, errs_escape, _ = validate_record(
        escaped, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest
    )
    assert ok_escape is False
    assert any("escapes configured raw directory" in e for e in errs_escape)

    # 5. DOCX <w:lastRenderedPageBreak/> inside <w:tbl> splits table rows across pages 1 and 2
    docx_path = tmp_path / "table_break.docx"
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    doc_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <w:document xmlns:w="{w_ns}">
      <w:body>
        <w:tbl>
          <w:tr><w:tc><w:p><w:r><w:t>Row on Page One £111,111.00</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr><w:tc><w:p><w:r><w:lastRenderedPageBreak/><w:t>Row on Page Two £222,222.00</w:t></w:r></w:p></w:tc></w:tr>
          <w:tr>
            <w:tc><w:p><w:r><w:t>Borough</w:t></w:r></w:p><w:p><w:r><w:t>CIL retained</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>Current year</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>£333,333.00</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>Borough CIL retained</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>£444,444.00</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>"""
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    pages = extract_docx_pages_with_table_breaks(docx_path)
    assert len(pages) == 2
    assert "111,111.00" in pages[1] and "222,222.00" not in pages[1]
    assert "222,222.00" in pages[2]
    assert any(len(line.split("\t")) == 3 for line in pages[2].splitlines())
    assert "Borough CIL retained" in pages[2] and "£333,333.00" in pages[2]
    assert _citation_row_contains("Borough CIL retained", 333_333.0, pages[2], reporting_basis="in_year")
    assert not _citation_row_contains("Borough CIL retained", 444_444.0, pages[2], reporting_basis="in_year")


def test_h1_3_reporting_basis_vs_phrasing_linter() -> None:
    """#131: 'cumulative' on 'Of this amount' / 'during 2025/26' is flagged; mixed-basis 3i=3c+3e is flagged."""
    rec = _valid_base_record()
    rec["s106_schedule_2_para_3"]["para_3e_allocated_not_spent"]["reporting_basis"] = "cumulative"
    rec["s106_schedule_2_para_3"]["para_3e_allocated_not_spent"]["citation"]["verbatim_row_label"] = (
        "Of this amount £1,500,000 was not spent during the reported year"
    )
    rec["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"]["is_derived"] = True
    ok, errs, _ = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok is False
    assert any("[H1.3] s106.para_3e_allocated_not_spent" in e for e in errs)
    assert any("sums cumulative para_3c" in e for e in errs)


def test_h1_4_cross_pot_lifecycle_collision_and_source_table_type() -> None:
    """#43 / #132: Same project in allocated_unspent & spent_in_year, or gross_allocation tagged unspent."""
    rec = _valid_base_record()
    rec["transport_and_active_travel_pots"] = [
        {
            "funding_stream": "Borough_CIL",
            "category": "healthy_streets_public_realm",
            "status": "allocated_unspent",
            "source_table_type": "gross_allocation",
            "amount_gbp": 1_000_000.0,
            "description": "Strategic CIL allocated for Pavement Pledge.",
            "citation": {
                "source_url": "https://example.gov.uk/ifs-2025-26.pdf",
                "page_number": 13,
                "table_ref": "Strategic CIL Allocations",
                "verbatim_row_label": "2. £1,000,000 Pavement Pledge",
            },
        },
        {
            "funding_stream": "Borough_CIL",
            "category": "healthy_streets_public_realm",
            "status": "spent_in_year",
            "source_table_type": "in_year_spend",
            "amount_gbp": 1_000_000.0,
            "description": "Strategic CIL spent on Pavement Pledge.",
            "citation": {
                "source_url": "https://example.gov.uk/ifs-2025-26.pdf",
                "page_number": 15,
                "table_ref": "Strategic CIL Expenditure",
                "verbatim_row_label": "3. £1,000,000 Pavement Pledge",
            },
        },
    ]
    ok, errs, _ = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok is False
    assert any("pavement pledge" in e and "both spendable" in e for e in errs), errs
    assert any("source_table_type='gross_allocation'" in e for e in errs), errs


def test_review12_sibling_local_cil_none_and_nested_html_guards(tmp_path: Path) -> None:
    # 1. Sibling monetary column must not supply status/measure evidence
    assert not _citation_row_contains(
        "Grand Union Canal Bridge",
        500.0,
        "Grand Union Canal Bridge\t£500.00\tRemaining £100.00",
        expected_measure="unspent_balance",
    )
    # 2. Disclosure-gap "None reported" must not verify numeric zero
    assert not validator._amount_appears_on_page(0.0, "Total retained NCIL: None reported")
    assert validator._amount_appears_on_page(0.0, "Total retained NCIL: £0.00")
    # 3. Local_CIL rejects ambiguous "Total CIL" without affirmative local scope
    assert not _citation_row_contains(
        "Total CIL",
        1000.0,
        "Total CIL\t£1,000.00",
        expected_funding_stream="Local_CIL",
    )
    # 4. Undated table row rejected when reporting_basis requires period evidence
    assert not _citation_row_contains(
        "Total Borough CIL receipts",
        1000.0,
        "Scheme\tAmount\nTotal Borough CIL receipts\t£1,000.00",
        reporting_basis="in_year",
        expected_funding_stream="Borough_CIL",
    )
    # 5. Nested HTML table text must stay isolated from outer row cells
    nested_html = tmp_path / "nested.html"
    nested_html.write_text(
        "<table><tr><td>Outer Row</td><td><table><tr><td>Inner Label</td><td>£999.00</td></tr></table></td></tr></table>",
        encoding="utf-8",
    )
    extracted = str(validator._extract_document_pages(nested_html, "html")["all"])
    outer_lines = [line for line in extracted.splitlines() if "Outer Row" in line]
    assert outer_lines and "£999.00" not in outer_lines[0]
    assert any("Inner Label" in line and "£999.00" in line for line in extracted.splitlines())
    # 6. Statutory unspent allocation field rejects expenditure-only row
    assert not _citation_row_contains(
        "spent during the reported year",
        4_461_106.51,
        "spent during the reported year; £4,461,106.51",
        expected_measure="allocated_unspent",
    )
