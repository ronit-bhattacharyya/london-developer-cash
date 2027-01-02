"""Header-aware statutory semantic classification and anomaly linting (Layer 5)."""
from __future__ import annotations

import re
from typing import Any

_MCIL_RE = re.compile(
    r"\b(?:mayoral\s+(?:cil|community\s+infrastructure\s+levy)|mcil\d?|crossrail\s+(?:cil|levy)|"
    r"elizabeth\s+line\s+(?:cil|levy)|tfl(?:\s+cil)?\s+pass\s*-?\s*through)\b",
    re.IGNORECASE,
)
_ADMIN_RE = re.compile(r"\b(?:reg(?:ulation)?\s*61|admin(?:istrative|istration)?\s+(?:expenses?|costs?|fee))\b", re.IGNORECASE)
_RETAINED_RE = re.compile(r"\b(?:retained|unspent|closing\s+balance|carried\s+forward|remaining\s+balance)\b", re.IGNORECASE)
_IN_YEAR_HDR_RE = re.compile(
    r"\b(?:in[- ]year|2025/26\s+(?:receipts?|collected|spent|expenditure)|during\s+(?:the\s+)?(?:reported|reporting)\s+year)\b",
    re.IGNORECASE,
)
_CUMULATIVE_HDR_RE = re.compile(
    r"\b(?:cumulative|any\s+year|all\s+years|prior\s+years?|brought\s+forward|closing\s+balance|retained\s+at\s+end)\b",
    re.IGNORECASE,
)
_RECEIPTS_RE = re.compile(r"\b(?:receipts?|received|collected|income)\b", re.IGNORECASE)
_SPEND_RE = re.compile(r"\b(?:spent|expenditure|applied|disbursed)\b", re.IGNORECASE)
_ALLOCATED_GROSS_RE = re.compile(r"\b(?:allocated\s+to\s+date|gross\s+allocation|allocations?)\b", re.IGNORECASE)

# Match 4-digit years only in explicit date/year/expiry contexts to avoid GBP amounts or planning refs.
_YEAR_CONTEXT_RE = re.compile(
    r"(?:"
    r"(?:deadline|expir\w*|clawback|year|date|until|before|by|end\s+of|completed?|due)\s*[:\-]?\s*(?:\d{1,2}[/-]\d{1,2}[/-])?(?<!\d)(\d{4})(?!\d)"
    r"|(?<!\d)(\d{4})-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?!\d)"
    r"|(?<!\d)(?:0[1-9]|[12]\d|3[01])[/-](?:0[1-9]|1[0-2])[/-](\d{4})(?!\d)"
    r")",
    re.IGNORECASE,
)


def classify_row_semantics(row_label: str, col_header: str = "", table_ref: str = "") -> dict[str, Any]:
    """Classify source_table_type, reporting_basis, MCIL, and Reg 61 admin using header hierarchy."""
    hdr_and_tbl = f"{col_header} {table_ref}".strip()
    combined = f"{hdr_and_tbl} {row_label}".strip()

    is_mcil = bool(_MCIL_RE.search(combined))
    is_admin = bool(_ADMIN_RE.search(combined))

    if _CUMULATIVE_HDR_RE.search(hdr_and_tbl):
        basis = "cumulative"
    elif _IN_YEAR_HDR_RE.search(hdr_and_tbl):
        basis = "in_year"
    elif _CUMULATIVE_HDR_RE.search(row_label):
        basis = "cumulative"
    elif _IN_YEAR_HDR_RE.search(row_label):
        basis = "in_year"
    else:
        basis = "unknown"

    src_type: str | None = None
    if _RETAINED_RE.search(hdr_and_tbl) or _RETAINED_RE.search(row_label):
        src_type = "remaining_balance"
    elif _SPEND_RE.search(hdr_and_tbl):
        src_type = "in_year_spend"
    elif _RECEIPTS_RE.search(hdr_and_tbl):
        src_type = "in_year_receipts"
    elif _ALLOCATED_GROSS_RE.search(hdr_and_tbl):
        src_type = "gross_allocation"

    return {
        "source_table_type": src_type,
        "reporting_basis": basis,
        "is_mcil_or_tfl_passthrough": is_mcil,
        "is_reg61_admin": is_admin,
    }


def detect_malformed_years(text: str, *, min_year: int = 1990, max_year: int = 2050) -> list[int]:
    """Detect impossible/malformed 4-digit years in date or deadline contexts."""
    bad: list[int] = []
    for match in _YEAR_CONTEXT_RE.finditer(str(text or "")):
        raw_year = next((g for g in match.groups() if g), None)
        if not raw_year:
            continue
        yr = int(raw_year)
        if yr < min_year or yr > max_year:
            if yr not in bad:
                bad.append(yr)
    return bad


def lint_record_anomalies(data: dict[str, Any]) -> list[str]:
    """Return Layer 5 semantic anomalies for malformed years and header/basis contradictions."""
    issues: list[str] = []
    for idx, pot in enumerate(data.get("transport_and_active_travel_pots") or []):
        cit = pot.get("citation") or {}
        deadline = str(pot.get("clawback_deadline") or "")
        for yr in detect_malformed_years(f"deadline {deadline}" if deadline else ""):
            issues.append(f"pot[{idx}]: malformed clawback_deadline year {yr}")
        text_blob = f"{pot.get('description') or ''} {cit.get('verbatim_row_label') or ''}"
        for yr in detect_malformed_years(text_blob):
            issues.append(f"pot[{idx}]: malformed year {yr} in pot text/citation")

        col_hdr = str(cit.get("col_header") or "")
        if col_hdr:
            sem = classify_row_semantics(str(cit.get("verbatim_row_label") or ""), col_hdr, str(cit.get("table_ref") or ""))
            if sem["is_mcil_or_tfl_passthrough"]:
                issues.append(f"pot[{idx}]: header/row classifies as MCIL/TfL pass-through")

    for sec_name, sec in (("cil", data.get("cil_schedule_2_para_1") or {}), ("s106", data.get("s106_schedule_2_para_3") or {})):
        for key, obj in sec.items():
            if not isinstance(obj, dict) or "amount_gbp" not in obj:
                continue
            cit = obj.get("citation") or {}
            col_hdr = str(cit.get("col_header") or "")
            if not col_hdr:
                continue
            sem = classify_row_semantics(str(cit.get("verbatim_row_label") or ""), col_hdr, str(cit.get("table_ref") or ""))
            declared = obj.get("reporting_basis")
            inferred = sem["reporting_basis"]
            if declared in ("in_year", "cumulative") and inferred in ("in_year", "cumulative") and declared != inferred:
                issues.append(f"{sec_name}.{key}: reporting_basis='{declared}' contradicts column header ('{col_hdr}') -> '{inferred}'")
    return issues
