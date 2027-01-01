"""Read-only, SHA-256-verified primary source reader for /raw IFS documents.

Supports PDF (pypdf text + pdfplumber tables from the same immutable verified
byte buffer), DOCX (OOXML pagination splitting intra-cell table page breaks),
and HTML (zero-dependency stdlib multi-<main> table/section parser).
Fails closed on path traversal, symlinks, LPA scope violations, resource bounds,
or SHA-256 mismatches.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

logger = logging.getLogger("review_agent.raw_reader")

LPA_CODE_RE = re.compile(r"^(?:E090000\d{2}|MDC-(?:OPDC|LLDC))$")
DIFF_PARSED_RE = re.compile(r"^diff --git .+ b/parsed/((?:E090000\d{2}|MDC-(?:OPDC|LLDC))\.json)$")
JSON_PAGE_NUM_RE = re.compile(r'"page_number"\s*:\s*(\d+|"[^"]{1,80}")')
JSON_SOURCE_URL_RE = re.compile(r'"source_url"\s*:\s*"([^"]{1,500})"')
PROSE_PAGE_RANGE_RE = re.compile(r"\bpp?\.\s*(\d{1,4})(?:\s*[-–]\s*(\d{1,4}))?")

MAX_PAGE_CHARS = 6000
MAX_TABLE_CHARS = 3000
MAX_SEARCH_CHARS = 6000
MAX_MANIFEST_CHARS = 6000
MAX_UPFRONT_CHARS = 20000
MAX_UPFRONT_PAGES = 10
MAX_UPFRONT_ATTEMPTS = 12
MAX_SEARCH_MATCHES_LIMIT = 15
DEFAULT_SEARCH_MATCHES = 8
MAX_QUERY_LEN = 200
MAX_PAGE_ARG = 2000
MAX_RAW_FILE_BYTES = 50 * 1024 * 1024
MAX_DOCX_XML_BYTES = 10 * 1024 * 1024
MAX_EXTRACTED_TEXT_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 300
MAX_CACHE_BYTES = 120 * 1024 * 1024
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_AMOUNT_NON_NULL_RE = re.compile(r'"amount_gbp"\s*:\s*(?!null\b)[^\s,}\]]+')
_BASIS_NON_REPORTED_RE = re.compile(r'"reporting_basis"\s*:\s*"(?!not_reported")([^"]+)"')

RAW_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "list_raw_manifest",
        "description": (
            "List PR-scoped /raw manifest entries (file presence, SHA-256 verification status, "
            "file_type, page_count when loaded, last_modified, fetched_at_utc, final_url, status). "
            "Only LPAs in scope for this PR are accessible."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["lpa_code"],
            "properties": {
                "lpa_code": {
                    "type": ["string", "null"],
                    "description": "Optional in-scope LPA code (e.g. E09000028 or MDC-OPDC), or null to list all in-scope LPAs.",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "read_raw_page",
        "description": (
            "Read verbatim extracted text and structured table rows from a SHA-256-verified, "
            "in-scope primary source document in /raw. Text and PDF tables are parsed from the same "
            "verified byte buffer. For PDF/DOCX, page is 1-indexed; for HTML, page is a 1-indexed section."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["lpa_code", "page"],
            "properties": {
                "lpa_code": {"type": "string", "description": "In-scope LPA code such as E09000021 or MDC-OPDC."},
                "page": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_ARG, "description": "1-indexed page or section."},
            },
        },
    },
    {
        "type": "function",
        "name": "search_raw_text",
        "description": (
            "Case-insensitive whitespace-normalized substring search across extracted page text "
            "(PDF uses pypdf page text; call read_raw_page for pdfplumber table rows) of a "
            "SHA-256-verified, in-scope primary source in /raw."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["lpa_code", "query", "max_matches"],
            "properties": {
                "lpa_code": {"type": "string", "description": "In-scope LPA code such as E09000028 or MDC-OPDC."},
                "query": {"type": "string", "minLength": 2, "maxLength": MAX_QUERY_LEN, "description": "Search term."},
                "max_matches": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "maximum": MAX_SEARCH_MATCHES_LIMIT,
                    "description": "Maximum matches to return (1-15, or null for default 8).",
                },
            },
        },
    },
]


@dataclass
class _VerifiedDoc:
    lpa_code: str
    path: Path
    sha256: str
    file_type: str
    size: int
    mtime_ns: int
    ino: int
    pages_text: list[str]
    pdf_bytes: bytes | None = None
    pages_truncated: bool = False
    approx_pagination: bool = False
    approx_mem_bytes: int = 0


_CACHE_LOCK = threading.Lock()
_DOC_CACHE: OrderedDict[tuple[str, str, str], _VerifiedDoc] = OrderedDict()
_DIGEST_CACHE: dict[tuple[str, int, int, int], str] = {}
_CACHE_BYTES = 0


def clear_cache() -> None:
    global _CACHE_BYTES
    with _CACHE_LOCK:
        _DOC_CACHE.clear()
        _DIGEST_CACHE.clear()
        _CACHE_BYTES = 0


def raw_dir() -> Path | None:
    val = os.environ.get("RAW_DIR", "").strip()
    if val:
        return Path(val)
    if os.environ.get("RAW_REQUIRE_MOUNT", "").strip().lower() in ("1", "true", "yes", "on"):
        return Path("/raw")
    return None


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("Primary-source inspection exceeded overall review deadline.")


def _norm_repo_path(path: str) -> str:
    norm = path.replace("\\", "/").lstrip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def extract_pr_lpa_scope(changed_files: list[str], diff_text: str = "") -> set[str]:
    """Return the set of LPA codes referenced by changed files in this PR."""
    lpas: set[str] = set()
    for p in changed_files:
        norm = _norm_repo_path(p)
        if norm.startswith("parsed/") and norm.endswith(".json"):
            code = norm[len("parsed/") : -len(".json")]
            if LPA_CODE_RE.fullmatch(code):
                lpas.add(code)
        elif norm.startswith("raw/"):
            parts = norm.split("/")
            if len(parts) >= 2 and LPA_CODE_RE.fullmatch(parts[1]):
                lpas.add(parts[1])
        elif norm == "data/geocode_cache.json" and diff_text:
            for m in re.finditer(r"nom:((?:E090000\d{2}|MDC-(?:OPDC|LLDC))):", diff_text):
                lpas.add(m.group(1))
    return lpas


def has_accessible_sources(
    allowed_lpas: set[str],
    raw_manifest: dict[str, Any] | None = None,
    *,
    allow_mounted_fallback: bool = True,
) -> bool:
    """Return True if at least one LPA in allowed_lpas has a present source file in RAW_DIR."""
    if not allowed_lpas:
        return False
    root = raw_dir()
    if root is None or not root.is_dir():
        return False
    manifest, _ = _normalize_manifest(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    for code in allowed_lpas:
        entry = manifest.get(code)
        if not entry:
            continue
        expected = entry.get("sha256")
        if isinstance(expected, str) and len(expected) == 64 and _safe_local_path(root, code, entry) is not None:
            return True
    return False


def _normalize_manifest(
    raw_manifest: dict[str, Any] | None,
    root: Path | None,
    *,
    allow_mounted_fallback: bool = True,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Return (manifest_dict, source_label) where source_label is 'trusted_main', 'mounted_raw', or 'unavailable'."""
    source: Any = raw_manifest
    source_label = "trusted_main" if raw_manifest is not None else "unavailable"
    if source is None and allow_mounted_fallback and root is not None:
        manifest_path = root / "manifest.json"
        try:
            if manifest_path.is_file() and not manifest_path.is_symlink():
                source = json.loads(manifest_path.read_text(encoding="utf-8"))
                source_label = "mounted_raw"
        except Exception as exc:
            logger.warning("Failed to read mounted manifest at %s: %s", manifest_path, exc)
            return {}, "unavailable"
    if not isinstance(source, dict):
        return {}, "unavailable"
    out: dict[str, dict[str, Any]] = {}
    for code, entry in source.items():
        if isinstance(code, str) and LPA_CODE_RE.fullmatch(code) and isinstance(entry, dict):
            out[code] = entry
    return out, source_label


def _safe_local_path(root: Path, lpa_code: str, entry: dict[str, Any]) -> Path | None:
    if not LPA_CODE_RE.fullmatch(lpa_code):
        return None
    local_path = entry.get("local_path")
    if not isinstance(local_path, str) or not local_path.strip():
        return None
    if "\\" in local_path or local_path.startswith("/"):
        return None
    parts = local_path.split("/")
    if len(parts) < 3 or parts[0] != "raw" or parts[1] != lpa_code or any(seg in ("", ".", "..") for seg in parts):
        return None
    root_resolved = root.resolve()
    cur = root_resolved
    for seg in parts[1:]:
        cur = cur / seg
        if cur.is_symlink():
            return None
    lpa_dir = (root_resolved / lpa_code).resolve()
    candidate = cur.resolve()
    try:
        candidate.relative_to(lpa_dir)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate


def _read_bounded_bytes(path: Path, *, deadline: float | None = None) -> tuple[bytes | None, str | None]:
    _check_deadline(deadline)
    try:
        stat = path.stat()
    except OSError as exc:
        return None, f"Failed to stat file: {exc}"
    if stat.st_size > MAX_RAW_FILE_BYTES:
        return None, f"File exceeds MAX_RAW_FILE_BYTES ({stat.st_size} > {MAX_RAW_FILE_BYTES})."
    buf = bytearray()
    with path.open("rb") as fh:
        while True:
            _check_deadline(deadline)
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_RAW_FILE_BYTES:
                return None, f"File exceeded MAX_RAW_FILE_BYTES ({MAX_RAW_FILE_BYTES}) during read."
    return bytes(buf), None


def get_corpus_status(
    raw_manifest: dict[str, Any] | None = None,
    *,
    allow_mounted_fallback: bool = True,
    verify_digests: bool = False,
) -> dict[str, Any]:
    root = raw_dir()
    if root is None or not root.is_dir():
        return {
            "raw_corpus_available": False,
            "raw_lpas_declared": 0,
            "raw_lpas_available": 0,
            "raw_lpas_verified": 0,
            "raw_manifest_source": "unavailable",
        }
    manifest, source_label = _normalize_manifest(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    declared = sum(1 for e in manifest.values() if isinstance(e.get("sha256"), str) and len(e["sha256"]) == 64)
    present = 0
    verified = 0
    for code, entry in manifest.items():
        expected = entry.get("sha256")
        if not isinstance(expected, str) or len(expected) != 64:
            continue
        resolved = _safe_local_path(root, code, entry)
        if resolved is None:
            continue
        try:
            st = resolved.stat()
        except OSError:
            continue
        present += 1
        cache_key = (code, str(resolved), expected.lower())
        with _CACHE_LOCK:
            cached = _DOC_CACHE.get(cache_key)
        stat_matches = (
            cached is not None
            and cached.size == st.st_size
            and cached.mtime_ns == st.st_mtime_ns
            and cached.ino == st.st_ino
        )
        if stat_matches:
            verified += 1
        elif verify_digests:
            dkey = (str(resolved), st.st_size, st.st_mtime_ns, st.st_ino)
            with _CACHE_LOCK:
                cached_digest = _DIGEST_CACHE.get(dkey)
            if cached_digest is None:
                data, err = _read_bounded_bytes(resolved)
                if err is not None or data is None:
                    continue
                cached_digest = hashlib.sha256(data).hexdigest().lower()
                with _CACHE_LOCK:
                    _DIGEST_CACHE[dkey] = cached_digest
            if cached_digest == expected.lower():
                verified += 1
    return {
        "raw_corpus_available": (verified > 0) if verify_digests else (present > 0),
        "raw_lpas_declared": declared,
        "raw_lpas_available": present,
        "raw_lpas_verified": verified,
        "raw_manifest_source": source_label,
    }


def _infer_file_type(entry: dict[str, Any], path: Path) -> str:
    ft = str(entry.get("file_type") or "").strip().lower()
    if ft in ("pdf", "docx", "html"):
        return ft
    ext = path.suffix.lower().lstrip(".")
    return "html" if ext == "htm" else ext


def _extract_pdf_text_pages(raw_bytes: bytes, *, deadline: float | None = None) -> tuple[list[str], bool]:
    from pypdf import PdfReader

    _check_deadline(deadline)
    reader = PdfReader(io.BytesIO(raw_bytes))
    total = len(reader.pages)
    truncated = total > MAX_PDF_PAGES
    limit = min(total, MAX_PDF_PAGES)
    pages: list[str] = []
    extracted_bytes = 0
    for i in range(limit):
        _check_deadline(deadline)
        txt = (reader.pages[i].extract_text() or "").strip()
        extracted_bytes += len(txt.encode("utf-8", errors="ignore"))
        if extracted_bytes > MAX_EXTRACTED_TEXT_BYTES:
            raise ValueError(f"PDF extracted text exceeds MAX_EXTRACTED_TEXT_BYTES ({MAX_EXTRACTED_TEXT_BYTES}).")
        pages.append(txt)
    return pages, truncated


def _extract_pdf_page_tables(raw_bytes: bytes, page_num: int) -> str:
    try:
        import pdfplumber

        with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
            if page_num < 1 or page_num > len(pdf.pages):
                return ""
            tables = pdf.pages[page_num - 1].extract_tables() or []
    except Exception as exc:
        return f"(table extraction warning: {exc})"
    lines: list[str] = []
    for t_idx, table in enumerate(tables, start=1):
        if not table:
            continue
        lines.append(f"[Table {t_idx}]")
        for row in table:
            cells = [" ".join((c or "").split()) for c in row]
            if any(cells):
                lines.append(" | ".join(cells))
    return _truncate("\n".join(lines), MAX_TABLE_CHARS)


def _extract_docx_pages(raw_bytes: bytes, *, deadline: float | None = None) -> tuple[list[str], bool]:
    """Extract DOCX pages in document order, preserving distinct explicit breaks and marking pagination approximate."""
    _check_deadline(deadline)
    pages: list[list[str]] = [[]]
    last_was_break = False
    extracted_bytes = 0

    def ensure_page(idx: int) -> None:
        while len(pages) <= idx:
            pages.append([])

    def new_page(explicit: bool) -> None:
        nonlocal last_was_break
        if explicit or not last_was_break:
            pages.append([])
            last_was_break = True

    def add_line_at(idx: int, text: str) -> None:
        nonlocal last_was_break, extracted_bytes
        clean = " ".join(text.split())
        if clean:
            extracted_bytes += len(clean.encode("utf-8", errors="ignore"))
            if extracted_bytes > MAX_EXTRACTED_TEXT_BYTES:
                raise ValueError(f"DOCX extracted text exceeds MAX_EXTRACTED_TEXT_BYTES ({MAX_EXTRACTED_TEXT_BYTES}).")
            ensure_page(idx)
            pages[idx].append(clean)
            last_was_break = False

    def walk_paragraph(p_elem: ET.Element) -> list[str]:
        segments: list[str] = []
        buf: list[str] = []
        for elem in p_elem.iter():
            tag = elem.tag
            if tag == f"{WORD_NS}br" and elem.attrib.get(f"{WORD_NS}type") == "page":
                if buf:
                    segments.append("".join(buf))
                    buf = []
                segments.append("__EXPLICIT_PAGE_BREAK__")
            elif tag == f"{WORD_NS}lastRenderedPageBreak":
                if buf:
                    segments.append("".join(buf))
                    buf = []
                segments.append("__RENDERED_PAGE_BREAK__")
            elif tag == f"{WORD_NS}t" and elem.text:
                buf.append(elem.text)
            elif tag == f"{WORD_NS}tab":
                buf.append("\t")
        if buf:
            segments.append("".join(buf))
        return segments

    def walk_table(tbl_elem: ET.Element) -> None:
        nonlocal last_was_break
        for tr in tbl_elem.findall(f"{WORD_NS}tr"):
            _check_deadline(deadline)
            base_idx = len(pages) - 1
            cell_slices: list[list[list[str]]] = []
            max_offset = 0
            for tc in tr.findall(f"{WORD_NS}tc"):
                slices: list[list[str]] = [[]]
                offset = 0
                prev_was_break = False
                for child in tc:
                    if child.tag == f"{WORD_NS}p":
                        for seg in walk_paragraph(child):
                            if seg == "__EXPLICIT_PAGE_BREAK__":
                                offset += 1
                                while len(slices) <= offset:
                                    slices.append([])
                                prev_was_break = True
                            elif seg == "__RENDERED_PAGE_BREAK__":
                                if not prev_was_break:
                                    offset += 1
                                    while len(slices) <= offset:
                                        slices.append([])
                                    prev_was_break = True
                            elif seg.strip():
                                slices[offset].append(" ".join(seg.split()))
                                prev_was_break = False
                    elif child.tag == f"{WORD_NS}tbl":
                        walk_table(child)
                max_offset = max(max_offset, offset)
                cell_slices.append(slices)
            for off in range(max_offset + 1):
                row_cells = [
                    " ".join(cs[off]) if off < len(cs) else ""
                    for cs in cell_slices
                ]
                if any(c.strip() for c in row_cells):
                    add_line_at(base_idx + off, " | ".join(row_cells))
            ensure_page(base_idx + max_offset)
            if max_offset > 0 and not pages[base_idx + max_offset]:
                last_was_break = True

    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        info = zf.getinfo("word/document.xml")
        if info.file_size > MAX_DOCX_XML_BYTES:
            raise ValueError(f"DOCX word/document.xml exceeds {MAX_DOCX_XML_BYTES} bytes ({info.file_size}).")
        with zf.open(info, "r") as fh:
            xml_bytes = fh.read(MAX_DOCX_XML_BYTES + 1)
        if len(xml_bytes) > MAX_DOCX_XML_BYTES:
            raise ValueError(f"DOCX word/document.xml exceeded {MAX_DOCX_XML_BYTES} bytes during inflation.")
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{WORD_NS}body")
    if body is None:
        return [""], True
    for child in body:
        _check_deadline(deadline)
        if child.tag == f"{WORD_NS}p":
            for seg in walk_paragraph(child):
                if seg == "__EXPLICIT_PAGE_BREAK__":
                    new_page(explicit=True)
                elif seg == "__RENDERED_PAGE_BREAK__":
                    new_page(explicit=False)
                else:
                    add_line_at(len(pages) - 1, seg)
        elif child.tag == f"{WORD_NS}tbl":
            walk_table(child)
    # OOXML break tags cannot guarantee complete Word layout pagination, so always report approximate=True.
    return (["\n".join(lines).strip() for lines in pages] or [""]), True


class _MultiMainHTMLParser(HTMLParser):
    """Stdlib HTML extractor handling multi-<main> concatenated IFS HTML bundles."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[tuple[str, str]] = []
        self._cur_heading = "Document Overview"
        self._cur_lines: list[str] = []
        self._ignore_depth = 0
        self._main_depth = 0
        self._saw_main = False
        self._heading_depth = 0
        self._heading_buf: list[str] = []
        self._table_depth = 0
        self._table_rows: list[str] = []
        self._row_cells: list[str] = []
        self._cell_buf: list[str] = []
        self._in_cell = False
        self._block_buf: list[str] = []
        self._all_text: list[str] = []

    def _active(self) -> bool:
        return self._ignore_depth == 0 and (not self._saw_main or self._main_depth > 0)

    def _flush_section(self) -> None:
        body = "\n".join(self._cur_lines).strip()
        if body:
            self.sections.append((self._cur_heading, body))
        self._cur_lines = []

    def _flush_block(self) -> None:
        if self._block_buf:
            txt = " ".join("".join(self._block_buf).split())
            if txt:
                self._cur_lines.append(txt)
            self._block_buf = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg"):
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return
        if t == "main":
            if not self._saw_main:
                self._saw_main = True
                self.sections.clear()
                self._cur_lines.clear()
                self._cur_heading = "Document Overview"
            self._main_depth += 1
            return
        if not self._active():
            return
        if t in ("h1", "h2", "h3", "h4"):
            self._flush_block()
            self._heading_depth += 1
            self._heading_buf = []
        elif t == "table":
            self._flush_block()
            if self._table_depth == 0:
                self._table_rows = []
            self._table_depth += 1
        elif t == "tr" and self._table_depth == 1:
            self._row_cells = []
        elif t in ("th", "td") and self._table_depth == 1:
            self._in_cell = True
            self._cell_buf = []
        elif t in ("p", "li", "br") and self._table_depth == 0 and self._heading_depth == 0:
            self._flush_block()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg") and self._ignore_depth > 0:
            self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return
        if t == "main" and self._main_depth > 0:
            self._flush_block()
            self._flush_section()
            self._main_depth -= 1
            return
        if not self._active():
            return
        if t in ("h1", "h2", "h3", "h4") and self._heading_depth > 0:
            self._heading_depth -= 1
            if self._heading_depth == 0:
                heading = " ".join("".join(self._heading_buf).split())
                if heading:
                    self._flush_section()
                    self._cur_heading = heading
                self._heading_buf = []
        elif t in ("th", "td") and self._table_depth == 1 and self._in_cell:
            self._row_cells.append(" ".join("".join(self._cell_buf).split()))
            self._in_cell = False
            self._cell_buf = []
        elif t == "tr" and self._table_depth == 1:
            if any(self._row_cells):
                self._table_rows.append(" | ".join(self._row_cells))
            self._row_cells = []
        elif t == "table" and self._table_depth > 0:
            self._table_depth -= 1
            if self._table_depth == 0 and self._table_rows:
                self._cur_lines.append("[Table]\n" + "\n".join(self._table_rows))
                self._table_rows = []
        elif t in ("p", "li") and self._table_depth == 0 and self._heading_depth == 0:
            self._flush_block()

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        self._all_text.append(data)
        if not self._active():
            return
        if self._heading_depth > 0:
            self._heading_buf.append(data)
        elif self._in_cell:
            self._cell_buf.append(data)
        elif self._table_depth == 0:
            self._block_buf.append(data)

    def finalize(self) -> list[tuple[str, str]]:
        self._flush_block()
        self._flush_section()
        if not self.sections:
            fallback = " ".join("".join(self._all_text).split())
            self.sections.append(("Document", fallback))
        return self.sections


def _extract_html_sections(raw_bytes: bytes, *, deadline: float | None = None) -> list[tuple[str, str]]:
    _check_deadline(deadline)
    if len(raw_bytes) > MAX_EXTRACTED_TEXT_BYTES:
        raise ValueError(f"HTML document exceeds MAX_EXTRACTED_TEXT_BYTES ({MAX_EXTRACTED_TEXT_BYTES}).")
    parser = _MultiMainHTMLParser()
    parser.feed(raw_bytes.decode("utf-8", errors="replace"))
    parser.close()
    sections = parser.finalize()
    total_bytes = sum(len(h.encode("utf-8")) + len(b.encode("utf-8")) for h, b in sections)
    if total_bytes > MAX_EXTRACTED_TEXT_BYTES:
        raise ValueError(f"HTML extracted text exceeds MAX_EXTRACTED_TEXT_BYTES ({MAX_EXTRACTED_TEXT_BYTES}).")
    return sections


def _load_verified_doc(
    lpa_code: str,
    raw_manifest: dict[str, Any] | None = None,
    *,
    allowed_lpas: set[str] | None = None,
    allow_mounted_fallback: bool = True,
    deadline: float | None = None,
) -> tuple[_VerifiedDoc | None, str | None]:
    global _CACHE_BYTES
    _check_deadline(deadline)
    root = raw_dir()
    if root is None or not root.is_dir():
        return None, "RAW_DIR is not configured or unavailable on this reviewer instance."
    if not LPA_CODE_RE.fullmatch(lpa_code):
        return None, f"Invalid LPA code: {lpa_code!r}."
    if allowed_lpas is not None and lpa_code not in allowed_lpas:
        return None, f"LPA {lpa_code} is outside the PR scope ({sorted(allowed_lpas)})."
    manifest, _ = _normalize_manifest(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    entry = manifest.get(lpa_code)
    if entry is None:
        return None, f"LPA {lpa_code} is not present in raw/manifest.json."
    expected_sha = entry.get("sha256")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        return None, f"No verified binary stored for {lpa_code} (manifest status={entry.get('status')!r})."
    path = _safe_local_path(root, lpa_code, entry)
    if path is None:
        return None, f"Primary source file for {lpa_code} is missing or failed path-containment validation."

    stat = path.stat()
    cache_key = (lpa_code, str(path), expected_sha.lower())
    with _CACHE_LOCK:
        cached = _DOC_CACHE.get(cache_key)
        if cached is not None and cached.size == stat.st_size and cached.mtime_ns == stat.st_mtime_ns and cached.ino == stat.st_ino:
            _DOC_CACHE.move_to_end(cache_key)
            return cached, None

    raw_bytes, read_err = _read_bounded_bytes(path, deadline=deadline)
    if read_err is not None or raw_bytes is None:
        return None, f"Failed to read {lpa_code}: {read_err}"

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha.lower() != expected_sha.lower():
        return None, (
            f"SHA-256 verification FAILED for {lpa_code} "
            f"(expected {expected_sha[:12]}..., got {actual_sha[:12]}...); failing closed."
        )

    file_type = _infer_file_type(entry, path)
    pages_truncated = False
    approx_pagination = False
    pdf_bytes: bytes | None = None
    try:
        if file_type == "pdf":
            pages_text, pages_truncated = _extract_pdf_text_pages(raw_bytes, deadline=deadline)
            pdf_bytes = raw_bytes
        elif file_type == "docx":
            pages_text, approx_pagination = _extract_docx_pages(raw_bytes, deadline=deadline)
        elif file_type == "html":
            html_sections = _extract_html_sections(raw_bytes, deadline=deadline)
            pages_text = [f"## {title}\n{body}" for title, body in html_sections]
        else:
            return None, f"Unsupported file_type {file_type!r} for {lpa_code}."
    except TimeoutError:
        raise
    except Exception as exc:
        return None, f"Failed to parse {file_type} for {lpa_code}: {exc}"

    mem_bytes = sum(len(p.encode("utf-8", errors="ignore")) for p in pages_text) + (len(pdf_bytes) if pdf_bytes else 0)
    doc = _VerifiedDoc(
        lpa_code=lpa_code,
        path=path,
        sha256=actual_sha,
        file_type=file_type,
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        ino=stat.st_ino,
        pages_text=pages_text,
        pdf_bytes=pdf_bytes,
        pages_truncated=pages_truncated,
        approx_pagination=approx_pagination,
        approx_mem_bytes=mem_bytes,
    )
    if doc.approx_mem_bytes <= MAX_CACHE_BYTES:
        with _CACHE_LOCK:
            prev = _DOC_CACHE.pop(cache_key, None)
            if prev is not None:
                _CACHE_BYTES -= prev.approx_mem_bytes
            while _DOC_CACHE and (_CACHE_BYTES + doc.approx_mem_bytes) > MAX_CACHE_BYTES:
                _, evicted = _DOC_CACHE.popitem(last=False)
                _CACHE_BYTES -= evicted.approx_mem_bytes
            _DOC_CACHE[cache_key] = doc
            _CACHE_BYTES += doc.approx_mem_bytes
    return doc, None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n[... truncated at {limit} of {len(text)} chars ...]"


def list_raw_manifest_tool(
    lpa_code: str | None = None,
    raw_manifest: dict[str, Any] | None = None,
    *,
    allowed_lpas: set[str] | None = None,
    allow_mounted_fallback: bool = True,
) -> dict[str, Any]:
    root = raw_dir()
    manifest, source_label = _normalize_manifest(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    if not manifest:
        return {"ok": False, "error": "No raw/manifest.json available."}
    if lpa_code is not None:
        code = lpa_code.strip()
        if not LPA_CODE_RE.fullmatch(code):
            return {"ok": False, "error": f"Invalid LPA code: {code!r}."}
        if allowed_lpas is not None and code not in allowed_lpas:
            return {"ok": False, "error": f"LPA {code} is outside PR scope."}
        codes = [code] if code in manifest else []
    else:
        codes = sorted(c for c in manifest if allowed_lpas is None or c in allowed_lpas)
    entries: list[dict[str, Any]] = []
    for code in codes:
        e = manifest[code]
        present = False
        verified = False
        page_count: int | None = None
        if root is not None and root.is_dir():
            p = _safe_local_path(root, code, e)
            present = p is not None
            exp = e.get("sha256")
            if p is not None and isinstance(exp, str) and len(exp) == 64:
                try:
                    st = p.stat()
                except OSError:
                    st = None
                if st is not None:
                    with _CACHE_LOCK:
                        cached = _DOC_CACHE.get((code, str(p), exp.lower()))
                    if (
                        cached is not None
                        and cached.size == st.st_size
                        and cached.mtime_ns == st.st_mtime_ns
                        and cached.ino == st.st_ino
                    ):
                        verified = True
                        page_count = len(cached.pages_text)
        entries.append(
            {
                "lpa_code": code,
                "lpa_name": e.get("lpa_name"),
                "status": e.get("status"),
                "file_type": e.get("file_type"),
                "sha256": e.get("sha256"),
                "bytes_written": e.get("bytes_written"),
                "last_modified": e.get("last_modified"),
                "fetched_at_utc": e.get("fetched_at_utc"),
                "final_url": e.get("final_url") or e.get("url"),
                "file_present": present,
                "sha256_verified": verified,
                "page_count": page_count,
            }
        )
    out: dict[str, Any] = {"ok": True, "manifest_source": source_label, "count": len(entries), "entries": entries}
    truncated = False
    while entries and len(json.dumps(out, ensure_ascii=False)) > MAX_MANIFEST_CHARS:
        entries.pop()
        truncated = True
        out["count"] = len(entries)
        out["truncated"] = True
    if truncated:
        out["note"] = "Truncated to stay within MAX_MANIFEST_CHARS; query a specific lpa_code."
    return out


def read_raw_page_tool(
    lpa_code: str,
    page: int,
    raw_manifest: dict[str, Any] | None = None,
    *,
    allowed_lpas: set[str] | None = None,
    allow_mounted_fallback: bool = True,
    deadline: float | None = None,
) -> dict[str, Any]:
    if page < 1 or page > MAX_PAGE_ARG:
        return {"ok": False, "error": f"Page {page} out of allowed bounds (1..{MAX_PAGE_ARG})."}
    doc, err = _load_verified_doc(
        lpa_code.strip(),
        raw_manifest,
        allowed_lpas=allowed_lpas,
        allow_mounted_fallback=allow_mounted_fallback,
        deadline=deadline,
    )
    if err is not None or doc is None:
        return {"ok": False, "verification_error": True, "error": err or "Unavailable"}
    total = len(doc.pages_text)
    if page > total:
        return {"ok": False, "error": f"Page {page} out of range (1..{total}) for {doc.lpa_code} ({doc.file_type})."}
    _check_deadline(deadline)
    text_budget = MAX_PAGE_CHARS - MAX_TABLE_CHARS - 80 if doc.file_type == "pdf" else MAX_PAGE_CHARS
    text = _truncate(doc.pages_text[page - 1], text_budget)
    tables_md = _extract_pdf_page_tables(doc.pdf_bytes, page) if (doc.file_type == "pdf" and doc.pdf_bytes is not None) else ""
    combined = f"{text}\n\n--- Extracted Tables (pdfplumber, same SHA-256 buffer) ---\n{tables_md}" if tables_md else text
    return {
        "ok": True,
        "lpa_code": doc.lpa_code,
        "file_type": doc.file_type,
        "sha256": doc.sha256,
        "page": page,
        "total_pages": total,
        "pages_truncated": doc.pages_truncated,
        "approx_pagination": doc.approx_pagination,
        "content": _truncate(combined, MAX_PAGE_CHARS),
    }


def search_raw_text_tool(
    lpa_code: str,
    query: str,
    max_matches: int | None = None,
    raw_manifest: dict[str, Any] | None = None,
    *,
    allowed_lpas: set[str] | None = None,
    allow_mounted_fallback: bool = True,
    deadline: float | None = None,
) -> dict[str, Any]:
    q = query.strip()
    if len(q) < 2 or len(q) > MAX_QUERY_LEN:
        return {"ok": False, "error": f"Query length must be between 2 and {MAX_QUERY_LEN} characters."}
    doc, err = _load_verified_doc(
        lpa_code.strip(),
        raw_manifest,
        allowed_lpas=allowed_lpas,
        allow_mounted_fallback=allow_mounted_fallback,
        deadline=deadline,
    )
    if err is not None or doc is None:
        return {"ok": False, "verification_error": True, "error": err or "Unavailable"}
    limit = DEFAULT_SEARCH_MATCHES if max_matches is None else max(1, min(max_matches, MAX_SEARCH_MATCHES_LIMIT))
    q_low = " ".join(q.split()).lower()
    matches: list[dict[str, Any]] = []
    # Prefer heading/table matches for HTML when a query names a Table/Section
    page_order = list(range(1, len(doc.pages_text) + 1))
    if doc.file_type == "html":
        page_order.sort(key=lambda idx: 0 if ("[Table]" in doc.pages_text[idx - 1] or doc.pages_text[idx - 1].splitlines()[0].lower().find(q_low) >= 0) else 1)
    for p_idx in page_order:
        norm_txt = " ".join(doc.pages_text[p_idx - 1].split())
        low = norm_txt.lower()
        pos = low.find(q_low)
        while pos >= 0:
            start = max(0, pos - 120)
            end = min(len(norm_txt), pos + len(q_low) + 180)
            matches.append({"page": p_idx, "snippet": norm_txt[start:end]})
            if len(matches) >= limit:
                break
            pos = low.find(q_low, pos + len(q_low))
        if len(matches) >= limit:
            break
    out: dict[str, Any] = {
        "ok": True,
        "lpa_code": doc.lpa_code,
        "file_type": doc.file_type,
        "sha256": doc.sha256,
        "search_scope": "pypdf_page_text" if doc.file_type == "pdf" else f"{doc.file_type}_text_and_tables",
        "total_pages": len(doc.pages_text),
        "match_count": len(matches),
        "matches": matches,
    }
    while matches and len(json.dumps(out, ensure_ascii=False)) > MAX_SEARCH_CHARS:
        matches.pop()
        out["match_count"] = len(matches)
        out["truncated"] = True
    return out


def execute_tool(
    name: str,
    arguments_json: str,
    raw_manifest: dict[str, Any] | None = None,
    *,
    allowed_lpas: set[str] | None = None,
    allow_mounted_fallback: bool = True,
    deadline: float | None = None,
) -> dict[str, Any]:
    _check_deadline(deadline)
    try:
        args = json.loads(arguments_json) if arguments_json else {}
    except ValueError as exc:
        return {"ok": False, "error": f"Invalid JSON arguments: {exc}"}
    if not isinstance(args, dict):
        return {"ok": False, "error": "Tool arguments must be a JSON object."}
    if name == "list_raw_manifest":
        lpa = args.get("lpa_code")
        if lpa is not None and not isinstance(lpa, str):
            return {"ok": False, "error": "lpa_code must be string or null."}
        return list_raw_manifest_tool(
            lpa_code=lpa,
            raw_manifest=raw_manifest,
            allowed_lpas=allowed_lpas,
            allow_mounted_fallback=allow_mounted_fallback,
        )
    if name == "read_raw_page":
        lpa, page = args.get("lpa_code"), args.get("page")
        if not isinstance(lpa, str) or not isinstance(page, int) or isinstance(page, bool):
            return {"ok": False, "error": "read_raw_page requires string lpa_code and integer page."}
        return read_raw_page_tool(
            lpa_code=lpa,
            page=page,
            raw_manifest=raw_manifest,
            allowed_lpas=allowed_lpas,
            allow_mounted_fallback=allow_mounted_fallback,
            deadline=deadline,
        )
    if name == "search_raw_text":
        lpa, query, max_m = args.get("lpa_code"), args.get("query"), args.get("max_matches")
        if not isinstance(lpa, str) or not isinstance(query, str):
            return {"ok": False, "error": "search_raw_text requires string lpa_code and query."}
        if max_m is not None and (not isinstance(max_m, int) or isinstance(max_m, bool)):
            return {"ok": False, "error": "max_matches must be integer or null."}
        return search_raw_text_tool(
            lpa_code=lpa,
            query=query,
            max_matches=max_m,
            raw_manifest=raw_manifest,
            allowed_lpas=allowed_lpas,
            allow_mounted_fallback=allow_mounted_fallback,
            deadline=deadline,
        )
    return {"ok": False, "error": f"Unknown tool: {name!r}."}


def extract_all_source_urls(diff_text: str) -> list[tuple[str, str]]:
    """Return every distinct (lpa_code, source_url) appearing in parsed/*.json diff hunks."""
    cur_lpa: str | None = None
    urls: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            m = DIFF_PARSED_RE.match(line)
            cur_lpa = m.group(1)[:-5] if m else None
            continue
        if cur_lpa is None or not (line.startswith("+") or line.startswith(" ")) or line.startswith("+++ "):
            continue
        content = line[1:]
        for um in JSON_SOURCE_URL_RE.finditer(content):
            url = um.group(1).strip()
            if url and (cur_lpa, url) not in seen:
                seen.add((cur_lpa, url))
                urls.append((cur_lpa, url))
    return urls


def verify_missing_year_abstention(diff_text: str, missing_lpas: set[str]) -> list[str]:
    """Deterministically fail closed if a missing_2025_26 LPA diff adds non-null monetary figures."""
    if not missing_lpas:
        return []
    cur_lpa: str | None = None
    violations: list[str] = []
    flagged: set[str] = set()
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            m = DIFF_PARSED_RE.match(line)
            cur_lpa = m.group(1)[:-5] if m else None
            continue
        if cur_lpa not in missing_lpas or cur_lpa in flagged or not line.startswith("+") or line.startswith("+++ "):
            continue
        content = line[1:]
        if _AMOUNT_NON_NULL_RE.search(content) or _BASIS_NON_REPORTED_RE.search(content):
            flagged.add(cur_lpa)
            violations.append(
                f"LPA `{cur_lpa}` is declared `missing_2025_26` in raw/manifest.json, "
                "but diff adds non-null amount_gbp or non-'not_reported' reporting_basis."
            )
    return violations


def extract_cited_refs(diff_text: str) -> tuple[list[tuple[str, int, str | None]], list[tuple[str, str, str | None]]]:
    """Extract (lpa_code, page_int, source_url) and (lpa_code, label, source_url) scoped per citation object."""
    cur_lpa: str | None = None
    cur_url: str | None = None
    int_refs: list[tuple[str, int, str | None]] = []
    str_refs: list[tuple[str, str, str | None]] = []
    seen_int: set[tuple[str, int, str | None]] = set()
    seen_str: set[tuple[str, str, str | None]] = set()
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            m = DIFF_PARSED_RE.match(line)
            cur_lpa = m.group(1)[:-5] if m else None
            cur_url = None
            continue
        if line.startswith("@@ "):
            cur_url = None
            continue
        if cur_lpa is None or not (line.startswith("+") or line.startswith(" ")) or line.startswith("+++ "):
            continue
        content = line[1:]
        um = JSON_SOURCE_URL_RE.search(content)
        if um:
            cur_url = um.group(1).strip()
        for pm in JSON_PAGE_NUM_RE.finditer(content):
            val = pm.group(1)
            if val.isdigit():
                pnum = int(val)
                if 1 <= pnum <= MAX_PAGE_ARG and (cur_lpa, pnum, cur_url) not in seen_int:
                    seen_int.add((cur_lpa, pnum, cur_url))
                    int_refs.append((cur_lpa, pnum, cur_url))
            else:
                label = val.strip('"').strip()
                if 3 <= len(label) <= MAX_QUERY_LEN and (cur_lpa, label, cur_url) not in seen_str:
                    seen_str.add((cur_lpa, label, cur_url))
                    str_refs.append((cur_lpa, label, cur_url))
        if line.startswith("+"):
            for rm in PROSE_PAGE_RANGE_RE.finditer(content):
                p1 = int(rm.group(1))
                p2 = int(rm.group(2)) if rm.group(2) else p1
                if 1 <= p1 <= MAX_PAGE_ARG and p2 >= p1 and (p2 - p1) <= 6:
                    for p in range(p1, min(p2, MAX_PAGE_ARG) + 1):
                        if (cur_lpa, p, cur_url) not in seen_int:
                            seen_int.add((cur_lpa, p, cur_url))
                            int_refs.append((cur_lpa, p, cur_url))
        if "}" in content:
            cur_url = None
    return int_refs, str_refs


def _url_match_status(cited_url: str | None, entry: dict[str, Any]) -> tuple[bool, str]:
    """Return (allow_auto_extract, label_note) requiring exact match against trusted manifest URLs."""
    if not cited_url:
        return True, ""
    known = {
        str(entry.get("final_url") or "").strip(),
        str(entry.get("url") or "").strip(),
        str(entry.get("source_page") or "").strip(),
    } - {""}
    subpages = entry.get("subpage_urls")
    if isinstance(subpages, list):
        known.update(str(u).strip() for u in subpages if isinstance(u, str) and u.strip())
    if not known or cited_url in known:
        return True, ""
    return False, f" [SOURCE_URL_MISMATCH: diff cites {cited_url} vs trusted manifest {sorted(known)[0]}]"


def build_upfront_extracts(
    diff_text: str,
    changed_files: list[str],
    raw_manifest: dict[str, Any] | None = None,
    *,
    allow_mounted_fallback: bool = True,
    deadline: float | None = None,
) -> tuple[str, set[str], set[str], list[str]]:
    """Build bounded upfront primary-source context; return (markdown, verified_lpas, evidence_lpas, incomplete_reasons)."""
    _check_deadline(deadline)
    root = raw_dir()
    parsed_paths = [
        _norm_repo_path(p)
        for p in changed_files
        if _norm_repo_path(p).startswith("parsed/") and _norm_repo_path(p).endswith(".json")
    ]
    scoped_lpas = extract_pr_lpa_scope(changed_files, diff_text)
    if not parsed_paths and not scoped_lpas:
        return "", set(), set(), []

    incomplete_reasons: list[str] = []
    parsed_lpas: set[str] = set()
    for norm in sorted(set(parsed_paths)):
        stem = norm[len("parsed/") : -len(".json")]
        if LPA_CODE_RE.fullmatch(stem):
            parsed_lpas.add(stem)
        else:
            incomplete_reasons.append(f"Unrecognized parsed LPA filename `{norm}`; cannot match to raw/manifest.json.")

    target_lpas = sorted(parsed_lpas | scoped_lpas)
    if not target_lpas:
        return "", set(), set(), incomplete_reasons
    if root is None or not root.is_dir():
        incomplete_reasons.append(
            "Primary `/raw` corpus is not mounted; in-scope LPA changes could not be verified against source files."
        )
        return "- `/raw` corpus is not mounted on this reviewer instance.", set(), set(), incomplete_reasons

    manifest, source_label = _normalize_manifest(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    if not manifest:
        incomplete_reasons.append(
            "Trusted `raw/manifest.json` is unavailable; cannot verify primary sources for in-scope LPA changes."
        )
        return "- No trusted `raw/manifest.json` available.", set(), set(), incomplete_reasons

    allowed = set(target_lpas)
    provenance_hdr = (
        "#### Manifest Provenance (`main` `raw/manifest.json` via GitHub Contents API)"
        if source_label == "trusted_main"
        else "#### Manifest Provenance (UNPINNED fallback: mounted `/raw/manifest.json`)"
    )
    lines: list[str] = [provenance_hdr]
    if source_label != "trusted_main":
        incomplete_reasons.append(
            "Manifest provenance fell back to mounted `/raw/manifest.json` rather than `main` via GitHub Contents API."
        )

    verified_lpas: set[str] = set()
    evidence_lpas: set[str] = set()
    missing_lpas: set[str] = set()
    for code in target_lpas:
        _check_deadline(deadline)
        e = manifest.get(code)
        if not e:
            lines.append(f"- `{code}`: not listed in `raw/manifest.json`")
            incomplete_reasons.append(f"LPA `{code}` is not listed in `raw/manifest.json`.")
            continue
        if e.get("status") == "missing_2025_26" and not e.get("sha256"):
            verified_lpas.add(code)
            missing_lpas.add(code)
            lines.append(
                f"- `{code}`: declared `missing_2025_26` in `raw/manifest.json` "
                "(no 2025/26 primary binary expected; deterministic abstention enforced)."
            )
            continue
        doc, err = _load_verified_doc(
            code,
            raw_manifest=raw_manifest,
            allowed_lpas=allowed,
            allow_mounted_fallback=allow_mounted_fallback,
            deadline=deadline,
        )
        if err is None and doc is not None:
            verified_lpas.add(code)
            lines.append(
                f"- `{code}`: VERIFIED sha256=`{doc.sha256[:16]}...`, file_type=`{doc.file_type}`, "
                f"pages=`{len(doc.pages_text)}`, approx_pagination=`{doc.approx_pagination}`, "
                f"last_modified=`{e.get('last_modified')}`, fetched_at_utc=`{e.get('fetched_at_utc')}`, "
                f"url={e.get('final_url') or e.get('url')}"
            )
        else:
            lines.append(f"- `{code}`: UNVERIFIED ({err})")
            incomplete_reasons.append(f"Primary source for `{code}` could not be verified ({err}).")

    # Deterministic abstention check for missing_2025_26 LPAs
    abstention_violations = verify_missing_year_abstention(diff_text, missing_lpas)
    incomplete_reasons.extend(abstention_violations)
    for code in missing_lpas:
        if not any(f"`{code}`" in v for v in abstention_violations):
            evidence_lpas.add(code)

    # Validate EVERY cited source_url across all parsed/*.json hunks before any dedup or upfront page cap
    mismatched_urls_logged: set[tuple[str, str]] = set()
    for code, cited_url in extract_all_source_urls(diff_text):
        entry = manifest.get(code) or {}
        ok_url, mismatch_note = _url_match_status(cited_url, entry)
        if not ok_url and (code, cited_url) not in mismatched_urls_logged:
            mismatched_urls_logged.add((code, cited_url))
            incomplete_reasons.append(
                f"Cited source_url for `{code}` ({cited_url}) is not in trusted raw/manifest.json."
            )
            lines.append(f"- `{code}`{mismatch_note}")

    if not parsed_lpas:
        return _truncate("\n".join(lines), MAX_UPFRONT_CHARS), verified_lpas, evidence_lpas, incomplete_reasons

    int_refs, str_refs = extract_cited_refs(diff_text)
    used_chars = len("\n".join(lines))
    pages_included = 0
    attempts = 0
    seen_page_keys: set[tuple[str, int, str | None]] = set()

    def append_page(code: str, page_num: int, reason: str, cited_url: str | None) -> None:
        nonlocal used_chars, pages_included, attempts
        _check_deadline(deadline)
        if attempts >= MAX_UPFRONT_ATTEMPTS or pages_included >= MAX_UPFRONT_PAGES or used_chars >= MAX_UPFRONT_CHARS:
            return
        if (code, page_num, cited_url) in seen_page_keys:
            return
        entry = manifest.get(code) or {}
        allow_extract, mismatch = _url_match_status(cited_url, entry)
        attempts += 1
        seen_page_keys.add((code, page_num, cited_url))
        if not allow_extract:
            if cited_url and (code, cited_url) not in mismatched_urls_logged:
                mismatched_urls_logged.add((code, cited_url))
                incomplete_reasons.append(
                    f"Cited source_url for `{code}` ({cited_url}) is not in trusted raw/manifest.json."
                )
            note = f"\n#### `{code}` p.{page_num} ({reason}){mismatch}\nSkipped auto-extract because cited source_url is not in trusted raw/manifest.json.\n"
            if used_chars + len(note) <= MAX_UPFRONT_CHARS:
                lines.append(note)
                used_chars += len(note)
            return
        res = read_raw_page_tool(
            code,
            page_num,
            raw_manifest=raw_manifest,
            allowed_lpas=allowed,
            allow_mounted_fallback=allow_mounted_fallback,
            deadline=deadline,
        )
        if not res.get("ok"):
            note = f"\n#### `{code}` p.{page_num} ({reason}){mismatch}\nUnavailable: {res.get('error')}\n"
            if used_chars + len(note) <= MAX_UPFRONT_CHARS:
                lines.append(note)
                used_chars += len(note)
            return
        hdr = (
            f"\n#### `{code}` ({res['file_type']}, sha256=`{str(res['sha256'])[:12]}...`) — "
            f"page/section {res['page']}/{res['total_pages']} ({reason}){mismatch}\n```\n"
        )
        footer = "\n```\n"
        remaining = MAX_UPFRONT_CHARS - used_chars - len(hdr) - len(footer)
        if remaining < 120:
            return
        snippet = _truncate(str(res["content"]), min(MAX_PAGE_CHARS, remaining))
        block = f"{hdr}{snippet}{footer}"
        lines.append(block)
        used_chars += len(block)
        pages_included += 1
        evidence_lpas.add(code)

    for code, page_num, ref_url in int_refs:
        if attempts >= MAX_UPFRONT_ATTEMPTS or pages_included >= MAX_UPFRONT_PAGES or used_chars >= MAX_UPFRONT_CHARS:
            break
        append_page(code, page_num, "cited in diff", ref_url)

    for code, label, ref_url in str_refs:
        if attempts >= MAX_UPFRONT_ATTEMPTS or pages_included >= MAX_UPFRONT_PAGES or used_chars >= MAX_UPFRONT_CHARS:
            break
        _check_deadline(deadline)
        entry = manifest.get(code) or {}
        allow_extract, _ = _url_match_status(ref_url, entry)
        if not allow_extract:
            continue
        attempts += 1
        hit = search_raw_text_tool(
            code,
            label,
            max_matches=2,
            raw_manifest=raw_manifest,
            allowed_lpas=allowed,
            allow_mounted_fallback=allow_mounted_fallback,
            deadline=deadline,
        )
        if hit.get("ok") and hit.get("matches"):
            for m in hit["matches"]:
                append_page(code, int(m["page"]), f"matched label {label!r}", ref_url)

    return _truncate("\n".join(lines), MAX_UPFRONT_CHARS), verified_lpas, evidence_lpas, incomplete_reasons
