#!/usr/bin/env python3
"""
Stage 2 Validator & Reconciliation Gate for London LPA 2025/26 IFS JSON files.

Validates every /parsed/{lpa_code}.json against config/ifs_schema.json and runs:
  1. Citation completeness check (every non-null monetary figure must cite URL, page, verbatim row)
  2. Mayoral CIL exclusion guard (MCIL must never be mixed into spendable borough pots)
  3. Reg 121A Schedule 2 statutory invariants & 4% MCIL admin coincidence detector (H1.1)
  4. Optional raw-document SHA-256, verbatim numeric presence & editorial-label verification (H1.2)
  5. Reporting-basis vs phrasing linter (`in_year` vs `cumulative` & mixed-basis sums) (H1.3)
  6. Cross-pot lifecycle & double-counting detector (H1.4)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

try:
    import jsonschema
except ImportError:
    jsonschema = None

try:
    import pypdfium2 as pdfium
except ImportError:
    pdfium = None

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None  # type: ignore[misc,assignment]

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

MCIL_FORBIDDEN_KEYWORDS = (
    "mayoral cil",
    "mcil",
    "mcil1",
    "mcil2",
    "crossrail",
    "elizabeth line cil",
)

# H1.2: Bracketed editorial commentary / formulas forbidden inside verbatim_row_label
EDITORIAL_LABEL_RE = re.compile(
    r"(\[[^\]]*\]|\bNOTE\s*:|\bderived\s+prior[- ]only\b)",
    re.IGNORECASE,
)

# H1.3: Phrasing that denotes an in-year flow rather than a cumulative all-years balance
IN_YEAR_PHRASING_RE = re.compile(
    r"("
    r"during\s+(?:the\s+)?(?:reported\s+year|reporting\s+year|reporting\s+period|2025/(?:20)?26)"
    r"|of\s+this\s+amount"
    r"|allocations?\s+made\s+in\s+2025/(?:20)?26"
    r"|allocated\s+(?:and\s+unspent\s+|but\s+not\s+spent\s+)?in\s+2025/(?:20)?26"
    r"|allocated\s*\(unspent\)\s*in\s+2025/(?:20)?26"
    r"|unspent\s+in\s+2025/(?:20)?26"
    r")",
    re.IGNORECASE,
)

MIXED_BASIS_NOTE_RE = re.compile(
    r"(in[- ]?yr|in[- ]?year).*(\+|plus)|(unallocated|prior).*(\+|plus).*(in[- ]?yr|in[- ]?year|allocated\s+in\s+2025)",
    re.IGNORECASE,
)

# H1.4: Generic aggregate covenant row names & legacy flow-table names
AGGREGATE_POT_LABELS = {
    "highways",
    "transport",
    "public realm",
    "sustainable transport",
    "transport and public realm",
    "highways and transport",
    "highways and transport related",
}

FLOW_OR_GROSS_TABLE_RE = re.compile(
    r"(\bs106\s+received\b|\breceipts\s+in\s+2025/(?:20)?26\b|\ballocated\s+to\s+projects\s+in\s+2025/(?:20)?26\b)",
    re.IGNORECASE,
)

OOXML_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _amt(obj: Any) -> float | None:
    if isinstance(obj, dict) and obj.get("amount_gbp") is not None:
        return float(obj["amount_gbp"])
    return None


def _check_citation(obj: dict[str, Any], path: str, errors: list[str]) -> None:
    amount = obj.get("amount_gbp")
    cit = obj.get("citation") or {}
    if amount is not None:
        if not cit.get("source_url"):
            errors.append(f"{path}: missing citation.source_url for amount {amount}")
        if cit.get("page_number") in (None, ""):
            errors.append(f"{path}: missing citation.page_number for amount {amount}")
        if not cit.get("verbatim_row_label"):
            errors.append(f"{path}: missing citation.verbatim_row_label for amount {amount}")


def _exact_pence(value: Any) -> int:
    """Convert a monetary value to integer pence without rounding."""
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("amount is not finite")
    sign, digits, exponent = amount.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("amount has an invalid decimal exponent")
    coefficient = 0
    for digit in digits:
        coefficient = coefficient * 10 + digit
    if coefficient == 0:
        return 0

    scaled_exponent = exponent + 2
    if scaled_exponent >= 0:
        if len(digits) + scaled_exponent > 30:
            raise ValueError("amount exceeds supported precision")
        pence = coefficient * (10**scaled_exponent)
    else:
        divisor_power = -scaled_exponent
        if divisor_power > len(digits):
            raise ValueError("amount contains fractional pence")
        divisor = 10**divisor_power
        pence, remainder = divmod(coefficient, divisor)
        if remainder:
            raise ValueError("amount contains fractional pence")
    return -pence if sign else pence


def _load_parsed_record(path: Path) -> dict[str, Any]:
    """Load parsed money tokens as Decimal so float conversion cannot hide fractional pence."""
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


_KINGSTON_S106_SOURCE_URL = (
    "https://www.kingston.gov.uk/sites/default/files/2026-12/"
    "IFS_Report_Kingston%20CIL%20FINAL%20.docx.pdf"
)
_KINGSTON_S106_SOURCE_SHA256 = "900ac030fdaa0f1a752df6d6d473be4c30c4fb19fad066cb1d3f4fe579865aaf"
_KINGSTON_3F_TOTAL_PENCE = 53_681_894
_KINGSTON_3F_TOTAL_LABEL = (
    "f) The total amount of money from planning obligations spent during the reported year was £536,818.94."
)
_KINGSTON_3F_EXPECTED_ROWS: dict[int, tuple[int, int, str]] = {
    1: (29, 4_779_659, "CPP - Canbury Gardens Masterplan (S106)"),
    2: (29, 1_280_000, "Fishponds Park Pathway Completion (s106) - Part of CPP"),
    3: (29, 1_279_267, "Fishponds Park Pathway Completion (s106) - Part of CPP"),
    4: (29, 300_733, "Fishponds Park Pathway Completion (s106) - Part of CPP"),
    5: (29, 9_788_700, "Kingston Town Centre Highways Renegeration (Part 1) - Hostile Vehicle Mitigation"),
    6: (29, 5_307_552, "NW 5 Cambridge Road/Kingston Road Gocycle (S106)"),
    7: (29, 1_500_000, "NW 5 Cambridge Road/Kingston Road Gocycle (S106)"),
    8: (29, 1_035_000, "Pedestrian Crossing Coombe Lane West"),
    9: (29, 3_728_438, "Skills, Employment, Business and Training initiatives"),
    10: (30, 559_405, "Skills, Employment, Business and Training initiatives"),
    11: (30, 420_915, "Skills, Employment, Business and Training initiatives"),
    12: (30, 1_062_063, "Skills, Employment, Business and Training initiatives"),
    13: (30, 6_000_000, "Skills, Employment, Business and Training initiatives"),
    14: (30, 1_055_283, "Skills, Employment, Business and Training initiatives"),
    15: (30, 2_800_000, "Skills, Employment, Business and Training initiatives"),
    16: (30, 2_500_000, "Skills, Employment, Business and Training initiatives"),
    17: (30, 5_128_788, "Skills, Employment, Business and Training initiatives"),
    18: (30, 1_089_324, "Skills, Employment, Business and Training initiatives"),
    19: (30, 782_457, "Tolworth and Kingston Children's Centres - Playground Equipment Replacement (S106)"),
    20: (30, 250_000, "Tolworth and Kingston Children's Centres - Playground Equipment Replacement (S106)"),
    21: (31, 750_000, "Tolworth and Kingston Children's Centres - Playground Equipment Replacement (S106)"),
    22: (31, 42_148, "Tolworth and Kingston Children's Centres - Playground Equipment Replacement (S106)"),
    23: (31, 1_917_387, "Tolworth and Kingston Children's Centres - Playground Equipment Replacement (S106)"),
    24: (31, 100_000, "Travel Plan Monitoring (S106)"),
    25: (31, 100_000, "Travel Plan Monitoring (S106)"),
    26: (31, 124_775, "Travel Plan Monitoring (S106)"),
}


def _kingston_3f_table_ref(row_index: int) -> str:
    page, _, _ = _KINGSTON_3F_EXPECTED_ROWS[row_index]
    page_start = {29: 1, 30: 10, 31: 21}[page]
    page_row_count = {29: 9, 30: 11, 31: 6}[page]
    page_local_row = row_index - page_start + 1
    return f"S106 Report h)(i), p.{page}, table row {page_local_row} of {page_row_count}, column 'Spent'"


def _validate_kingston_3f_source_rows(
    data: dict[str, Any], component_rows: list[dict[str, Any]], errors: list[str]
) -> None:
    """Match Kingston's asserted 3(f) reconciliation to its pinned official source rows."""
    if data.get("lpa_code") != "E09000021" or data.get("reporting_year") != "2025/26":
        return

    source_is_verified = any(
        doc.get("url") == _KINGSTON_S106_SOURCE_URL
        and doc.get("sha256") == _KINGSTON_S106_SOURCE_SHA256
        for doc in (data.get("source_documents") or [])
        if isinstance(doc, dict)
    )
    if not source_is_verified:
        errors.append("Kingston S106 paragraph 3(f) source document URL or SHA-256 does not match the verified report")

    total_obj = (data.get("s106_schedule_2_para_3") or {}).get("para_3f_spent_in_year") or {}
    total_citation = total_obj.get("citation") or {}
    try:
        total_pence = _exact_pence(total_obj.get("amount_gbp"))
    except (InvalidOperation, ValueError, TypeError):
        total_pence = None
    if (
        total_pence != _KINGSTON_3F_TOTAL_PENCE
        or total_citation.get("source_url") != _KINGSTON_S106_SOURCE_URL
        or str(total_citation.get("page_number")) != "28"
        or total_citation.get("table_ref") != "S106 Report f)"
        or total_citation.get("verbatim_row_label") != _KINGSTON_3F_TOTAL_LABEL
    ):
        errors.append("Kingston S106 paragraph 3(f) total must match its verified p.28 amount and citation")

    rows_by_index: dict[int, dict[str, Any]] = {}
    for row in component_rows:
        row_index = row.get("source_row_index")
        if isinstance(row_index, int) and not isinstance(row_index, bool):
            rows_by_index[row_index] = row

    expected_indexes = set(_KINGSTON_3F_EXPECTED_ROWS)
    if len(component_rows) != len(expected_indexes) or set(rows_by_index) != expected_indexes:
        errors.append("Kingston S106 paragraph 3(f) evidence must contain exactly all 26 verified source rows")

    for row_index, (expected_page, expected_pence, expected_label) in _KINGSTON_3F_EXPECTED_ROWS.items():
        expected_row = rows_by_index.get(row_index)
        if expected_row is None:
            continue
        citation = expected_row.get("citation") or {}
        amount_pence: int | None
        try:
            amount_pence = _exact_pence(expected_row.get("amount_gbp"))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if (
            citation.get("source_url") != _KINGSTON_S106_SOURCE_URL
            or str(citation.get("page_number")) != str(expected_page)
            or citation.get("verbatim_row_label") != expected_label
            or citation.get("table_ref") != _kingston_3f_table_ref(row_index)
            or amount_pence != expected_pence
        ):
            errors.append(
                f"Kingston S106 paragraph 3(f) source row {row_index} does not match its verified page, amount, label, and URL"
            )

    pots = data.get("transport_and_active_travel_pots") or []
    for row_index in (6, 7):
        expected_page, expected_pence, expected_label = _KINGSTON_3F_EXPECTED_ROWS[row_index]
        expected_table_ref = _kingston_3f_table_ref(row_index)
        source_identity_matches = []
        for pot in pots:
            if not isinstance(pot, dict):
                continue
            if pot.get("source_row_index") == row_index:
                source_identity_matches.append(pot)
        if len(source_identity_matches) != 1:
            errors.append(
                f"Kingston verified S106 source row {row_index} must identify exactly one indexed GoCycle pot"
            )
            continue
        pot = source_identity_matches[0]
        citation = pot.get("citation") or {}
        try:
            amount_pence = _exact_pence(pot.get("amount_gbp"))
        except (InvalidOperation, ValueError, TypeError):
            amount_pence = None
        if (
            pot.get("funding_stream") != "S106"
            or pot.get("status") != "spent_in_year"
            or amount_pence != expected_pence
            or citation.get("source_url") != _KINGSTON_S106_SOURCE_URL
            or str(citation.get("page_number")) != str(expected_page)
            or citation.get("verbatim_row_label") != expected_label
            or citation.get("table_ref") != expected_table_ref
        ):
            errors.append(
                f"Kingston indexed GoCycle pot for verified S106 source row {row_index} must match its exact amount and status"
            )


_CIL_RETAINED_SUM_TOLERANCE_PENCE = 100_000


def _validate_cil_retained_sum_check(
    data: dict[str, Any], cil: dict[str, Any], recon: dict[str, Any], errors: list[str]
) -> None:
    status = recon.get("cil_retained_sum_check_status")
    southwark_2025_26 = data.get("lpa_code") == "E09000028" and data.get("reporting_year") == "2025/26"
    if status is None:
        if southwark_2025_26:
            errors.append("Southwark 2025/26 requires structured cil_retained_sum_check_status")
        return

    total = cil.get("total_unspent_borough_cil_gbp")
    if southwark_2025_26 and total is not None:
        errors.append("Southwark combined Borough CIL retained total must remain null because the source does not report it")
    component_keys = (
        "para_1l_i_retained_in_year_strategic",
        "para_1l_ii_retained_prior_strategic",
        "para_1l_iii_retained_in_year_ncil",
        "para_1l_iv_retained_prior_ncil",
    )
    components = [
        (item.get("amount_gbp") if isinstance(item, dict) else None)
        for item in (cil.get(key) for key in component_keys)
    ]
    diff = recon.get("cil_retained_sum_diff_gbp")
    has_all_inputs = not southwark_2025_26 and total is not None and all(amount is not None for amount in components)

    if not has_all_inputs:
        if status != "not_checked":
            errors.append("CIL retained sum must be not_checked when one or more required values are unavailable")
        if diff is not None:
            errors.append("CIL retained sum marked not_checked must not have a numeric variance")
        cil_result = "not_checked"
        expected_diff_pence = None
    else:
        try:
            expected_diff_pence = abs(_exact_pence(total) - sum(_exact_pence(amount) for amount in components))
        except (InvalidOperation, ValueError, TypeError):
            errors.append("CIL retained sum inputs must be valid whole-pence amounts")
            return

        cil_result = "passed" if expected_diff_pence <= _CIL_RETAINED_SUM_TOLERANCE_PENCE else "failed"
        if status != cil_result:
            errors.append(
                f"CIL retained sum status must be {cil_result} for the computed variance and £1,000 tolerance"
            )
        if diff is None:
            errors.append(f"CIL retained sum marked {status} must include the computed numeric variance")
        else:
            try:
                actual_diff_pence = _exact_pence(diff)
            except (InvalidOperation, ValueError, TypeError):
                actual_diff_pence = None
            if actual_diff_pence != expected_diff_pence:
                errors.append("CIL retained sum variance does not match its four components and reported total")

    s106_status = recon.get("s106_retained_sum_check_status")
    if southwark_2025_26 and s106_status is None:
        errors.append("Southwark 2025/26 requires structured s106_retained_sum_check_status")
    if s106_status != "not_checked":
        errors.append("S106 retained sum cannot be marked checked without independently verified comparable inputs")
    if recon.get("s106_retained_sum_diff_gbp") is not None:
        errors.append("S106 retained sum marked not_checked must not have a declared numeric variance")
    s106_result = "not_checked"

    completed_results = (cil_result, s106_result)
    expected_overall = (
        "failed"
        if "failed" in completed_results
        else "partial"
        if "not_checked" in completed_results
        else "passed"
    )
    expected_arithmetic_passed = (
        False
        if "failed" in completed_results
        else True
        if "passed" in completed_results
        else None
    )
    arithmetic_status = recon.get("arithmetic_check_status")
    if arithmetic_status != expected_overall:
        errors.append(
            f"arithmetic_check_status must be {expected_overall} from the CIL and S106 retained sum checks"
        )
    if recon.get("arithmetic_passed") is not expected_arithmetic_passed:
        errors.append("arithmetic_passed must match whether all completed retained sum checks passed")


def _normalize_pot_project_name(pot: dict[str, Any]) -> str:
    cit = pot.get("citation") or {}
    raw = str(cit.get("verbatim_row_label") or pot.get("description") or "").strip()
    s = re.sub(r"^\s*\d+\.\s*", " ", raw)
    s = re.sub(r"£[\d,.]+(?:\s*m)?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\((?:s106|scil|ncil|cil|allocated|unallocated)\)", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:allocated|unallocated|spent|expenditure|2025/(?:20)?26)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bhangers\b", "hangars", s, flags=re.IGNORECASE)
    s = re.sub(r"[^a-z0-9]+", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def _resolve_raw_path(local_path_str: str, raw_dir: Path) -> Path:
    lp = Path(local_path_str)
    root = raw_dir.resolve()
    if lp.is_absolute():
        candidate = lp.resolve()
    elif lp.parts and lp.parts[0].lower() == "raw":
        candidate = (root / Path(*lp.parts[1:])).resolve()
    else:
        candidate = (root / lp).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"raw source path escapes configured raw directory: {local_path_str}") from exc
    return candidate


def extract_docx_pages_with_table_breaks(docx_path: Path) -> dict[int, str]:
    """Extract 1-based pages from DOCX XML counting breaks inside both <w:p> and <w:tbl>."""
    with zipfile.ZipFile(docx_path) as zf:
        if sum(info.file_size for info in zf.infolist()) > 200 * 1024 * 1024:
            raise ValueError("DOCX expanded contents exceed 200 MiB limit")
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{OOXML_W_NS}body")
    if body is None:
        return {1: ""}

    pages: dict[int, list[str]] = {1: []}
    cur_page = 1
    prev_was_explicit_br = False

    def _walk(elem: ET.Element) -> None:
        nonlocal cur_page, prev_was_explicit_br
        tag = elem.tag
        if tag == f"{OOXML_W_NS}br" and elem.attrib.get(f"{OOXML_W_NS}type") == "page":
            cur_page += 1
            pages.setdefault(cur_page, [])
            prev_was_explicit_br = True
        elif tag == f"{OOXML_W_NS}lastRenderedPageBreak":
            if not prev_was_explicit_br:
                cur_page += 1
                pages.setdefault(cur_page, [])
            prev_was_explicit_br = False
        elif tag == f"{OOXML_W_NS}t" and elem.text:
            if elem.text.strip():
                prev_was_explicit_br = False
            pages.setdefault(cur_page, []).append(elem.text)

        for child in elem:
            _walk(child)

        if tag in (f"{OOXML_W_NS}p", f"{OOXML_W_NS}tc", f"{OOXML_W_NS}tr"):
            pages.setdefault(cur_page, []).append(" ")

    _walk(body)
    return {pno: re.sub(r"\s+", " ", "".join(chunks)).strip() for pno, chunks in pages.items()}


def _extract_document_pages(file_path: Path, file_type: str) -> dict[int | str, str]:
    ft = file_type.lower()
    if ft == "pdf":
        out: dict[int | str, str] = {}
        if pdfium is not None:
            doc = pdfium.PdfDocument(str(file_path))
            try:
                for idx in range(len(doc)):
                    page = doc[idx]
                    tp = page.get_textpage()
                    out[idx + 1] = tp.get_text_range()
                    tp.close()
                    page.close()
            finally:
                doc.close()
            return out
        if PdfReader is not None:
            reader = PdfReader(str(file_path))
            for idx, page in enumerate(reader.pages):
                out[idx + 1] = page.extract_text() or ""
            return out
        return out

    if ft == "docx":
        return {k: v for k, v in extract_docx_pages_with_table_breaks(file_path).items()}

    if ft == "html":
        raw_html = file_path.read_text(encoding="utf-8", errors="replace")
        if BeautifulSoup is not None:
            soup = BeautifulSoup(raw_html, "html.parser")
            return {"all": soup.get_text(" ", strip=True)}
        return {"all": re.sub(r"<[^>]+>", " ", raw_html)}

    if ft == "csv":
        return {"all": file_path.read_text(encoding="utf-8", errors="replace")}

    return {}


def _parse_cited_page_numbers(page_number: Any) -> list[int]:
    s = str(page_number or "").strip()
    m_range = re.search(r"(\d+)\s*[-–—]\s*(\d+)", s)
    if m_range:
        start, end = int(m_range.group(1)), int(m_range.group(2))
        if 1 <= start <= end and (end - start) <= 10:
            return list(range(start, end + 1))
    nums = [int(x) for x in re.findall(r"\d+", s)]
    return [nums[0]] if nums else []


def _amount_appears_on_page(amount: float, page_text: str) -> bool:
    low = page_text.lower()
    if abs(amount) < 1e-9:
        return bool(re.search(r"(\b0(?:\.00)?\b|\bnil\b|\bnone\b|\bn/a\b|\bno\b|-)", low))

    candidates: set[str] = set()
    candidates.add(f"{amount:,.2f}")
    candidates.add(f"{amount:.2f}")
    # Handle PDF/DOCX typo where period is used as thousands separator (e.g. 935.598.96)
    candidates.add(f"{amount:,.2f}".replace(",", "."))
    candidates.add(f"{amount:,.2f}".replace(",", " "))

    if abs(amount - round(amount)) < 1e-6:
        ival = int(round(amount))
        candidates.add(f"{ival:,}")
        candidates.add(f"{ival}")
        candidates.add(f"{ival:,}".replace(",", " "))
    elif abs(amount * 10 - round(amount * 10)) < 1e-6:
        candidates.add(f"{amount:,.1f}")
        candidates.add(f"{amount:.1f}")

    # Council prose/tables occasionally print rounded £X.XXm / £X.XXXm figures (e.g. £2.99m, £0.607m)
    if amount >= 1000.0 and abs(amount % 100.0) < 1e-6:
        m_val = amount / 1_000_000.0
        for dp in (1, 2, 3, 4):
            formatted_m = f"{m_val:.{dp}f}".rstrip("0").rstrip(".")
            if formatted_m:
                candidates.add(f"£{formatted_m}m")
                candidates.add(f"£{formatted_m} m")
                candidates.add(f"{formatted_m}m")

    compact_text = re.sub(r"\s+", " ", low)
    for cand in candidates:
        if cand.lower() in compact_text:
            return True
    return False


def _label_token_overlap(label: str, page_text: str) -> float:
    tokens = [t for t in re.findall(r"[a-z0-9]{3,}", label.lower()) if t not in {"the", "and", "for", "from", "with", "that", "this", "which", "were", "was"}]
    if not tokens:
        return 1.0
    low = page_text.lower()
    matched = sum(1 for t in tokens if t in low)
    return matched / len(tokens)


def _derived_formula(note: str) -> tuple[list[float], float] | None:
    """Read a simple, explicitly stated addition/subtraction and its result."""
    number = r"(?:£\s*)?\d[\d,]*(?:\.\d+)?"
    match = re.search(rf"({number}(?:\s*[+-]\s*{number})+)\s*=\s*({number})", note)
    if not match:
        return None
    expression, result_text = match.groups()
    parts = re.findall(number, expression)
    values = [float(re.sub(r"[£,\s]", "", part)) for part in parts]
    if len(values) < 2:
        return None
    total = values[0]
    for operator, value in zip(re.findall(r"[+-]", expression), values[1:], strict=True):
        total = total + value if operator == "+" else total - value
    stated_result = float(re.sub(r"[£,\s]", "", result_text))
    if abs(total - stated_result) > 0.01:
        return None
    return values, stated_result


def validate_record(
    data: dict[str, Any],
    schema: dict[str, Any] | None = None,
    *,
    audit_strict: bool = False,
    raw_dir: Path | None = None,
    manifest: dict[str, Any] | None = None,
) -> tuple[bool, list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    def emit_audit(msg: str) -> None:
        if audit_strict:
            errors.append(msg)
        else:
            warnings.append(msg)

    def block_or_quarantine(msg: str) -> None:
        if (data.get("reconciliation_checks") or {}).get("needs_human_review"):
            warnings.append(msg)
        else:
            errors.append(msg)

    if schema is not None and jsonschema is not None:
        validator = jsonschema.Draft202012Validator(schema)
        for err in validator.iter_errors(data):
            loc = ".".join(str(p) for p in err.path) or "<root>"
            errors.append(f"Schema error at {loc}: {err.message}")

    status = data.get("compliance_status")
    if status == "missing_2025_26":
        if not isinstance(data.get("transport_and_active_travel_pots"), list) or data["transport_and_active_travel_pots"]:
            errors.append("missing_2025_26 LPA must not contain fabricated 2025/26 transport pots")
        required = {"cil_schedule_2_para_1": {"para_1a_demand_notices_issued", "para_1b_receipts_in_year", "para_1c_prior_receipts_unallocated", "para_1e_expenditure_in_year", "para_1f_allocated_not_spent", "para_1l_i_retained_in_year_strategic", "para_1l_ii_retained_prior_strategic", "para_1l_iii_retained_in_year_ncil", "para_1l_iv_retained_prior_ncil"}, "s106_schedule_2_para_3": {"para_3a_secured_in_year", "para_3b_received_in_year", "para_3c_prior_received_unallocated", "para_3e_allocated_not_spent", "para_3f_spent_in_year", "para_3i_total_retained_end_of_year"}}
        opt_cil, scalar_cil = {"para_1d_prior_receipts_allocated_in_year", "para_1g_iii_admin_expenses"}, {"mayoral_cil_excluded_gbp", "total_unspent_borough_cil_gbp", "ncil_open_bidding_window"}
        row_keys, cit_keys = {"amount_gbp", "reporting_basis", "excludes_mayoral_cil", "is_derived", "derivation_note", "citation"}, {"source_url", "page_number", "table_ref", "verbatim_row_label"}
        for sec_name, req_keys in required.items():
            sec_obj = data.get(sec_name)
            if not isinstance(sec_obj, dict):
                errors.append(f"missing_2025_26 LPA {sec_name} must be an object")
                continue
            errors.extend(f"missing_2025_26 LPA missing required {sec_name}.{mk}" for mk in sorted(req_keys - set(sec_obj)))
            for k, v in sec_obj.items():
                if sec_name == "cil_schedule_2_para_1" and k in scalar_cil:
                    is_bad = v is not None
                elif k not in req_keys and not (sec_name == "cil_schedule_2_para_1" and k in opt_cil):
                    is_bad = True
                else:
                    cit = v.get("citation") if isinstance(v, dict) else None
                    is_bad = (not isinstance(v, dict) or not (set(v) <= row_keys) or "amount_gbp" not in v or v["amount_gbp"] is not None or v.get("reporting_basis") != "not_reported" or v.get("excludes_mayoral_cil") is not None or v.get("is_derived", False) is not False or v.get("derivation_note") not in (None, "") or not isinstance(cit, dict) or not (set(cit) <= cit_keys) or cit.get("source_url") != "" or cit.get("page_number") is not None or cit.get("verbatim_row_label") is not None or cit.get("table_ref") not in (None, "", "Schedule 2 Summary"))
                if is_bad:
                    errors.append(f"missing_2025_26 LPA must not contain fabricated {sec_name}.{k}")
        return len(errors) == 0, errors, warnings

    cil = data.get("cil_schedule_2_para_1") or {}
    s106 = data.get("s106_schedule_2_para_3") or {}
    recon = data.get("reconciliation_checks") or {}
    recon_flags = [str(f) for f in (recon.get("flags") or [])]
    flags_blob = " ".join(recon_flags).lower()

    # Validate every evidence amount, then check reconciliation components separately
    # for identity and sum. Evidence rows are not transport pots or aggregates.
    evidence_rows = [row for row in (recon.get("evidence_rows") or []) if isinstance(row, dict)]
    evidence_amount_pence: dict[int, int] = {}
    for row_number, evidence_row in enumerate(evidence_rows, start=1):
        try:
            evidence_amount_pence[id(evidence_row)] = _exact_pence(evidence_row.get("amount_gbp"))
        except (InvalidOperation, ValueError, TypeError):
            errors.append(f"reconciliation evidence row {row_number} has an invalid or non-whole-pence amount")

    component_rows = [
        row for row in evidence_rows
        if row.get("evidence_type") == "reconciliation_component"
    ]
    s106_3f_status = recon.get("s106_3f_reconciliation_status")
    if s106_3f_status == "verified_components" and not component_rows:
        errors.append("verified S106 paragraph 3(f) status requires reconciliation evidence components")
    elif component_rows and s106_3f_status != "verified_components":
        errors.append("S106 paragraph 3(f) reconciliation components require verified_components status")
    if (
        data.get("lpa_code") == "E09000021"
        and data.get("reporting_year") == "2025/26"
        and s106_3f_status != "verified_components"
    ):
        errors.append("Kingston S106 paragraph 3(f) reconciliation requires structured verified_components status")
    _validate_kingston_3f_source_rows(data, component_rows, errors)

    _validate_cil_retained_sum_check(data, cil, recon, errors)

    if component_rows:
        seen_component_ids: set[tuple[str, str, int]] = set()
        component_total_pence = 0
        component_amounts_valid = True
        for component in component_rows:
            source_row_index = component.get("source_row_index")
            citation = component.get("citation") or {}
            source_url = citation.get("source_url")
            page_number = citation.get("page_number")
            row_label = citation.get("verbatim_row_label")
            if (
                not isinstance(source_row_index, int)
                or isinstance(source_row_index, bool)
                or source_row_index < 1
                or not isinstance(source_url, str)
                or not source_url.strip()
                or page_number in (None, "")
                or not isinstance(row_label, str)
                or not row_label.strip()
            ):
                errors.append("reconciliation evidence source row identity or citation label is missing or invalid")
            else:
                identity = (source_url, str(page_number), source_row_index)
                if identity in seen_component_ids:
                    errors.append("duplicate reconciliation evidence source row identity")
                seen_component_ids.add(identity)
            amount_pence = evidence_amount_pence.get(id(component))
            if amount_pence is None:
                component_amounts_valid = False
            else:
                component_total_pence += amount_pence

        reported_total = (s106.get("para_3f_spent_in_year") or {}).get("amount_gbp")
        if reported_total is None:
            errors.append("reconciliation evidence components have no reported S106 paragraph 3(f) total")
        elif component_amounts_valid:
            try:
                expected_total_pence = _exact_pence(reported_total)
            except (InvalidOperation, ValueError, TypeError):
                errors.append("reported S106 paragraph 3(f) total is invalid or not a whole-pence amount")
            else:
                if component_total_pence != expected_total_pence:
                    errors.append(
                        f"reconciliation evidence total £{Decimal(component_total_pence) / 100} does not match "
                        f"s106.para_3f_spent_in_year £{Decimal(expected_total_pence) / 100}"
                    )

    # 1. Check citations, editorial commentary (H1.2), excludes_mayoral_cil=false (H1.1), & reporting_basis phrasing (H1.3)
    for section_prefix, section_obj in (("cil", cil), ("s106", s106)):
        for k, v in section_obj.items():
            if not (isinstance(v, dict) and "amount_gbp" in v):
                continue
            path = f"{section_prefix}.{k}"
            _check_citation(v, path, errors)
            cit = v.get("citation") or {}
            lbl = str(cit.get("verbatim_row_label") or "")
            tbl = str(cit.get("table_ref") or "")
            note = str(v.get("derivation_note") or "")

            if lbl and EDITORIAL_LABEL_RE.search(lbl):
                emit_audit(
                    f"[H1.2] {path}: verbatim_row_label contains editorial commentary ('{lbl}'); move notes to derivation_note"
                )

            if section_prefix == "cil" and v.get("excludes_mayoral_cil") is False:
                has_mcil_flag = bool(
                    re.search(r"(incl(?:udes?|uding)?_m(?:ayoral_)?cil|mcil_included|mayoral_cil_included)", flags_blob)
                )
                if k != "para_1a_demand_notices_issued" or not has_mcil_flag:
                    block_or_quarantine(
                        f"[H1.1] {path}: excludes_mayoral_cil=false without explicit MCIL-inclusion flag (or on spendable/retained CIL field)"
                    )

            basis = v.get("reporting_basis")
            if basis == "cumulative":
                has_whenever_collected = "whenever collected" in lbl.lower()
                if not has_whenever_collected and (IN_YEAR_PHRASING_RE.search(lbl) or IN_YEAR_PHRASING_RE.search(tbl)):
                    emit_audit(
                        f"[H1.3] {path}: reporting_basis='cumulative' contradicts in-year phrasing in citation ('{lbl or tbl}')"
                    )
                if MIXED_BASIS_NOTE_RE.search(f"{tbl} {lbl} {note}"):
                    emit_audit(f"[H1.3] {path}: derived cumulative figure mixes in_year and cumulative components")

    scalar_money_fields = (
        ("mayoral_cil_excluded_gbp", "mayoral_cil_excluded_gbp_citation"),
        ("total_unspent_borough_cil_gbp", "total_unspent_borough_cil_gbp_citation"),
    )
    for amount_key, citation_key in scalar_money_fields:
        amount = cil.get(amount_key)
        if amount is None:
            continue
        citation = cil.get(citation_key)
        if not isinstance(citation, dict):
            msg = f"cil.{amount_key}: non-null headline amount requires its own field-level citation"
            (errors if audit_strict or raw_dir is not None else warnings).append(msg)
            continue
        _check_citation({"amount_gbp": amount, "citation": citation}, f"cil.{amount_key}", errors)

    # 2. H1.1 Reg 121A Statutory Arithmetic Invariants
    p1b = _amt(cil.get("para_1b_receipts_in_year"))
    p1e = _amt(cil.get("para_1e_expenditure_in_year"))
    p1g_obj = cil.get("para_1g_iii_admin_expenses") or {}
    p1g = _amt(p1g_obj)
    p1l_i = _amt(cil.get("para_1l_i_retained_in_year_strategic"))
    p1l_ii = _amt(cil.get("para_1l_ii_retained_prior_strategic"))
    p1l_iii = _amt(cil.get("para_1l_iii_retained_in_year_ncil"))
    p1l_iv = _amt(cil.get("para_1l_iv_retained_prior_ncil"))
    mcil_raw = cil.get("mayoral_cil_excluded_gbp")
    mcil = float(mcil_raw) if mcil_raw is not None else None

    if p1g is not None and p1b is not None:
        if p1g_obj.get("excludes_mayoral_cil") is True and mcil is not None and mcil > 0:
            blended_admin = 0.05 * p1b + 0.04 * mcil
            if abs(p1g - blended_admin) <= 10.0 and abs(p1g - 0.05 * p1b) > 10.0:
                block_or_quarantine(
                    f"[H1.1] cil.para_1g_iii_admin_expenses (£{p1g:,.2f}) matches 5% BCIL + 4% MCIL (£{blended_admin:,.2f}) while excludes_mayoral_cil=true"
                )
        if p1b >= 0 and p1g > 0.05 * p1b + 1.0:
            block_or_quarantine(
                f"[H1.1] cil.para_1g_iii_admin_expenses (£{p1g:,.2f}) exceeds Reg 61 5% cap of para_1b_receipts_in_year (£{p1b:,.2f})"
            )

    if p1g is not None and p1e is not None and p1g > p1e:
        if not re.search(r"1e_excludes_admin", flags_blob):
            emit_audit(
                f"[H1.1] cil.para_1g_iii_admin_expenses (£{p1g:,.2f}) exceeds cil.para_1e_expenditure_in_year (£{p1e:,.2f})"
            )

    if p1b is not None and (p1l_i is not None or p1l_iii is not None):
        in_year_retained = (p1l_i or 0.0) + (p1l_iii or 0.0)
        if in_year_retained > p1b + 1000.0:
            emit_audit(
                f"[H1.1] In-year retained CIL (1l_i + 1l_iii = £{in_year_retained:,.2f}) exceeds para_1b_receipts_in_year (£{p1b:,.2f}) + £1,000"
            )

    parts = [p1l_i, p1l_ii, p1l_iii, p1l_iv]
    non_null_parts = [float(p) for p in parts if p is not None]
    reported_total_raw = cil.get("total_unspent_borough_cil_gbp")
    reported_total = float(reported_total_raw) if reported_total_raw is not None else None

    if len(non_null_parts) == 4 and reported_total is not None:
        calc_total = sum(non_null_parts)
        diff = abs(calc_total - reported_total)
        if diff > 1000.0:
            errors.append(
                f"CIL reconciliation drift £{diff:,.2f} (> £1,000): sum(1l_i..iv)=£{calc_total:,.2f} vs reported=£{reported_total:,.2f}"
            )
    elif reported_total is not None:
        has_1l_flag = bool(
            re.search(r"(1l|prior_retained|not_split|unsplit|not_reported|not_published)", flags_blob)
        )
        if len(non_null_parts) == 0:
            if not has_1l_flag:
                emit_audit(
                    f"[H1.1] total_unspent_borough_cil_gbp (£{reported_total:,.2f}) populated while all para_1l parts are null without explicit flag"
                )
        else:
            partial_sum = sum(non_null_parts)
            if partial_sum > reported_total + 1000.0:
                emit_audit(
                    f"[H1.1] Partial para_1l sum (£{partial_sum:,.2f}) exceeds total_unspent_borough_cil_gbp (£{reported_total:,.2f}) + £1,000"
                )
            elif abs(partial_sum - reported_total) > 1000.0 and not has_1l_flag:
                emit_audit(
                    f"[H1.1] Partial para_1l sum (£{partial_sum:,.2f}) differs from total_unspent_borough_cil_gbp (£{reported_total:,.2f}) by > £1,000 without explicit flag"
                )

    # S106 circular 3(i) == 3(e) & mixed-basis 3(i) = 3(c) + 3(e) guards
    p3c_obj = s106.get("para_3c_prior_received_unallocated") or {}
    p3e_obj = s106.get("para_3e_allocated_not_spent") or {}
    p3i_obj = s106.get("para_3i_total_retained_end_of_year") or {}
    p3c = _amt(p3c_obj)
    p3e = _amt(p3e_obj)
    p3i = _amt(p3i_obj)

    if p3i is not None and p3e is not None and p3i > 0 and abs(p3i - p3e) <= 1.0:
        if p3c is None or p3c > 1000.0:
            has_s106_flag = bool(recon.get("needs_human_review")) or bool(
                re.search(r"(3i|3e|3c|s106_retained)", flags_blob)
            )
            if not has_s106_flag:
                emit_audit(
                    f"[H1.1] Circular S106 para_3i == para_3e (£{p3i:,.2f}) while para_3c is {p3c} without needs_human_review or explicit flag"
                )

    if p3c is not None and p3e is not None and p3i is not None and p3c > 0 and p3e > 0:
        p3e_cit = p3e_obj.get("citation") or {}
        p3e_is_in_year = p3e_obj.get("reporting_basis") == "in_year" or bool(
            IN_YEAR_PHRASING_RE.search(str(p3e_cit.get("verbatim_row_label") or ""))
        )
        p3i_cit = p3i_obj.get("citation") or {}
        p3i_looks_derived = bool(p3i_obj.get("is_derived")) or (
            "+" in str(p3i_cit.get("verbatim_row_label") or "")
            or "derived" in str(p3i_cit.get("table_ref") or "").lower()
        )
        if p3e_is_in_year and p3i_looks_derived and abs(p3i - (p3c + p3e)) <= 1.0:
            emit_audit(
                f"[H1.3] s106.para_3i_total_retained_end_of_year (£{p3i:,.2f}) sums cumulative para_3c (£{p3c:,.2f}) and in_year para_3e (£{p3e:,.2f})"
            )

    # 3. Check transport pots for citations, zero Mayoral CIL contamination, editorial labels, and lifecycle collisions (H1.4)
    pots = data.get("transport_and_active_travel_pots") or []
    unspent_projects: dict[tuple[str, str], int] = {}
    spent_projects: dict[tuple[str, str], int] = {}
    seen_exact_pots: set[tuple[str, str, str, float, str]] = set()
    aggregate_tables_by_stream: dict[str, set[str]] = {}
    narrative_pots_unspent: list[tuple[int, str, str, str]] = []

    for idx, pot in enumerate(pots):
        cit = pot.get("citation") or {}
        lbl = str(cit.get("verbatim_row_label") or "")
        tbl = str(cit.get("table_ref") or "")
        if not cit.get("source_url") or cit.get("page_number") in (None, "") or not lbl:
            errors.append(f"pot[{idx}]: incomplete citation")
        if lbl and EDITORIAL_LABEL_RE.search(lbl):
            emit_audit(f"[H1.2] pot[{idx}]: verbatim_row_label contains editorial commentary ('{lbl}')")

        text_blob = f"{pot.get('description', '')} {lbl}".lower()
        for bad in MCIL_FORBIDDEN_KEYWORDS:
            if bad in text_blob:
                errors.append(f"pot[{idx}]: Mayoral CIL contamination detected ('{bad}')")

        p_status = str(pot.get("status") or "")
        p_stream = str(pot.get("funding_stream") or "")
        p_cat = str(pot.get("category") or "")
        p_amt = round(float(pot.get("amount_gbp") or 0.0), 2)
        src_type = pot.get("source_table_type")
        norm_name = _normalize_pot_project_name(pot)

        # H1.4 (2): source_table_type / legacy flow-table vs spendable status check
        if p_status in ("unallocated", "allocated_unspent"):
            if src_type in ("in_year_receipts", "gross_allocation", "narrative_example", "in_year_spend"):
                errors.append(
                    f"[H1.4] pot[{idx}] ('{lbl}') has source_table_type='{src_type}' but spendable status='{p_status}'"
                )
            elif src_type == "secured_agreement":
                errors.append(
                    f"[H1.4] pot[{idx}] ('{lbl}') is a secured agreement, not a verified spendable balance"
                )
            elif src_type is None and FLOW_OR_GROSS_TABLE_RE.search(tbl) and "unspent" not in tbl.lower():
                errors.append(
                    f"[H1.4] pot[{idx}] ('{lbl}') cites flow/gross table ('{tbl}') with spendable status='{p_status}' without source_table_type"
                )

        # H1.4 (1): project appearing in both allocated_unspent/unallocated and spent_in_year
        if norm_name and norm_name not in AGGREGATE_POT_LABELS:
            proj_key = (p_stream, norm_name)
            if p_status in ("unallocated", "allocated_unspent"):
                unspent_projects.setdefault(proj_key, idx)
            elif p_status == "spent_in_year":
                spent_projects.setdefault(proj_key, idx)

        # H1.4 (3): duplicate pot & narrative-vs-aggregate overlap check
        exact_key = (p_stream, p_cat, p_status, p_amt, norm_name)
        if exact_key in seen_exact_pots:
            emit_audit(f"[H1.4] pot[{idx}] ('{lbl}', £{p_amt:,.2f}) duplicates an earlier pot in the same LPA")
        seen_exact_pots.add(exact_key)

        if p_status in ("unallocated", "allocated_unspent"):
            if norm_name in AGGREGATE_POT_LABELS:
                aggregate_tables_by_stream.setdefault(p_stream, set()).add(tbl)
            elif src_type == "narrative_example" or (
                re.match(r"^section\s+\d", tbl, flags=re.IGNORECASE) and "table" not in tbl.lower()
            ):
                narrative_pots_unspent.append((idx, p_stream, lbl, tbl))

    for (stream, norm_name), u_idx in unspent_projects.items():
        if (stream, norm_name) in spent_projects:
            s_idx = spent_projects[(stream, norm_name)]
            pot_text = f"{pots[u_idx].get('description', '')} {pots[u_idx].get('citation', {}).get('verbatim_row_label', '')} {pots[s_idx].get('description', '')} {pots[s_idx].get('citation', {}).get('verbatim_row_label', '')}".lower()
            if not re.search(r"(reconciled|superseded|project\s+scope\s+differs|not\s+double[- ]counted)", pot_text):
                emit_audit(
                    f"[H1.4] Project '{norm_name}' ({stream}) appears in both spendable pot[{u_idx}] and spent_in_year pot[{s_idx}] without reconciliation flag"
                )

    for n_idx, n_stream, n_lbl, n_tbl in narrative_pots_unspent:
        agg_tbls = aggregate_tables_by_stream.get(n_stream) or set()
        pot_text = f"{pots[n_idx].get('description', '')} {n_lbl}".lower()
        if agg_tbls and n_tbl not in agg_tbls and not re.search(r"(narrative|not_added|double_count)", pot_text):
            emit_audit(
                f"[H1.4] Narrative pot[{n_idx}] ('{n_lbl}') coexists with borough-wide aggregate {n_stream} pot without double-counting caveat flag"
            )

    # 4. H1.2 Optional --raw-dir SHA-256, verbatim numeric presence & label overlap check
    if raw_dir is not None:
        lpa_code = str(data.get("lpa_code") or "")
        docs = data.get("source_documents") or []
        pages_by_url: dict[str, tuple[str, dict[int | str, str]]] = {}

        if not docs:
            emit_audit("[H1.2] --raw-dir was supplied but source_documents is empty")

        for doc_idx, doc in enumerate(docs):
            local_path_str = str(doc.get("local_path") or "")
            file_type = str(doc.get("file_type") or "")
            expected_sha = str(doc.get("sha256") or "")
            doc_url = str(doc.get("url") or "")

            try:
                resolved = _resolve_raw_path(local_path_str, raw_dir)
            except ValueError as exc:
                emit_audit(f"[H1.2] source_documents[{doc_idx}]: {exc}")
                continue
            if not resolved.exists():
                emit_audit(f"[H1.2] source_documents[{doc_idx}]: raw file missing at {resolved}")
                continue

            if resolved.stat().st_size > 100 * 1024 * 1024:
                emit_audit(f"[H1.2] source_documents[{doc_idx}]: raw file exceeds 100 MiB limit")
                continue

            actual_sha = hashlib.sha256(resolved.read_bytes()).hexdigest()
            if expected_sha and actual_sha.lower() != expected_sha.lower():
                emit_audit(
                    f"[H1.2] source_documents[{doc_idx}] SHA-256 mismatch: raw={actual_sha} vs parsed={expected_sha}"
                )

            if manifest is not None and lpa_code in manifest:
                m_entry = manifest.get(lpa_code) or {}
                m_sha = m_entry.get("sha256")
                m_lp = m_entry.get("local_path")
                if m_sha and (not m_lp or Path(m_lp).name == resolved.name):
                    if actual_sha.lower() != str(m_sha).lower():
                        emit_audit(
                            f"[H1.2] source_documents[{doc_idx}] SHA-256 mismatch vs raw/manifest.json: raw={actual_sha} vs manifest={m_sha}"
                        )

            try:
                extracted_pages = _extract_document_pages(resolved, file_type)
            except Exception as exc:
                emit_audit(f"[H1.2] source_documents[{doc_idx}]: failed to extract raw pages from {resolved.name}: {exc}")
                continue

            entry = (file_type.lower(), extracted_pages)
            if doc_url:
                pages_by_url[doc_url] = entry

        def _verify_against_raw(obj: dict[str, Any], path: str, is_derived: bool = False) -> None:
            amt = obj.get("amount_gbp")
            if amt is None:
                return
            cit = obj.get("citation") or {}
            src_url = str(cit.get("source_url") or "")
            pnum = cit.get("page_number")
            lbl = str(cit.get("verbatim_row_label") or "")

            if not src_url or pnum in (None, "") or not lbl:
                emit_audit(f"[H1.2] {path}: raw verification requires source_url, page_number, and verbatim_row_label")
                return
            doc_entry = pages_by_url.get(src_url)
            if doc_entry is None:
                emit_audit(f"[H1.2] {path}: citation source_url does not match a verified source document")
                return
            ft, page_map = doc_entry
            if not page_map:
                emit_audit(f"[H1.2] {path}: no extracted text available for cited source document")
                return

            if "all" in page_map:
                page_text = str(page_map["all"])
            else:
                p_ints = _parse_cited_page_numbers(pnum)
                if not p_ints:
                    emit_audit(f"[H1.2] {path}: unparseable page_number '{pnum}' for {ft} source")
                    return
                missing_pages = [p for p in p_ints if p not in page_map]
                if missing_pages:
                    max_p = max(k for k in page_map if isinstance(k, int)) if page_map else 0
                    emit_audit(f"[H1.2] {path}: cited page {pnum} out of bounds (document has {max_p} pages)")
                    return
                page_text = " ".join(str(page_map[p]) for p in p_ints)

            if is_derived:
                formula = _derived_formula(str(obj.get("derivation_note") or ""))
                if formula is None:
                    emit_audit(f"[H1.2] {path}: derived amount requires an explicit, valid arithmetic formula in derivation_note")
                    return
                operands, stated_result = formula
                if abs(stated_result - float(amt)) > 1.0:
                    emit_audit(f"[H1.2] {path}: derivation_note result (£{stated_result:,.2f}) does not match amount_gbp (£{float(amt):,.2f})")
                for operand in operands:
                    if not _amount_appears_on_page(operand, page_text):
                        emit_audit(f"[H1.2] {path}: derivation component (£{operand:,.2f}) not found on cited page {pnum}")
            elif not _amount_appears_on_page(float(amt), page_text):
                emit_audit(
                    f"[H1.2] {path}: non-derived amount_gbp (£{float(amt):,.2f}) not found verbatim on cited page {pnum}"
                )

            if lbl:
                overlap = _label_token_overlap(lbl, page_text)
                if overlap < 0.8:
                    emit_audit(
                        f"[H1.2] {path}: verbatim_row_label ('{lbl}') has low token overlap ({overlap:.0%}) on cited page {pnum}"
                    )

        for sec_prefix, sec_obj in (("cil", cil), ("s106", s106)):
            for k, v in sec_obj.items():
                if isinstance(v, dict) and "amount_gbp" in v:
                    _verify_against_raw(v, f"{sec_prefix}.{k}", is_derived=bool(v.get("is_derived")))

        for idx, pot in enumerate(pots):
            _verify_against_raw(pot, f"pot[{idx}]", is_derived=False)

        for amount_key, citation_key in scalar_money_fields:
            amount = cil.get(amount_key)
            citation = cil.get(citation_key)
            if amount is not None and isinstance(citation, dict):
                _verify_against_raw(
                    {"amount_gbp": amount, "citation": citation},
                    f"cil.{amount_key}",
                    is_derived=False,
                )

    if recon.get("needs_human_review"):
        warnings.append("Flagged needs_human_review=true (quarantined from auto-promotion)")

    return len(errors) == 0, errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate parsed London IFS JSON files.")
    parser.add_argument("--parsed-dir", required=True, type=Path)
    parser.add_argument("--schema", required=True, type=Path)
    parser.add_argument("--raw-dir", default=None, type=Path, help="Optional raw/ directory for SHA-256 & page-text verification")
    parser.add_argument("--audit-strict", action="store_true", help="Promote all H1 statutory/raw/basis/lifecycle warnings to hard errors")
    parser.add_argument("--strict", action="store_true", help="Fail on any warning (including needs_human_review quarantine)")
    args = parser.parse_args()

    schema = json.loads(args.schema.read_text(encoding="utf-8"))
    files = sorted(args.parsed_dir.glob("*.json"))
    if not files:
        print(f"ERROR: No JSON files found in {args.parsed_dir}", file=sys.stderr)
        return 1

    manifest: dict[str, Any] | None = None
    if args.raw_dir is not None:
        manifest_path = args.raw_dir / "manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    failed = 0
    for fpath in files:
        data = _load_parsed_record(fpath)
        ok, errors, warnings = validate_record(
            data,
            schema,
            audit_strict=args.audit_strict,
            raw_dir=args.raw_dir,
            manifest=manifest,
        )
        lpa = f"{data.get('lpa_code')} ({data.get('lpa_name')})"
        if not ok or (args.strict and warnings):
            failed += 1
            print(f"[FAIL] {lpa} — {fpath.name}")
            for e in errors:
                print(f"   ERROR: {e}")
            for w in warnings:
                print(f"   WARN:  {w}")
        else:
            print(f"[PASS] {lpa} — {len(data.get('transport_and_active_travel_pots', []))} transport pots")
            for w in warnings:
                print(f"   WARN:  {w}")

    print(f"\nValidated {len(files)} LPA files: {len(files) - failed} passed, {failed} failed.")
    return 1 if failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
