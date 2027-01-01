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


def _citation_label_supports_pot_status(status: str, label: str) -> bool:
    """Require the cited row label itself to support the pot's lifecycle status without contradictions."""
    folded = re.sub(r"\s+", " ", label.casefold())
    if status == "unverified":
        return True
    if status == "allocated_unspent":
        if re.search(r"\bunallocated\b|\bnot\s+(?:yet\s+)?allocated\b", folded):
            return False
        has_allocation = bool(re.search(r"\b(?:allocated|allocation|commissioned)\b", folded))
        has_unspent_measure = bool(re.search(r"\b(?:unspent|not\s+(?:yet\s+)?spent)\b", folded))
        has_contradictory_spend = bool(re.search(r"(?<!un)\bspent\b|\bexpenditure\b", folded)) and not has_unspent_measure
        return has_allocation and has_unspent_measure and not has_contradictory_spend
    if status == "unallocated":
        if re.search(r"\b(?:spent|expenditure)\b", folded):
            return False
        return bool(re.search(r"\bunallocated\b", folded))
    if status == "secured_not_received":
        has_not_received = bool(re.search(r"\b(?:not\s+(?:yet\s+)?received|unreceived|to\s+be\s+provided|secured\s+agreement)\b", folded))
        without_negated_receipt = re.sub(r"\bnot\s+(?:yet\s+)?received\b|\bunreceived\b", "", folded)
        has_contradictory_receipt = bool(re.search(r"\b(?:received|collected|paid|spent)\b", without_negated_receipt))
        if has_contradictory_receipt:
            return False
        return bool(re.search(r"\bsecured\b", folded)) and has_not_received
    if status == "spent_in_year":
        has_spend = bool(re.search(r"\b(?:spent|spend|expenditure)\b", folded))
        in_year = bool(
            re.search(
                r"\b(?:during|in)\s+(?:the\s+)?(?:reported|reporting)\s+year\b|\bcurrent year\b|"
                r"\bin[- ]year\b|\b(?:during|in)\s+(?:the\s+)?2025/26(?:\s+year)?\b|"
                r"\b1\s+april\s+2025\s+(?:to|through|[-–])\s+31\s+march\s+2026\b",
                folded,
            )
        )
        prior_or_cumulative = bool(
            re.search(r"\b(?:prior|previous|cumulative|all years|to date|since|2024/25|2023/24)\b", folded)
        )
        explicitly_unspent = bool(
            re.search(r"\b(?:unspent|not\s+(?:yet\s+)?spent|not\s+yet\s+expended|allocated\s+but\s+not\s+spent)\b", folded)
        )
        negated_spend = bool(
            re.search(
                r"\bno\s+(?:spend|spending|expenditure)\b|\b(?:spend|spending|expenditure)\s+(?:did\s+not|was\s+not|were\s+not)\s+occur\b|\bwithout\s+(?:any\s+)?(?:spend|spending|expenditure)\b",
                folded,
            )
        )
        forecast_or_budget = bool(re.search(r"\b(?:budgeted|forecast|projected|planned|proposed|expected)\b", folded))
        return (
            has_spend
            and in_year
            and not prior_or_cumulative
            and not explicitly_unspent
            and not negated_spend
            and not forecast_or_budget
        )
    return False


def _citation_label_supports_borough_cil(label: str, table_ref: str | None = None) -> bool:
    row = re.sub(r"\s+", " ", label.casefold())
    table = re.sub(r"\s+", " ", str(table_ref or "").casefold())
    folded = f"{row} {table}"
    if re.search(r"\b(?:mcil\d*|mayoral|tfl|crossrail|elizabeth\s+line|pass[ -]?through)\b", folded):
        return False
    if re.search(r"\b(?:opening|combined|prior|previous|cumulative|2024/25|2023/24|to date)\b", folded):
        return False
    borough_scope_in_row = bool(re.search(r"\b(?:borough\s+cil|bcil)\b", row))
    borough_scope_in_table = bool(re.search(r"\b(?:borough\s+cil|bcil)\b", table))
    closing_measure = bool(
        re.search(
            r"\b(?:closing\s+balance|year[- ]end\s+balance|balance\s+at\s+(?:the\s+)?(?:end of the year|year[- ]end|31 march 2026))\b",
            row,
        )
    )
    current_period = bool(re.search(r"\b2025/26\b|\b31\s+march\s+2026\b", f"{row} {table}"))
    return borough_scope_in_row and borough_scope_in_table and closing_measure and current_period


def _citation_supports_funding_stream(funding_stream: str, label: str, table_ref: str | None = None) -> bool:
    """Require the cited row and its table context to positively identify one funding stream."""
    row = re.sub(r"\s+", " ", label.casefold())
    table = re.sub(r"\s+", " ", str(table_ref or "").casefold())
    combined = f"{row} {table}"
    if re.search(r"\b(?:mcil\d*|mayoral|tfl|pass[ -]?through|crossrail|elizabeth\s+line|combined|mixed)\b", combined):
        return False
    if funding_stream == "Borough_CIL":
        if re.search(r"\b(?:s106|section\s+106|ncil|neighbou?rhood\s+cil|neighbou?rhood)\b", combined):
            return False
        return bool(re.search(r"\b(?:borough\s+cil|bcil)\b", row) and re.search(r"\b(?:borough\s+cil|bcil)\b", table))
    if funding_stream == "Neighbourhood_CIL":
        if re.search(r"\b(?:s106|section\s+106|borough\s+cil|bcil)\b", combined):
            return False
        pattern = r"\bncil\b|\bneighbou?rhood\s+cil\b|\breg(?:ulation)?\s*59f\b"
        return bool(re.search(pattern, row) and re.search(pattern, table))
    if funding_stream == "S106":
        if re.search(r"\b(?:borough\s+cil|bcil|ncil|neighbou?rhood\s+cil)\b", combined):
            return False
        pattern = r"\bs106\b|\bsection\s+106\b"
        return bool(re.search(pattern, row) and re.search(pattern, table))
    if funding_stream == "S278":
        pattern = r"\bs278\b|\bsection\s+278\b"
        return bool(re.search(pattern, row) and re.search(pattern, table))
    if funding_stream == "Local_CIL":
        pattern = r"\b(?:borough|local)\s+cil\b|\b(?:bcil|scil)\b"
        return bool(re.search(pattern, row) and re.search(pattern, table))
    return False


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
        if data.get("transport_and_active_travel_pots"):
            errors.append("missing_2025_26 LPA must not contain fabricated 2025/26 transport pots")
        return len(errors) == 0, errors, warnings

    cil = data.get("cil_schedule_2_para_1") or {}
    s106 = data.get("s106_schedule_2_para_3") or {}
    recon = data.get("reconciliation_checks") or {}
    recon_flags = [str(f) for f in (recon.get("flags") or [])]
    flags_blob = " ".join(recon_flags).lower()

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

            table_ref = str(cit.get("table_ref") or "")
            if table_ref and _label_token_overlap(table_ref, page_text) < 0.8:
                emit_audit(
                    f"[H1.2] {path}: table_ref ('{table_ref}') is not supported by the cited source page {pnum}"
                )

            if path == "cil.total_unspent_borough_cil_gbp" and not re.search(
                r"\b(?:unspent|remaining|balance|retained)\b", lbl, re.IGNORECASE
            ):
                emit_audit(
                    f"[H1.2] {path}: cited row label does not identify an unspent, remaining, retained, or balance measure"
                )
            if path == "cil.total_unspent_borough_cil_gbp" and not _citation_label_supports_borough_cil(
                lbl, str(cit.get("table_ref") or "")
            ):
                emit_audit(f"[H1.2] {path}: cited row label does not establish a Borough CIL balance")
            if path.startswith("pot[") and not _citation_label_supports_pot_status(str(obj.get("status") or ""), lbl):
                emit_audit(f"[H1.2] {path}: cited row label does not support pot status '{obj.get('status')}'")
            if path.startswith("pot[") and not _citation_supports_funding_stream(
                str(obj.get("funding_stream") or ""), lbl, str(cit.get("table_ref") or "")
            ):
                emit_audit(
                    f"[H1.2] {path}: cited row/table contradicts funding_stream '{obj.get('funding_stream')}' or references Mayoral/TfL pass-through"
                )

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
        data = json.loads(fpath.read_text(encoding="utf-8"))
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
