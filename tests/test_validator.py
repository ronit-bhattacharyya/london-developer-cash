"""Unit & adversarial regression tests for Story H1 validator & Story H2 schema."""

from __future__ import annotations

import copy
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from scripts.extract_and_validate import (
    _citation_label_supports_borough_cil,
    _citation_label_supports_pot_status,
    _citation_supports_funding_stream,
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


def test_live_pot_audit_requires_positive_funding_and_status_evidence() -> None:
    assert _citation_supports_funding_stream(
        "Borough_CIL", "Total Borough CIL receipts", "Borough CIL receipts table"
    )
    assert not _citation_supports_funding_stream("Borough_CIL", "S106 contributions received")
    assert not _citation_supports_funding_stream("Borough_CIL", "Transport allocations", "Table 1")
    assert not _citation_supports_funding_stream(
        "Borough_CIL", "Borough CIL and S106 project", "Borough CIL and S106 table"
    )
    assert not _citation_supports_funding_stream(
        "Borough_CIL", "Borough CIL and Neighbourhood CIL receipts", "Borough CIL receipts table"
    )
    assert not _citation_supports_funding_stream(
        "S106", "S106 and Neighbourhood CIL project", "S106 project table"
    )
    assert _citation_supports_funding_stream(
        "Neighbourhood_CIL", "Kelsey Park Neighbourhood CIL spend", "Neighbourhood CIL Regulation 59F"
    )
    assert not _citation_supports_funding_stream(
        "Borough_CIL", "Borough CIL S106 mixed project", "Borough CIL and S106 table"
    )
    assert not _citation_supports_funding_stream("S106", "Borough CIL allocated spend")

    assert _citation_label_supports_borough_cil(
        "Total unspent Borough CIL closing balance for 2025/26", "Borough CIL year-end table"
    )
    assert not _citation_label_supports_borough_cil("Opening Borough CIL balance")
    assert not _citation_label_supports_borough_cil("Total combined Borough CIL balance", "Mayoral CIL")

    assert not _citation_label_supports_pot_status("spent_in_year", "S106 not yet spent during the reporting year 2025/26")
    assert not _citation_label_supports_pot_status("spent_in_year", "S106 budgeted expenditure during 2025/26")
    assert not _citation_label_supports_pot_status(
        "spent_in_year", "No expenditure occurred during the reporting year 2025/26"
    )
    assert not _citation_label_supports_pot_status("allocated_unspent", "Balance remaining, not allocated")
    assert _citation_label_supports_pot_status("allocated_unspent", "Allocated but not spent during 2025/26")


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
            "para_1a_demand_notices_issued": _money(1_200_000.0, "in_year", "Demand notices"),
            "para_1b_receipts_in_year": _money(1_000_000.0, "in_year", "Total CIL receipts"),
            "para_1c_prior_receipts_unallocated": _money(200_000.0, "cumulative", "Prior unallocated CIL"),
            "para_1e_expenditure_in_year": _money(300_000.0, "in_year", "Total CIL expenditure"),
            "para_1f_allocated_not_spent": _money(
                500_000.0,
                "cumulative",
                "CIL receipts, whenever collected, allocated but not spent during the reported year",
            ),
            "para_1g_iii_admin_expenses": _money(50_000.0, "in_year", "Admin expenses (5%)"),
            "para_1l_i_retained_in_year_strategic": _money(600_000.0, "in_year", "Retained strategic in-year"),
            "para_1l_ii_retained_prior_strategic": _money(400_000.0, "cumulative", "Retained strategic prior years"),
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
                "table_ref": "Borough CIL year-end 2025/26 Table 1",
                "verbatim_row_label": "Total unspent Borough CIL closing balance for 2025/26 £1,250,000.00",
            },
            "ncil_open_bidding_window": null_or_str(None),
        },
        "s106_schedule_2_para_3": {
            "para_3a_secured_in_year": _money(2_000_000.0, "in_year", "Secured S106", excl_mcil=None),
            "para_3b_received_in_year": _money(900_000.0, "in_year", "Received S106", excl_mcil=None),
            "para_3c_prior_received_unallocated": _money(500_000.0, "cumulative", "Prior unallocated S106", excl_mcil=None),
            "para_3e_allocated_not_spent": _money(1_500_000.0, "cumulative", "Total allocated unspent at year-end", excl_mcil=None),
            "para_3f_spent_in_year": _money(400_000.0, "in_year", "Spent S106 during reported year", excl_mcil=None),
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
                    "table_ref": "S106 Table 4",
                    "verbatim_row_label": "S106 High Road Segregated Cycleway allocated but unspent",
                },
            }
        ],
        "reconciliation_checks": {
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
        "£1,000,000 cumulative - £600,000 in-year = £400,000 prior-only"
    )
    ok, errs, warns = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok is True, errs
    assert warns == []

    # Invalid source_table_type enum value must be rejected by JSON Schema
    bad = copy.deepcopy(rec)
    bad["transport_and_active_travel_pots"][0]["source_table_type"] = "made_up_table_type"
    ok_bad, errs_bad, _ = validate_record(bad, SCHEMA, audit_strict=True)
    assert ok_bad is False
    assert any("Schema error" in e for e in errs_bad)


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


def test_raw_measure_labels_require_stream_status_and_reporting_period() -> None:
    assert _citation_label_supports_borough_cil(
        "Total unspent Borough CIL closing balance for 2025/26", "Borough CIL year-end 2025/26"
    )
    assert not _citation_label_supports_borough_cil(
        "Total unspent Borough CIL closing balance for 2024/25", "Borough CIL year-end 2024/25"
    )
    assert not _citation_label_supports_borough_cil("Mayoral CIL balance")
    assert not _citation_label_supports_borough_cil("TfL pass-through balance")
    assert not _citation_label_supports_pot_status("unallocated", "Pipeline allocation")
    assert _citation_label_supports_pot_status("unallocated", "Unallocated S106 balance")
    assert not _citation_label_supports_pot_status("allocated_unspent", "Unallocated balance available for future allocation")
    assert not _citation_label_supports_pot_status("secured_not_received", "Contributions secured and received")
    assert _citation_label_supports_pot_status("secured_not_received", "Contributions secured and not yet received")
    assert not _citation_label_supports_pot_status("spent_in_year", "Cumulative S106 expenditure")
    assert not _citation_label_supports_pot_status("spent_in_year", "S106 spent in 2024/25")
    assert not _citation_label_supports_pot_status("spent_in_year", "S106 transferred to project")
    assert _citation_label_supports_pot_status("spent_in_year", "S106 spent during reported year")
    assert not _citation_label_supports_borough_cil(
        "Total unspent Borough CIL for 2025/26", "Borough CIL table"
    )
    assert not _citation_supports_funding_stream("Borough_CIL", "TfL pass-through cycleway allocated but unspent", "Table 2")
    assert _citation_supports_funding_stream(
        "Borough_CIL", "Borough CIL cycleway allocated but unspent", "Borough CIL Table 2"
    )


def test_h1_2_strict_requires_field_level_citations_for_headline_amounts() -> None:
    rec = _valid_base_record()
    rec["cil_schedule_2_para_1"].pop("total_unspent_borough_cil_gbp_citation")
    ok, errors, _ = validate_record(rec, SCHEMA, audit_strict=True)
    assert ok is False
    assert any("total_unspent_borough_cil_gbp" in error and "field-level citation" in error for error in errors)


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
        "<html><body>"
        "<p>Table 1 CIL Report 2025-26 Table 4 S106 Report 2025-26 "
        "Table 3 Details of CIL allocation and spend in 2025-26 1(f) (h) (j) "
        "Table 5 Details of S106 contributions allocated but not spent as at 31 March 2026 "
        "Appendix Details of S106 contributions secured in 2025-26 3(a) "
        "Table 2 Details of CIL Expenditure in 2025-26 1(g)(i) "
        "Table 6 Details of S106 spend in 2025-26 3(h)(i)</p>"
        "<p>Demand notices £1,200,000.00 Total CIL receipts £1,000,000.00 Prior unallocated CIL £200,000.00 "
        "Mayoral CIL excluded £700,000.00 Total unspent Borough CIL closing balance for 2025/26 £1,250,000.00</p>"
        "<p>Total CIL expenditure £300,000.00 CIL receipts whenever collected allocated but not spent during the reported year £500,000.00</p>"
        "<p>Admin expenses (5%) £50,000.00 Retained strategic in-year £600,000.00 Retained strategic prior years £400,000.00</p>"
        "<p>Retained NCIL in-year £150,000.00 Retained NCIL prior years £100,000.00</p>"
        "<p>Secured S106 £2,000,000.00 Received S106 £900,000.00 Prior unallocated S106 £500,000.00</p>"
        "<p>Total allocated unspent at year-end £1,500,000.00 Spent S106 during reported year £400,000.00 Total retained S106 £2,000,000.00</p>"
        "<p>S106 High Road Segregated Cycleway allocated but unspent £250,000.00</p>"
        "</body></html>"
    )
    html_file = lpa_raw / "ifs_2025_26.html"
    html_file.write_text(html_content, encoding="utf-8")
    sha = hashlib.sha256(html_file.read_bytes()).hexdigest()

    rec = _valid_base_record()
    rec["source_documents"][0]["sha256"] = sha
    manifest = {"E09000099": {"sha256": sha, "local_path": "raw/E09000099/ifs_2025_26.html"}}

    ok_clean, errs_clean, _ = validate_record(rec, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_clean is True, errs_clean

    # 1. Unprinted/fabricated figure like Hackney's 3,670,085.96 (#35) fails unless is_derived=True
    fab = copy.deepcopy(rec)
    fab["cil_schedule_2_para_1"]["para_1f_allocated_not_spent"]["amount_gbp"] = 3_670_085.96
    ok_fab, errs_fab, _ = validate_record(fab, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_fab is False
    assert any("3,670,085.96" in e and "not found verbatim" in e for e in errs_fab)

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
        "Printed components: £1,000,000.00 - £500,000.00 = £500,000.00"
    )
    ok_formula, errs_formula, _ = validate_record(derived, SCHEMA, audit_strict=True, raw_dir=raw_dir, manifest=manifest)
    assert ok_formula is True, errs_formula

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
        </w:tbl>
      </w:body>
    </w:document>"""
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    pages = extract_docx_pages_with_table_breaks(docx_path)
    assert len(pages) == 2
    assert "111,111.00" in pages[1] and "222,222.00" not in pages[1]
    assert "222,222.00" in pages[2]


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
