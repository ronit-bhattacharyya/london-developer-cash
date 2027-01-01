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

BeautifulSoup: Any = None
try:
    from bs4 import BeautifulSoup as _BeautifulSoup
    BeautifulSoup = _BeautifulSoup
except ImportError:
    pass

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
_TABLE_BREAK = "__TABLE_BOUNDARY__"
_PAGE_BREAK = "__PAGE_CONTEXT_BOUNDARY__"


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
    table_depth = 0

    def _walk(elem: ET.Element) -> None:
        nonlocal cur_page, prev_was_explicit_br, table_depth
        tag = elem.tag
        is_table = tag == f"{OOXML_W_NS}tbl"
        if is_table:
            table_depth += 1
            pages.setdefault(cur_page, []).append(_TABLE_BREAK + "\n")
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

        if tag == f"{OOXML_W_NS}tc":
            pages.setdefault(cur_page, []).append("\t")
        elif tag == f"{OOXML_W_NS}tr":
            pages.setdefault(cur_page, []).append("\n")
        elif tag == f"{OOXML_W_NS}p":
            pages.setdefault(cur_page, []).append(" " if table_depth else "\n")
        if is_table:
            pages.setdefault(cur_page, []).append(_TABLE_BREAK + "\n")
            table_depth -= 1

    _walk(body)
    return {
        pno: re.sub(r" +", " ", re.sub(r"[ \t]*\n[ \t]*", "\n", "".join(chunks))).strip()
        for pno, chunks in pages.items()
    }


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
            block_names = ["p", "li", "h1", "h2", "h3", "h4", "div", "section", "article", "blockquote"]
            lines: list[str] = []

            def _flush_prose(parts: list[str]) -> None:
                value = re.sub(r"\s+", " ", " ".join(part.strip() for part in parts if part.strip())).strip()
                if value:
                    lines.append(value)

            def _walk_html(element: Any) -> None:
                name = getattr(element, "name", None)
                if name == "table":
                    lines.append(_TABLE_BREAK)
                    active_rowspans: dict[int, tuple[str, int]] = {}
                    for row in element.find_all("tr"):
                        if row.find_parent("table") is not element:
                            continue
                        cells = row.find_all(["th", "td"], recursive=False)
                        expanded: dict[int, str] = {}
                        for column, (value, rows_remaining) in list(active_rowspans.items()):
                            expanded[column] = value
                            if rows_remaining <= 1:
                                del active_rowspans[column]
                            else:
                                active_rowspans[column] = (value, rows_remaining - 1)
                        next_column = 0
                        nested_tables: list[Any] = []
                        for cell in cells:
                            while next_column in expanded:
                                next_column += 1
                            cell_parts: list[str] = []
                            for descendant in cell.children:
                                if getattr(descendant, "name", None) == "table":
                                    nested_tables.append(descendant)
                                elif isinstance(descendant, str):
                                    cell_parts.append(str(descendant))
                                elif getattr(descendant, "name", None) not in {"script", "style", "noscript"}:
                                    for sub in descendant.descendants:
                                        if getattr(sub, "name", None) == "table" and sub not in nested_tables:
                                            nested_tables.append(sub)
                                    cell_parts.append(
                                        " ".join(
                                            str(t).strip()
                                            for t in descendant.find_all(string=True)
                                            if t.find_parent("table") is element
                                            and t.parent.name not in {"script", "style", "noscript"}
                                        )
                                    )
                            value = re.sub(r"\s+", " ", " ".join(p.strip() for p in cell_parts if p.strip())).strip()
                            try:
                                colspan = min(100, max(1, int(cell.get("colspan", 1))))
                                rowspan = min(100, max(1, int(cell.get("rowspan", 1))))
                            except (TypeError, ValueError):
                                colspan = rowspan = 1
                            for column in range(next_column, next_column + colspan):
                                expanded[column] = value
                                if rowspan > 1:
                                    active_rowspans[column] = (value, rowspan - 1)
                            next_column += colspan
                        values = [expanded.get(column, "") for column in range(max(expanded, default=-1) + 1)]
                        value = "\t".join(values) if values else row.get_text(" ", strip=True)
                        if value.strip():
                            lines.append(value)
                        for nt in nested_tables:
                            _walk_html(nt)
                    lines.append(_TABLE_BREAK)
                    return
                if name in block_names and element.find_parent("table") is None:
                    parts: list[str] = []
                    for child in element.children:
                        child_name = getattr(child, "name", None)
                        if isinstance(child, str):
                            parts.append(str(child))
                        elif child_name == "table" or child_name in block_names:
                            _flush_prose(parts)
                            parts = []
                            _walk_html(child)
                        elif child_name not in {"script", "style", "noscript"}:
                            parts.append(child.get_text(" ", strip=True))
                    _flush_prose(parts)
                    return
                for child in getattr(element, "children", []):
                    _walk_html(child)

            _walk_html(soup)
            return {"all": "\n".join(lines)}
        plain = re.sub(r"(?i)</(?:td|th)\s*>", "\t", raw_html)
        plain = re.sub(r"(?i)</(?:tr|p|li|h[1-6])\s*>", "\n", plain)
        plain = re.sub(r"(?i)</table\s*>", f"\n{_TABLE_BREAK}\n", plain)
        plain = re.sub(r"(?i)</(?:div|section|article|blockquote)\s*>", "\n", plain)
        return {"all": re.sub(r"<[^>]+>", " ", plain)}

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
    candidates: set[str] = set()
    if abs(amount) < 1e-9:
        candidates.update({"0", "0.0", "0.00", "nil", "none"})
    else:
        magnitude = abs(amount)
        candidates.add(f"{magnitude:,.2f}")
        candidates.add(f"{magnitude:.2f}")
        # Handle PDF/DOCX typo where period is used as thousands separator (e.g. 935.598.96)
        candidates.add(f"{magnitude:,.2f}".replace(",", "."))
        candidates.add(f"{magnitude:,.2f}".replace(",", " "))

        if abs(magnitude - round(magnitude)) < 1e-6:
            ival = int(round(magnitude))
            candidates.add(f"{ival:,}")
            candidates.add(f"{ival}")
            candidates.add(f"{ival:,}".replace(",", " "))
        if abs(magnitude * 10 - round(magnitude * 10)) < 1e-6:
            candidates.add(f"{magnitude:,.1f}")
            candidates.add(f"{magnitude:.1f}")

        # Accept a rounded-million spelling only when it represents this exact stored amount.
        if magnitude >= 1000.0:
            m_val = magnitude / 1_000_000.0
            for dp in (1, 2, 3, 4):
                formatted_m = f"{m_val:.{dp}f}".rstrip("0").rstrip(".")
                if formatted_m and abs(float(formatted_m) * 1_000_000.0 - magnitude) < 0.005:
                    candidates.add(f"{formatted_m}m")

    compact_text = re.sub(r"\s+", " ", low)
    for cand in candidates:
        if cand[-1:].isalpha():
            if cand.endswith("m"):
                base = re.escape(cand[:-1].lower())
                pattern = rf"(?<![-−+£(\d,.])(?P<sign>[−-]?)\s*£?\s*{base}\s*(?:m|million)\b"
                for match in re.finditer(pattern, compact_text):
                    is_negative = match.group("sign") in {"-", "−"}
                    if (amount < 0 and is_negative) or (amount >= 0 and not is_negative):
                        return True
            elif re.search(rf"(?<![\w]){re.escape(cand.lower())}(?![\w])", compact_text):
                if cand == "none" and re.search(
                    r"\bnone\s+(?:reported|stated|available|provided|published|disclosed|applicable|known|recorded)\b",
                    compact_text,
                ):
                    continue
                if cand in {"nil", "none"} and re.search(
                    r"\b(?:not\s+reported|not\s+stated|not\s+available|no\s+data)\b",
                    compact_text,
                ):
                    continue
                return True
            continue
        escaped = re.escape(cand.lower()).replace(r"\ ", r"\s+")
        pattern = rf"(?<![-−+£(/%\d,.])(?P<sign>[−-]?)\s*(?P<currency>£?)\s*{escaped}(?![\w,/%]|\.(?=\d)|\s*(?:m|million|bn|billion)\b)"
        for match in re.finditer(pattern, compact_text):
            if not match.group("currency") and re.fullmatch(r"\d+", cand):
                continue
            if not match.group("currency") and re.search(r"\d[\d,.]*$", compact_text[: match.start()].rstrip()):
                continue
            if re.match(r"\s*%", compact_text[match.end() :]):
                continue
            is_negative = match.group("sign") in {"-", "−"}
            if (amount < 0 and is_negative) or (amount >= 0 and not is_negative):
                return True
    return False


def _citation_row_contains(
    label: str,
    amount: float,
    page_text: str,
    *,
    allow_pdf_wrap: bool = False,
    reporting_basis: str | None = None,
    expected_funding_stream: str | None = None,
    expected_status: str | None = None,
    expected_measure: str | None = None,
    reporting_year: str | None = None,
) -> bool:
    """Require exact cited label tokens and amount in one row, or a numeric-only PDF wrap."""
    lines = [
        line.strip()
        if line.strip() in {_TABLE_BREAK, _PAGE_BREAK}
        else "\t".join(re.sub(r"\s+", " ", cell).strip() for cell in line.split("\t"))
        for line in page_text.splitlines()
        if line.strip()
    ]
    if not lines:
        lines = [re.sub(r"\s+", " ", page_text).strip()]

    def _funding_scope_matches(evidence: str) -> bool:
        if expected_funding_stream is None:
            return True
        folded = evidence.casefold()
        mayoral_terms = r"\b(?:mcil\d*|mayoral|tfl|crossrail|elizabeth\s+line|pass[ -]?through)\b"
        if expected_funding_stream in {"Borough_CIL", "Neighbourhood_CIL", "Local_CIL"} and re.search(
            mayoral_terms, folded
        ):
            return False
        if expected_funding_stream == "S106" and re.search(
            r"\b(?:mcil\d*|mayoral|crossrail|elizabeth\s+line)\b", folded
        ):
            return False
        if expected_funding_stream == "Borough_CIL":
            return bool(
                re.search(
                    r"\b(?:borough|local|authority|council|strategic)\b.{0,48}\bcil\b|\bcil\b.{0,48}\b(?:borough|local|authority|council|strategic)\b|\bscil\b|\bcity of london\b.{0,48}\bcil\b",
                    folded,
                )
            )
        if expected_funding_stream == "Neighbourhood_CIL":
            return bool(re.search(r"\bncil\b|\bneighbou?rhood\b.{0,48}\bcil\b|\bcil\b.{0,48}\bneighbou?rhood\b", folded))
        if expected_funding_stream == "Mayoral_CIL":
            return bool(re.search(r"\bmcil\d*\b|\bmayoral\s+cil\b", folded))
        if expected_funding_stream == "S106":
            return bool(re.search(r"\bs106\b|\bsection\s+106\b|planning\s+obligations?", folded))
        if expected_funding_stream == "S278":
            return bool(re.search(r"\bs278\b|\bsection\s+278\b", folded))
        if expected_funding_stream == "Local_CIL":
            return bool(
                re.search(
                    r"\b(?:borough|local|authority|council|strategic|ncil|neighbou?rhood)\b.{0,48}\bcil\b"
                    r"|\bcil\b.{0,48}\b(?:borough|local|authority|council|strategic|ncil|neighbou?rhood)\b"
                    r"|\bscil\b|\bncil\b",
                    folded,
                )
            )
        return bool(re.search(r"\bcil\b|community infrastructure levy", folded))

    def _status_matches(evidence: str) -> bool:
        if expected_status in {None, "unverified"}:
            return True
        folded = re.sub(r"\s+", " ", evidence.casefold())
        if expected_status == "allocated_unspent":
            has_allocation = bool(re.search(r"\b(?:allocated|allocation|commissioned)\b", folded))
            has_unspent_measure = bool(
                re.search(r"\b(?:unspent|not\s+spent|remaining|balance|retained)\b", folded)
            )
            return has_allocation and has_unspent_measure
        if expected_status == "unallocated":
            return bool(re.search(r"\bunallocated\b|\bpipeline\b", folded))
        if expected_status == "secured_not_received":
            has_secured = bool(re.search(r"\bsecured\b", folded))
            has_not_received = bool(
                re.search(
                    r"\b(?:not\s+received|yet\s+to\s+be\s+received|secured\s+agreement|contributions?\s+secured|secured\s+(?:in|during)\s+\d{4}/\d{2,4})\b",
                    folded,
                )
            )
            has_received = bool(re.search(r"\breceived\b", folded))
            return has_secured and has_not_received and (not has_received or bool(re.search(r"\bnot\s+received\b", folded)))
        if expected_status == "spent_in_year":
            has_spend = bool(re.search(r"\b(?:spent|spend|expenditure|transferred)\b", folded))
            explicitly_unspent = bool(re.search(r"\b(?:unspent|not\s+spent|allocated\s+but\s+not\s+spent)\b", folded))
            return has_spend and not explicitly_unspent
        return False

    def _measure_matches(evidence: str) -> bool:
        if expected_measure is None:
            return True
        folded = re.sub(r"\s+", " ", evidence.casefold())
        if expected_measure == "unspent_balance":
            return bool(re.search(r"\b(?:unspent|remaining|balance|retained|not\s+spent)\b", folded))
        if expected_measure == "allocated_unspent":
            return bool(
                re.search(r"\b(?:allocated|allocation|allocations)\b", folded)
                and re.search(r"\b(?:unspent|remaining|balance|retained|not\s+spent)\b", folded)
            )
        if expected_measure == "expenditure":
            return bool(re.search(r"\b(?:spent|spend|expenditure|admin(?:istration)?|expenses?|monitoring|applied|used)\b", folded))
        if expected_measure == "receipts":
            return bool(re.search(r"\b(?:received|receipts?|collected|income)\b", folded))
        return False

    def _amount_clause(evidence: str) -> str:
        clauses = re.split(r"(?<=[;!?])\s+|(?<=\.)\s+|;\s*", evidence)
        matching = [clause for clause in clauses if _amount_appears_on_page(amount, clause)]
        return " ".join(matching) if matching else evidence

    def _local_context_before(line_idx: int) -> str:
        boundary = max(
            (idx for idx, prior_line in enumerate(lines[:line_idx]) if prior_line in {_TABLE_BREAK, _PAGE_BREAK}),
            default=-1,
        )
        if boundary < 0 or lines[boundary] != _TABLE_BREAK:
            return ""
        previous_boundary = max(
            (idx for idx, prior_line in enumerate(lines[:boundary]) if prior_line in {_TABLE_BREAK, _PAGE_BREAK}),
            default=-1,
        )
        context_lines = lines[max(previous_boundary + 1, boundary - 3, 0) : boundary]
        return " " if any("\t" in line for line in context_lines) else " ".join(context_lines)

    def _amount_column_matches(row_idx: int, row: str) -> bool:
        cells = row.split("\t")
        normalized_row = re.sub(
            r"\b(?:before|prior|previous)\s+(?:to\s+)?(?:the\s+)?reported year\b",
            "prior year",
            row.lower().replace("-", " "),
        )
        year_pattern = r"20\d{2}/(?:20)?\d{2}"
        if reporting_year:
            m_yr = re.match(r"^(20\d{2})\s*[-/]\s*(?:20)?(\d{2})$", reporting_year.strip())
            if m_yr:
                year_pattern = rf"{m_yr.group(1)}\s*[-/]\s*(?:20)?{m_yr.group(2)}"
        current_re = rf"\b(current|in year|reported year|reporting year|reported period|reporting period|{year_pattern})\b"
        row_current = bool(re.search(current_re, normalized_row))
        row_prior = bool(re.search(r"\b(prior|previous|cumulative|all years|to date)\b", normalized_row))
        cumulative_end_balance = reporting_basis == "cumulative" and bool(
            re.search(
                r"\b(?:retained|remaining|balance|not been allocated)\b.{0,120}\b(?:at\s+the\s+)?end of (?:the )?(?:reported|reporting) year\b"
                r"|\bend of (?:the )?(?:reported|reporting) year\b.{0,120}\b(?:retained|remaining|balance|not been allocated)\b",
                normalized_row,
            )
        )
        if row_current and row_prior and "\t" not in row:
            in_year_allocation = reporting_basis == "in_year" and bool(
                re.search(
                    r"\b(?:allocated|allocation|spent|expenditure|transferred|used)\b.{0,80}\b(?:current|reported year|reported period|reporting year|2025/26)\b"
                    r"|\b(?:current|reported year|reported period|reporting year|2025/26)\b.{0,80}\b(?:allocated|allocation|spent|expenditure|transferred|used)\b",
                    normalized_row,
                )
            )
            if not in_year_allocation and not cumulative_end_balance:
                return False
        if reporting_basis == "in_year" and row_prior and not row_current:
            return False
        if reporting_basis == "cumulative" and row_current and not row_prior and not cumulative_end_balance:
            return False

        def _has_competing_amounts(cell: str) -> bool:
            currency_values = re.findall(
                r"£\s*[−-]?\s*(?:\d{1,3}(?:[ ,]\d{3})+|\d+)(?:\.\d{1,2})?(?:\s*(?:m|million|bn|billion))?",
                cell,
                re.IGNORECASE,
            )
            remainder = re.sub(
                r"£\s*[−-]?\s*(?:\d{1,3}(?:[ ,]\d{3})+|\d+)(?:\.\d{1,2})?(?:\s*(?:m|million|bn|billion))?",
                " ",
                cell,
                flags=re.IGNORECASE,
            )
            plain_values = re.findall(
                r"(?<![\w/])(?:\d{1,3}(?:[ ,]\d{3})+|\d+\.\d{2})(?![\w/])",
                remainder,
            )
            return len(currency_values) + len(plain_values) > 1

        if len(cells) == 1:
            single_row_evidence = f"{label} {_amount_clause(cells[0])}"
            if expected_funding_stream in {"Local_CIL", "S106"} and not re.search(
                r"\bcil\b|community infrastructure levy|\bs106\b|section\s+106",
                single_row_evidence,
                re.IGNORECASE,
            ):
                single_row_evidence += " " + _local_context_before(row_idx)
            if (
                not _funding_scope_matches(single_row_evidence)
                or not _status_matches(single_row_evidence)
                or not _measure_matches(single_row_evidence)
            ):
                return False
            if not _has_competing_amounts(cells[0]):
                return True
            if not _amount_appears_on_page(amount, label):
                return False
            return any(
                _amount_appears_on_page(amount, clause) and _label_token_overlap(label, clause) == 1.0
                for clause in re.split(r"(?<=[;!?])\s+|(?<=\.)\s+|;\s*", cells[0])
            )
        amount_cells = [
            idx for idx, cell in enumerate(cells) if _amount_appears_on_page(amount, cell) and not _has_competing_amounts(cell)
        ]
        if not amount_cells:
            return False

        header_cells = [""] * len(cells)
        table_start = max(
            (idx for idx, prior_line in enumerate(lines[:row_idx]) if prior_line in {_TABLE_BREAK, _PAGE_BREAK}),
            default=-1,
        )
        header_start = table_start + 1 if table_start >= 0 else max(0, row_idx - 20)
        first_data_row = next(
            (
                idx
                for idx in range(header_start, row_idx)
                if lines[idx] not in {_TABLE_BREAK, _PAGE_BREAK}
                and any(
                    re.search(r"£\s*\d|\b\d{1,3}(?:[ ,]\d{3})+(?:\.\d+)?\b|\b\d+\.\d{2}\b(?!\s*%)", cell)
                    for cell in lines[idx].split("\t")
                )
            ),
            row_idx,
        )
        for prior_line in lines[header_start:first_data_row]:
            if prior_line in {_TABLE_BREAK, _PAGE_BREAK}:
                break
            prior_cells = prior_line.split("\t")
            if len(prior_cells) == len(cells):
                header_cells = [f"{old} {new}" for old, new in zip(header_cells, prior_cells, strict=True)]
        label_is_mayoral = bool(re.search(r"\b(mcil\d*|mayoral)\b", label, re.IGNORECASE))
        label_is_borough = bool(re.search(r"\bborough\b", label, re.IGNORECASE))
        compatible_amount_cells: list[int] = []
        prior_table_boundary = max(
            (idx for idx, prior_line in enumerate(lines[:table_start]) if prior_line in {_TABLE_BREAK, _PAGE_BREAK}),
            default=-1,
        )
        if table_start >= 0 and lines[table_start] == _PAGE_BREAK:
            table_context_lines: list[str] = []
        else:
            table_context_start = max(prior_table_boundary + 1, table_start - 3, 0)
            table_context_lines = lines[table_context_start:table_start] if table_start >= 0 else []
        table_context = " ".join(table_context_lines) if not any("\t" in line for line in table_context_lines) else ""
        has_funding_header = any(
            re.search(
                r"\b(?:mcil\d*|mayoral|tfl|crossrail|elizabeth\s+line|pass[ -]?through|borough|local|authority|council|ncil|neighbou?rhood|s106|section\s+106|s278|section\s+278)\b",
                header,
                re.IGNORECASE,
            )
            for header in header_cells
        )
        for idx in amount_cells:
            header = header_cells[idx]
            column_is_mayoral = bool(re.search(r"\b(mcil\d*|mayoral|tfl|crossrail|elizabeth\s+line|pass[ -]?through)\b", header, re.IGNORECASE))
            column_is_borough = bool(re.search(r"\bborough\b", header, re.IGNORECASE))
            column_is_neighbourhood = bool(re.search(r"\bncil\b|\bneighbou?rhood\b", header, re.IGNORECASE))
            column_is_s106 = bool(re.search(r"\bs106\b|\bsection\s+106\b", header, re.IGNORECASE))
            column_is_s278 = bool(re.search(r"\bs278\b|\bsection\s+278\b", header, re.IGNORECASE))
            if expected_funding_stream in {"Borough_CIL", "Neighbourhood_CIL", "Local_CIL"} and column_is_mayoral:
                continue
            if expected_funding_stream == "Borough_CIL" and (column_is_neighbourhood or column_is_s106):
                continue
            if expected_funding_stream == "Neighbourhood_CIL" and (column_is_borough or column_is_s106):
                continue
            if expected_funding_stream == "S106" and (column_is_borough or column_is_neighbourhood or column_is_mayoral):
                continue
            if expected_funding_stream == "Mayoral_CIL" and not column_is_mayoral:
                continue
            if expected_funding_stream == "S278" and not column_is_s278:
                continue
            if expected_funding_stream is None and column_is_mayoral and (not label_is_mayoral or label_is_borough):
                continue
            if expected_funding_stream is None and column_is_borough and label_is_mayoral:
                continue
            explicit_header_scope = bool(
                re.search(
                    r"\b(?:mcil\d*|mayoral|tfl|crossrail|elizabeth\s+line|pass[ -]?through|borough|local|authority|council|ncil|neighbou?rhood|s106|section\s+106|s278|section\s+278)\b",
                    header,
                    re.IGNORECASE,
                )
            )
            column_evidence = f"{header} {cells[idx]}" if explicit_header_scope else f"{label} {cells[idx]} {header}"
            if expected_funding_stream in {"Borough_CIL", "Neighbourhood_CIL", "Mayoral_CIL", "S106", "S278", "Local_CIL"}:
                if not _funding_scope_matches(column_evidence):
                    continue
            if expected_funding_stream == "Local_CIL" and has_funding_header:
                column_has_local_scope = bool(
                    re.search(
                        r"\b(?:borough|local|authority|council|strategic|ncil|neighbou?rhood)\b.{0,48}\bcil\b"
                        r"|\bcil\b.{0,48}\b(?:borough|local|authority|council|strategic|ncil|neighbou?rhood)\b",
                        column_evidence,
                        re.IGNORECASE,
                    )
                )
                if not column_has_local_scope:
                    continue
            status_cells = [
                cells[status_idx]
                for status_idx, status_header in enumerate(header_cells)
                if status_idx != idx
                and re.search(r"\b(?:status|condition)\b", status_header, re.IGNORECASE)
                and not _has_competing_amounts(cells[status_idx])
                and not re.search(r"£\s*\d|\b\d{1,3}(?:[ ,]\d{3})+(?:\.\d{2})?\b", cells[status_idx])
            ]
            # Allow pure text (non-monetary) sibling status cells on headerless rows (never another amount column)
            if not status_cells and expected_status not in {None, "unverified"}:
                status_cells.extend(
                    cell
                    for status_idx, cell in enumerate(cells)
                    if status_idx != idx
                    and not re.search(r"£\s*\d|\b\d{1,3}(?:[ ,]\d{3})+(?:\.\d{2})?\b", cell)
                    and _status_matches(cell)
                )
            status_evidence = f"{label} {cells[idx]} {header} {' '.join(status_cells)}"
            measure_evidence = f"{label} {header} {cells[idx]}"
            if not _status_matches(status_evidence) or not _measure_matches(measure_evidence):
                continue
            compatible_amount_cells.append(idx)
        if not compatible_amount_cells:
            return False
        if reporting_basis not in {"in_year", "cumulative"}:
            return True
        expected_columns: list[int] = []
        for idx, header in enumerate(header_cells):
            normalized_header = header.lower().replace("-", " ")
            current = bool(re.search(current_re, normalized_header))
            prior = bool(re.search(r"\b(prior|previous|cumulative|all years|to date)\b", normalized_header))
            if current != prior and ((reporting_basis == "in_year" and current) or (reporting_basis == "cumulative" and prior)):
                expected_columns.append(idx)
        if expected_columns:
            return any(idx in compatible_amount_cells for idx in expected_columns)

        has_explicit_basis = any(
            re.search(
                rf"\b(current|in year|reported year|reporting year|reported period|reporting period|{year_pattern}|prior|previous|cumulative|all years|to date)\b",
                re.sub(r"[-–—]", " ", header.lower()),
            )
            for header in header_cells
        )
        if has_explicit_basis:
            return False
        table_context = re.sub(
            r"\b(?:prior|previous)\s+to\s+(?:the\s+)?(?:reported|reporting)\s+period\b",
            "prior period",
            table_context,
            flags=re.IGNORECASE,
        )
        context_sentences = re.split(r"(?<=[.!?])\s+", table_context)
        latest_context_sentence = context_sentences[-1] if context_sentences else table_context
        prior_context_text = " ".join(context_sentences[-2:]) if context_sentences else table_context
        context_current = bool(
            re.search(
                current_re,
                latest_context_sentence,
                re.IGNORECASE,
            )
        )
        context_prior = bool(
            re.search(r"\b(prior|previous|cumulative|all years|to date)\b", latest_context_sentence, re.IGNORECASE)
            or (
                re.search(r"\bunallocated\b", latest_context_sentence, re.IGNORECASE)
                and re.search(r"\b(prior|previous|cumulative|all years|to date)\b", prior_context_text, re.IGNORECASE)
            )
        )
        if context_current or context_prior:
            if reporting_basis == "in_year" and context_current and not context_prior:
                return bool(compatible_amount_cells)
            if reporting_basis == "cumulative" and context_prior and not context_current:
                return bool(compatible_amount_cells)
            return False
        # Accept when the row itself states unambiguous matching period/basis evidence
        if reporting_basis == "in_year" and row_current and not row_prior:
            return True
        if reporting_basis == "cumulative" and row_prior and not row_current:
            return True
        # Require positive period/basis evidence rather than accepting undated single-amount rows.
        return False

    def _label_spans_lines(*parts: str) -> bool:
        stopwords = {"the", "and", "for", "from", "with", "that", "this", "which", "were", "was"}
        label_tokens = [token for token in re.findall(r"[a-z0-9]{3,}", label.lower()) if token not in stopwords]
        part_tokens = [
            [token for token in re.findall(r"[a-z0-9]{3,}", part.lower()) if token not in stopwords]
            for part in parts
        ]
        combined = [token for tokens in part_tokens for token in tokens]
        boundaries: list[int] = []
        running = 0
        for tokens in part_tokens[:-1]:
            running += len(tokens)
            boundaries.append(running)
        return any(
            combined[start : start + len(label_tokens)] == label_tokens
            and any(start < boundary < start + len(label_tokens) for boundary in boundaries)
            for start in range(max(0, len(combined) - len(label_tokens) + 1))
        )

    def _label_tokens_at_boundary(text: str, *, at_end: bool) -> bool:
        stopwords = {"the", "and", "for", "from", "with", "that", "this", "which", "were", "was"}
        label_tokens = [token for token in re.findall(r"[a-z0-9]{3,}", label.lower()) if token not in stopwords]
        text_tokens = [token for token in re.findall(r"[a-z0-9]{3,}", text.lower()) if token not in stopwords]
        if not label_tokens or len(text_tokens) < len(label_tokens):
            return False
        boundary_tokens = text_tokens[-len(label_tokens) :] if at_end else text_tokens[: len(label_tokens)]
        return boundary_tokens == label_tokens

    for row_idx, line in enumerate(lines):
        if (
            _amount_appears_on_page(amount, line)
            and (
                _label_token_overlap(label, line) == 1.0
                or (
                    "\t" not in line
                    and _amount_appears_on_page(amount, label)
                    and any(
                        _amount_appears_on_page(amount, sentence)
                        and _label_token_overlap(label, sentence) == 1.0
                        for sentence in re.split(r"(?<=[.!?])\s+", line)
                    )
                )
            )
            and _amount_column_matches(row_idx, line)
        ):
            return True
    if allow_pdf_wrap:
        for idx, line in enumerate(lines):
            numeric_tokens = re.findall(
                r"(?<![\w])(?:£\s*)?[−-]?(?:\d{1,3}(?:[ ,]\d{3})+|\d+)(?:\.\d+)?(?:\s*m)?\b",
                line,
                re.IGNORECASE,
            )
            if line not in {_TABLE_BREAK, _PAGE_BREAK} and not re.search(r"[a-z]{3,}", line, re.IGNORECASE) and len(numeric_tokens) == 1 and _amount_appears_on_page(amount, line):
                nearby_context = " ".join(lines[max(0, idx - 2) : idx] + lines[idx + 1 : idx + 3])
                nearby_current = bool(re.search(r"\b(current|in year|reported year|reporting year|reporting period|2025/26)\b", nearby_context, re.IGNORECASE))
                nearby_prior = bool(re.search(r"\b(prior|previous|cumulative|all years|to date)\b", nearby_context, re.IGNORECASE))
                if nearby_current and nearby_prior:
                    continue
                for width in range(1, 7):
                    prior_labels = lines[idx - width : idx] if idx >= width else []
                    next_labels = lines[idx + 1 : idx + width + 1]
                    prior_is_text = prior_labels and all(
                        part not in {_TABLE_BREAK, _PAGE_BREAK} and re.search(r"[a-z]{3,}", part, re.IGNORECASE)
                        for part in prior_labels
                    )
                    next_is_text = len(next_labels) == width and all(
                        part not in {_TABLE_BREAK, _PAGE_BREAK} and re.search(r"[a-z]{3,}", part, re.IGNORECASE)
                        for part in next_labels
                    )
                    prior_context = " ".join(prior_labels)
                    next_context = " ".join(next_labels)
                    prior_basis_ok = not any(boundary in prior_labels for boundary in (_TABLE_BREAK, _PAGE_BREAK)) and _amount_column_matches(idx, f"{prior_context} {line}")
                    next_basis_ok = not any(boundary in next_labels for boundary in (_TABLE_BREAK, _PAGE_BREAK)) and _amount_column_matches(idx, f"{line} {next_context}")
                    has_amount = re.compile(r"£\s*\d|\b\d{1,3}(?:[ ,]\d{3})+(?:\.\d+)?\b|\b\d+\.\d{2}\b")
                    prior_spans_label = width == 1 or _label_spans_lines(*prior_labels) or (
                        _label_tokens_at_boundary(prior_context, at_end=True)
                        and not any(has_amount.search(part) for part in prior_labels)
                    )
                    next_spans_label = width == 1 or _label_spans_lines(*next_labels) or (
                        _label_tokens_at_boundary(next_context, at_end=False)
                        and not any(has_amount.search(part) for part in next_labels)
                    )
                    prior_matches = prior_is_text and prior_spans_label and prior_basis_ok and _label_tokens_at_boundary(prior_context, at_end=True)
                    next_matches = next_is_text and next_spans_label and next_basis_ok and _label_tokens_at_boundary(next_context, at_end=False)
                    previous_is_text = idx > 0 and lines[idx - 1] not in {_TABLE_BREAK, _PAGE_BREAK} and bool(
                        re.search(r"[a-z]{3,}", lines[idx - 1], re.IGNORECASE)
                    )
                    if bool(prior_matches) != bool(next_matches) and (prior_matches or not previous_is_text):
                        funding_context = f"{label} {prior_context} {next_context}"
                        if _funding_scope_matches(funding_context) or _funding_scope_matches(
                            f"{funding_context} {page_text}"
                        ):
                            return True
    return False


def _label_token_overlap(label: str, page_text: str) -> float:
    stopwords = {"the", "and", "for", "from", "with", "that", "this", "which", "were", "was"}
    tokens = [t for t in re.findall(r"[a-z0-9]{3,}", label.lower()) if t not in stopwords]
    if not tokens:
        return 0.0
    page_tokens = [t for t in re.findall(r"[a-z0-9]{3,}", page_text.lower()) if t not in stopwords]
    qualifiers = {"mayoral", "mcil", "borough", "neighbourhood", "neighborhood", "ncil", "s106", "scil", "section"}
    label_qualifiers = set(tokens) & qualifiers
    row_qualifiers = set(page_tokens) & qualifiers
    if row_qualifiers and not row_qualifiers.issubset(label_qualifiers):
        return 0.0
    return 1.0 if any(page_tokens[idx : idx + len(tokens)] == tokens for idx in range(len(page_tokens) - len(tokens) + 1)) else 0.0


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
    if recon.get("arithmetic_passed") is True and any(
        recon.get(key) is None for key in ("cil_retained_sum_diff_gbp", "s106_retained_sum_diff_gbp")
    ):
        errors.append("[H1.5] arithmetic_passed cannot be true when a retained sum difference is unreported")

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
            errors.append(msg)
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
                m_only_num = re.fullmatch(r"\s*(?:p\.?\s*)?(\d+)\s*", str(pnum), re.IGNORECASE)
                if (isinstance(pnum, int) and pnum > 1) or (m_only_num and int(m_only_num.group(1)) > 1):
                    emit_audit(
                        f"[H1.2] {path}: numeric page_number '{pnum}' (>1) cited against unpaginated {ft} source"
                    )
                    return
                page_texts = [str(page_map["all"])]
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
                page_texts = [str(page_map[p]) for p in p_ints]

            if is_derived:
                if not re.search(r"\bderived\s+from\b", lbl, re.IGNORECASE):
                    emit_audit(f"[H1.2] {path}: derived amount citation label must identify the result as derived from its operands")
                derivation_note = str(obj.get("derivation_note") or "")
                if not re.search(r"\bderived\s+from\b", derivation_note, re.IGNORECASE):
                    emit_audit(f"[H1.2] {path}: derivation_note must explain what the amount is derived from")
                formula = _derived_formula(derivation_note)
                if formula is None:
                    emit_audit(f"[H1.2] {path}: derived amount requires an explicit, valid arithmetic formula in derivation_note")
                    return
                operands, stated_result = formula
                if round(stated_result, 2) != round(float(amt), 2):
                    emit_audit(f"[H1.2] {path}: derivation_note result (£{stated_result:,.2f}) does not match amount_gbp (£{float(amt):,.2f})")
                components = obj.get("derivation_components")
                if not isinstance(components, list) or len(components) != len(operands):
                    emit_audit(f"[H1.2] {path}: every derived operand requires its own amount and field-level citation in derivation_components")
                    return
                expected_stream = (
                    "S106"
                    if path.startswith("s106.")
                    else "Neighbourhood_CIL"
                    if "ncil" in path.lower() or "neighbourhood" in path.lower()
                    else "Borough_CIL"
                )
                expected_basis = str(obj.get("reporting_basis") or "")
                expected_cohort = (
                    f"{data.get('lpa_code')}|{expected_stream}|{data.get('reporting_year')}|{expected_basis}|authority_total"
                )
                formula_match = re.search(
                    r"((?:£\s*)?\d[\d,]*(?:\.\d+)?(?:\s*[+-]\s*(?:£\s*)?\d[\d,]*(?:\.\d+)?)+)\s*=",
                    derivation_note,
                )
                formula_operators = re.findall(r"[+-]", formula_match.group(1)) if formula_match else []
                for operand_idx, (operand, component) in enumerate(zip(operands, components, strict=True)):
                    if not isinstance(component, dict) or not isinstance(component.get("citation"), dict):
                        emit_audit(f"[H1.2] {path}: derived operand (£{operand:,.2f}) is missing its own citation")
                        continue
                    cohort = str(component.get("cohort") or "").strip()
                    if cohort.casefold() != expected_cohort.casefold():
                        emit_audit(f"[H1.2] {path}: derived operand (£{operand:,.2f}) cohort must match this authority, fund, period, and authority-wide total scope")
                    reporting_basis = str(component.get("reporting_basis") or "")
                    if reporting_basis not in {"in_year", "cumulative"} or reporting_basis != expected_basis:
                        emit_audit(f"[H1.2] {path}: derived operand (£{operand:,.2f}) reporting_basis must match the destination field")
                    if component.get("funding_stream") != expected_stream or component.get("scope") != "authority_total":
                        emit_audit(f"[H1.2] {path}: derived operand (£{operand:,.2f}) must have the destination funding stream and authority_total scope")
                    raw_component_amount = component.get("amount_gbp")
                    if not isinstance(raw_component_amount, (int, float)):
                        emit_audit(f"[H1.2] {path}: derived operand (£{operand:,.2f}) has no numeric component amount")
                        continue
                    component_amount = float(raw_component_amount)
                    if round(component_amount, 2) != round(operand, 2):
                        emit_audit(f"[H1.2] {path}: derivation component amount (£{component_amount:,.2f}) does not match formula operand (£{operand:,.2f})")
                        continue
                    component_cit = component["citation"]
                    component_url = str(component_cit.get("source_url") or "")
                    component_label = str(component_cit.get("verbatim_row_label") or "")
                    component_page = component_cit.get("page_number")
                    label_has_aggregate = bool(re.search(r"\b(total|aggregate|aggregated|overall)\b", component_label, re.IGNORECASE))
                    if expected_stream == "S106":
                        label_has_fund = bool(re.search(r"\bs106\b|\bsection\s+106\b", component_label, re.IGNORECASE))
                    elif expected_stream == "Neighbourhood_CIL":
                        label_has_fund = bool(re.search(r"\bncil\b|\bneighbourhood\b.*\bcil\b", component_label, re.IGNORECASE))
                    else:
                        label_has_fund = bool(re.search(r"\bborough\b.*\bcil\b|\bcil\b.*\bborough\b", component_label, re.IGNORECASE))
                    if not label_has_aggregate or not label_has_fund:
                        emit_audit(f"[H1.2] {path}: derived operand citation must identify an authority-wide aggregate for the destination fund")
                    if path == "cil.para_1f_allocated_not_spent":
                        if formula_operators != ["-"]:
                            emit_audit(
                                f"[H1.2] {path}: authority-wide allocated-not-spent derivation must subtract expenditure from allocation"
                            )
                        label_is_allocation = bool(
                            re.search(r"\b(allocated|allocation|allocations)\b", component_label, re.IGNORECASE)
                        ) and not bool(re.search(r"\breceipts?\b", component_label, re.IGNORECASE))
                        label_is_expenditure = bool(re.search(r"\b(spent|spend|expenditure)\b", component_label, re.IGNORECASE))
                        label_is_unspent_balance = bool(
                            re.search(r"\b(?:not\s+spent|unspent|allocated\s+but\s+not\s+spent)\b", component_label, re.IGNORECASE)
                        )
                        label_is_project_specific = bool(
                            re.search(
                                r"\b(?:for|on|toward(?:s)?)\s+(?:the\s+)?(?:project|scheme|cycleway|road|bridge|park|highways?|street|site|development|works?)\b",
                                component_label,
                                re.IGNORECASE,
                            )
                        )
                        if operand_idx == 0 and (
                            not label_is_allocation
                            or label_is_unspent_balance
                            or label_is_expenditure
                            or label_is_project_specific
                        ):
                            emit_audit(
                                f"[H1.2] {path}: first operand must cite gross authority-wide Borough CIL allocations, not receipts, expenditure, an unspent balance, or a project-specific subtotal"
                            )
                        if operand_idx == 1 and (not label_is_expenditure or label_is_unspent_balance or label_is_project_specific):
                            emit_audit(
                                f"[H1.2] {path}: second operand must cite authority-wide Borough CIL expenditure, not an unspent balance or project-specific subtotal"
                            )
                    component_is_project_specific = bool(
                        re.search(
                            r"\b(?:for|on|toward(?:s)?)\s+(?:the\s+)?(?:project|scheme|cycleway|road|bridge|park|highways?|street|site|development|works?)\b"
                            r"|\b(?:highways?|transport|cycleway|cycle|cycling|bridge|road|park|street|station|hangars?|corridor|crossing|junction|education|health|housing|open\s+space|green\s+space)\s*(?:[-–—:]\s*)?(?:total|sub[- ]?total)\b",
                            component_label,
                            re.IGNORECASE,
                        )
                    )
                    if expected_stream == "Borough_CIL" and component_is_project_specific:
                        emit_audit(
                            f"[H1.2] {path}: derived operand citation must identify an authority-wide aggregate, not a project-specific subtotal"
                        )
                    component_doc = pages_by_url.get(component_url)
                    if not component_url or component_page in (None, "") or not component_label or component_doc is None:
                        emit_audit(f"[H1.2] {path}: derived operand (£{operand:,.2f}) citation must resolve to a verified source URL, page, and row label")
                        continue
                    component_ft, component_map = component_doc
                    if "all" in component_map:
                        component_texts = [str(component_map["all"])]
                    else:
                        component_pages = _parse_cited_page_numbers(component_page)
                        if not component_pages or any(page not in component_map for page in component_pages):
                            emit_audit(f"[H1.2] {path}: derived operand (£{operand:,.2f}) cites an unavailable page {component_page}")
                            continue
                        component_texts = [str(component_map[page]) for page in component_pages]
                    if not any(
                        _citation_row_contains(
                            component_label,
                            operand,
                            component_text,
                            allow_pdf_wrap=component_ft == "pdf",
                            reporting_basis=str(component.get("reporting_basis") or "") or None,
                            expected_funding_stream=expected_stream,
                        )
                        for component_text in component_texts
                    ):
                        emit_audit(f"[H1.2] {path}: derivation component (£{operand:,.2f}) not found with its own cited row label on cited page {component_page}")
            elif not any(
                _citation_row_contains(
                    lbl,
                    float(amt),
                    page_text,
                    allow_pdf_wrap=ft == "pdf",
                    reporting_basis=str(obj.get("reporting_basis") or "") or None,
                    expected_funding_stream=(
                        "Mayoral_CIL"
                        if path == "cil.mayoral_cil_excluded_gbp"
                        else "Borough_CIL"
                        if path == "cil.total_unspent_borough_cil_gbp"
                        else "Neighbourhood_CIL"
                        if path.startswith("cil.") and "ncil" in path.casefold()
                        else "S106"
                        if path.startswith("s106.")
                        else "Borough_CIL"
                        if path.startswith("pot[") and obj.get("funding_stream") == "Borough_CIL"
                        else "Local_CIL"
                        if path.startswith("cil.") and obj.get("excludes_mayoral_cil") is True
                        else str(obj.get("funding_stream"))
                        if path.startswith("pot[") and obj.get("funding_stream")
                        else None
                    ),
                    expected_status=str(obj.get("status") or "") or None if path.startswith("pot[") else None,
                    expected_measure=(
                        "unspent_balance"
                        if path == "cil.total_unspent_borough_cil_gbp"
                        else "allocated_unspent"
                        if path in {"cil.para_1f_allocated_not_spent", "s106.para_3e_allocated_not_spent"}
                        else "expenditure"
                        if path in {"cil.para_1e_expenditure_in_year", "cil.para_1g_iii_admin_expenses", "s106.para_3f_spent_in_year"}
                        else "receipts"
                        if path in {"cil.para_1b_receipts_in_year", "s106.para_3b_received_in_year"}
                        else None
                    ),
                    reporting_year=str(data.get("reporting_year") or "") or None,
                )
                for page_text in page_texts
            ):
                status_context = f" and status '{obj.get('status')}'" if path.startswith("pot[") else ""
                emit_audit(
                    f"[H1.2] {path}: amount_gbp (£{float(amt):,.2f}), verbatim_row_label{status_context} not found together on cited page {pnum}"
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
