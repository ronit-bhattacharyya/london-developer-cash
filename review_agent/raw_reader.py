"""Read-only, SHA-256-verified primary source reader for /raw IFS documents.

Supports PDF (pypdf + pdfplumber tables), DOCX (OOXML pagination including
breaks inside tables), and HTML (table/section indexed via BeautifulSoup).
Fails closed on path traversal, invalid LPA codes, or SHA-256 mismatches.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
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
PROSE_PAGE_RANGE_RE = re.compile(r"\bpp?\.\s*(\d{1,4})(?:\s*[-–]\s*(\d{1,4}))?")

MAX_PAGE_CHARS = 6000
MAX_SEARCH_CHARS = 6000
MAX_MANIFEST_CHARS = 6000
MAX_UPFRONT_CHARS = 20000
MAX_UPFRONT_PAGES = 10
MAX_SEARCH_MATCHES_LIMIT = 15
DEFAULT_SEARCH_MATCHES = 8
MAX_CACHED_LPAS = 8
HASH_CHUNK_BYTES = 1024 * 1024
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

RAW_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "list_raw_manifest",
        "description": (
            "List verified /raw manifest entries (SHA-256, file_type, page_count if available, "
            "last_modified, fetched_at_utc, final_url, status). Optionally filter by lpa_code."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["lpa_code"],
            "properties": {
                "lpa_code": {
                    "type": ["string", "null"],
                    "description": "Optional LPA code such as E09000028 or MDC-OPDC, or null to list all.",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "read_raw_page",
        "description": (
            "Read verbatim extracted text and structured table rows from a SHA-256-verified primary "
            "source document in /raw. For PDF and DOCX, page is 1-indexed. For HTML, page is a "
            "1-indexed section number (or use search_raw_text first to locate the right section)."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["lpa_code", "page"],
            "properties": {
                "lpa_code": {"type": "string", "description": "LPA code such as E09000021 or MDC-OPDC."},
                "page": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "1-indexed page or section."},
            },
        },
    },
    {
        "type": "function",
        "name": "search_raw_text",
        "description": (
            "Case-insensitive substring search across all pages/tables of a SHA-256-verified "
            "primary source document in /raw. Returns matching 1-indexed page/section numbers and "
            "verbatim context snippets."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["lpa_code", "query", "max_matches"],
            "properties": {
                "lpa_code": {"type": "string", "description": "LPA code such as E09000028 or MDC-OPDC."},
                "query": {"type": "string", "minLength": 2, "maxLength": 200, "description": "Search term."},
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
    pages_text: list[str]
    html_sections: list[tuple[str, str]] | None = None


_CACHE_LOCK = threading.Lock()
_DOC_CACHE: OrderedDict[tuple[str, str], _VerifiedDoc] = OrderedDict()


def raw_dir() -> Path | None:
    val = os.environ.get("RAW_DIR", "").strip()
    if not val:
        return None
    return Path(val)


def _normalize_manifest(raw_manifest: dict[str, Any] | None, root: Path | None) -> dict[str, dict[str, Any]]:
    source: Any = raw_manifest
    if source is None and root is not None:
        manifest_path = root / "manifest.json"
        try:
            if manifest_path.is_file():
                source = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to read manifest at %s: %s", manifest_path, exc)
            return {}
    if not isinstance(source, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for code, entry in source.items():
        if isinstance(code, str) and LPA_CODE_RE.fullmatch(code) and isinstance(entry, dict):
            out[code] = entry
    return out


def get_corpus_status(raw_manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    root = raw_dir()
    if root is None or not root.is_dir():
        return {"raw_corpus_available": False, "raw_lpas_available": 0}
    manifest = _normalize_manifest(raw_manifest, root)
    available = 0
    for code, entry in manifest.items():
        resolved = _safe_local_path(root, code, entry)
        if resolved is not None and resolved.is_file():
            available += 1
    return {"raw_corpus_available": available > 0, "raw_lpas_available": available}


def _safe_local_path(root: Path, lpa_code: str, entry: dict[str, Any]) -> Path | None:
    if not LPA_CODE_RE.fullmatch(lpa_code):
        return None
    local_path = entry.get("local_path")
    if not isinstance(local_path, str) or not local_path.strip():
        return None
    norm = local_path.replace("\\", "/").lstrip("/")
    if ".." in norm.split("/"):
        return None
    expected_prefix = f"raw/{lpa_code}/"
    if not norm.startswith(expected_prefix):
        return None
    rel = norm[len("raw/") :]
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    if candidate.is_symlink():
        return None
    return candidate


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _infer_file_type(entry: dict[str, Any], path: Path) -> str:
    ft = str(entry.get("file_type") or "").strip().lower()
    if ft in ("pdf", "docx", "html"):
        return ft
    ext = path.suffix.lower().lstrip(".")
    return "html" if ext == "htm" else ext


def _extract_pdf_text_pages(path: Path) -> list[str]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return [(page.extract_text() or "").strip() for page in reader.pages]


def _extract_pdf_page_tables(path: Path, page_num: int) -> str:
    try:
        import pdfplumber

        with pdfplumber.open(str(path)) as pdf:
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
    return "\n".join(lines)


def _extract_docx_pages(path: Path) -> list[str]:
    """Extract DOCX pages in document order, counting breaks inside tables as well as paragraphs."""
    pages: list[list[str]] = [[]]
    last_was_break = False

    def new_page() -> None:
        nonlocal last_was_break
        if not last_was_break:
            pages.append([])
            last_was_break = True

    def add_line(text: str) -> None:
        nonlocal last_was_break
        clean = " ".join(text.split())
        if clean:
            pages[-1].append(clean)
            last_was_break = False

    def walk_paragraph(p_elem: ET.Element) -> list[str]:
        segments: list[str] = []
        buf: list[str] = []
        for elem in p_elem.iter():
            tag = elem.tag
            if tag == f"{WORD_NS}lastRenderedPageBreak" or (
                tag == f"{WORD_NS}br" and elem.attrib.get(f"{WORD_NS}type") == "page"
            ):
                if buf:
                    segments.append("".join(buf))
                    buf = []
                segments.append("__PAGE_BREAK__")
            elif tag == f"{WORD_NS}t" and elem.text:
                buf.append(elem.text)
            elif tag == f"{WORD_NS}tab":
                buf.append("\t")
        if buf:
            segments.append("".join(buf))
        return segments

    def walk_table(tbl_elem: ET.Element) -> None:
        for tr in tbl_elem.findall(f"{WORD_NS}tr"):
            row_cells: list[str] = []
            row_break_after = False
            for tc in tr.findall(f"{WORD_NS}tc"):
                cell_parts: list[str] = []
                for child in tc:
                    if child.tag == f"{WORD_NS}p":
                        for seg in walk_paragraph(child):
                            if seg == "__PAGE_BREAK__":
                                if row_cells or cell_parts:
                                    row_break_after = True
                                else:
                                    new_page()
                            elif seg.strip():
                                cell_parts.append(" ".join(seg.split()))
                    elif child.tag == f"{WORD_NS}tbl":
                        if cell_parts:
                            row_cells.append(" ".join(cell_parts))
                            cell_parts = []
                        walk_table(child)
                row_cells.append(" ".join(cell_parts))
            if any(c.strip() for c in row_cells):
                add_line(" | ".join(row_cells))
            if row_break_after:
                new_page()

    with zipfile.ZipFile(path, "r") as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{WORD_NS}body")
    if body is None:
        return [""]
    for child in body:
        if child.tag == f"{WORD_NS}p":
            for seg in walk_paragraph(child):
                if seg == "__PAGE_BREAK__":
                    new_page()
                else:
                    add_line(seg)
        elif child.tag == f"{WORD_NS}tbl":
            walk_table(child)
    return ["\n".join(lines).strip() for lines in pages] or [""]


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


def _extract_html_sections(path: Path) -> list[tuple[str, str]]:
    parser = _MultiMainHTMLParser()
    parser.feed(path.read_text(encoding="utf-8", errors="replace"))
    parser.close()
    return parser.finalize()


def _load_verified_doc(
    lpa_code: str,
    raw_manifest: dict[str, Any] | None = None,
) -> tuple[_VerifiedDoc | None, str | None]:
    root = raw_dir()
    if root is None or not root.is_dir():
        return None, "RAW_DIR is not configured or unavailable on this reviewer instance."
    if not LPA_CODE_RE.fullmatch(lpa_code):
        return None, f"Invalid LPA code: {lpa_code!r}."
    manifest = _normalize_manifest(raw_manifest, root)
    entry = manifest.get(lpa_code)
    if entry is None:
        return None, f"LPA {lpa_code} is not present in trusted raw/manifest.json."
    expected_sha = entry.get("sha256")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        return None, f"No verified binary stored for {lpa_code} (manifest status={entry.get('status')!r})."
    path = _safe_local_path(root, lpa_code, entry)
    if path is None or not path.is_file():
        return None, f"Primary source file for {lpa_code} is missing or failed path-containment validation."

    stat = path.stat()
    cache_key = (lpa_code, expected_sha.lower())
    with _CACHE_LOCK:
        cached = _DOC_CACHE.get(cache_key)
        if cached is not None and cached.size == stat.st_size and cached.mtime_ns == stat.st_mtime_ns:
            _DOC_CACHE.move_to_end(cache_key)
            return cached, None

    actual_sha = _sha256_file(path)
    if actual_sha.lower() != expected_sha.lower():
        return None, (
            f"SHA-256 verification FAILED for {lpa_code} "
            f"(expected {expected_sha[:12]}..., got {actual_sha[:12]}...); failing closed."
        )

    file_type = _infer_file_type(entry, path)
    html_sections: list[tuple[str, str]] | None = None
    try:
        if file_type == "pdf":
            pages_text = _extract_pdf_text_pages(path)
        elif file_type == "docx":
            pages_text = _extract_docx_pages(path)
        elif file_type == "html":
            html_sections = _extract_html_sections(path)
            pages_text = [f"## {title}\n{body}" for title, body in html_sections]
        else:
            return None, f"Unsupported file_type {file_type!r} for {lpa_code}."
    except Exception as exc:
        return None, f"Failed to parse {file_type} for {lpa_code}: {exc}"

    doc = _VerifiedDoc(
        lpa_code=lpa_code,
        path=path,
        sha256=actual_sha,
        file_type=file_type,
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        pages_text=pages_text,
        html_sections=html_sections,
    )
    with _CACHE_LOCK:
        _DOC_CACHE[cache_key] = doc
        _DOC_CACHE.move_to_end(cache_key)
        while len(_DOC_CACHE) > MAX_CACHED_LPAS:
            _DOC_CACHE.popitem(last=False)
    return doc, None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n[... truncated at {limit} of {len(text)} chars ...]"


def list_raw_manifest_tool(
    lpa_code: str | None = None,
    raw_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root = raw_dir()
    manifest = _normalize_manifest(raw_manifest, root)
    if not manifest:
        return {"ok": False, "error": "No raw/manifest.json available."}
    if lpa_code is not None:
        code = lpa_code.strip()
        if not LPA_CODE_RE.fullmatch(code):
            return {"ok": False, "error": f"Invalid LPA code: {code!r}."}
        codes = [code] if code in manifest else []
    else:
        codes = sorted(manifest)
    entries: list[dict[str, Any]] = []
    for code in codes:
        e = manifest[code]
        present = False
        if root is not None and root.is_dir():
            p = _safe_local_path(root, code, e)
            present = bool(p is not None and p.is_file())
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
                "available_in_raw": present,
            }
        )
    serialized = json.dumps({"ok": True, "count": len(entries), "entries": entries})
    if len(serialized) <= MAX_MANIFEST_CHARS:
        return {"ok": True, "count": len(entries), "entries": entries}
    return {"ok": True, "count": len(entries), "entries": entries[:20], "truncated": True}


def read_raw_page_tool(
    lpa_code: str,
    page: int,
    raw_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    doc, err = _load_verified_doc(lpa_code.strip(), raw_manifest)
    if err is not None or doc is None:
        return {"ok": False, "error": err or "Unavailable"}
    total = len(doc.pages_text)
    if page < 1 or page > total:
        return {"ok": False, "error": f"Page {page} out of range (1..{total}) for {doc.lpa_code} ({doc.file_type})."}
    text = doc.pages_text[page - 1]
    tables_md = _extract_pdf_page_tables(doc.path, page) if doc.file_type == "pdf" else ""
    combined = text
    if tables_md:
        combined = f"{text}\n\n--- Extracted Tables (pdfplumber) ---\n{tables_md}" if text else tables_md
    return {
        "ok": True,
        "lpa_code": doc.lpa_code,
        "file_type": doc.file_type,
        "sha256": doc.sha256,
        "page": page,
        "total_pages": total,
        "content": _truncate(combined, MAX_PAGE_CHARS),
    }


def search_raw_text_tool(
    lpa_code: str,
    query: str,
    max_matches: int | None = None,
    raw_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    q = query.strip()
    if len(q) < 2:
        return {"ok": False, "error": "Query must be at least 2 characters."}
    doc, err = _load_verified_doc(lpa_code.strip(), raw_manifest)
    if err is not None or doc is None:
        return {"ok": False, "error": err or "Unavailable"}
    limit = DEFAULT_SEARCH_MATCHES if max_matches is None else max(1, min(max_matches, MAX_SEARCH_MATCHES_LIMIT))
    q_low = q.lower()
    matches: list[dict[str, Any]] = []
    for p_idx, page_txt in enumerate(doc.pages_text, start=1):
        norm_txt = " ".join(page_txt.split())
        low = norm_txt.lower()
        pos = low.find(q_low)
        while pos >= 0:
            start = max(0, pos - 120)
            end = min(len(norm_txt), pos + len(q) + 180)
            snippet = norm_txt[start:end]
            matches.append({"page": p_idx, "snippet": snippet})
            if len(matches) >= limit:
                break
            pos = low.find(q_low, pos + len(q))
        if len(matches) >= limit:
            break
    out: dict[str, Any] = {
        "ok": True,
        "lpa_code": doc.lpa_code,
        "file_type": doc.file_type,
        "sha256": doc.sha256,
        "total_pages": len(doc.pages_text),
        "match_count": len(matches),
        "matches": matches,
    }
    if len(json.dumps(out)) > MAX_SEARCH_CHARS:
        while matches and len(json.dumps(out)) > MAX_SEARCH_CHARS:
            matches.pop()
        out["match_count"] = len(matches)
        out["truncated"] = True
    return out


def execute_tool(
    name: str,
    arguments_json: str,
    raw_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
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
        return list_raw_manifest_tool(lpa_code=lpa, raw_manifest=raw_manifest)
    if name == "read_raw_page":
        lpa, page = args.get("lpa_code"), args.get("page")
        if not isinstance(lpa, str) or not isinstance(page, int) or isinstance(page, bool):
            return {"ok": False, "error": "read_raw_page requires string lpa_code and integer page."}
        return read_raw_page_tool(lpa_code=lpa, page=page, raw_manifest=raw_manifest)
    if name == "search_raw_text":
        lpa, query, max_m = args.get("lpa_code"), args.get("query"), args.get("max_matches")
        if not isinstance(lpa, str) or not isinstance(query, str):
            return {"ok": False, "error": "search_raw_text requires string lpa_code and query."}
        if max_m is not None and (not isinstance(max_m, int) or isinstance(max_m, bool)):
            return {"ok": False, "error": "max_matches must be integer or null."}
        return search_raw_text_tool(lpa_code=lpa, query=query, max_matches=max_m, raw_manifest=raw_manifest)
    return {"ok": False, "error": f"Unknown tool: {name!r}."}


def extract_cited_refs(diff_text: str) -> tuple[list[tuple[str, int]], list[tuple[str, str]]]:
    """Extract (lpa_code, page_int) and (lpa_code, search_label) refs from parsed/*.json diff hunks."""
    cur_lpa: str | None = None
    int_refs: list[tuple[str, int]] = []
    str_refs: list[tuple[str, str]] = []
    seen_int: set[tuple[str, int]] = set()
    seen_str: set[tuple[str, str]] = set()
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            m = DIFF_PARSED_RE.match(line)
            cur_lpa = m.group(1)[:-5] if m else None
            continue
        if cur_lpa is None or not (line.startswith("+") or line.startswith(" ")) or line.startswith("+++ "):
            continue
        content = line[1:]
        for pm in JSON_PAGE_NUM_RE.finditer(content):
            val = pm.group(1)
            if val.isdigit():
                pair = (cur_lpa, int(val))
                if pair[1] >= 1 and pair not in seen_int:
                    seen_int.add(pair)
                    int_refs.append(pair)
            else:
                label = val.strip('"').strip()
                if len(label) >= 3:
                    spair = (cur_lpa, label)
                    if spair not in seen_str:
                        seen_str.add(spair)
                        str_refs.append(spair)
        if line.startswith("+"):
            for rm in PROSE_PAGE_RANGE_RE.finditer(content):
                p1 = int(rm.group(1))
                p2 = int(rm.group(2)) if rm.group(2) else p1
                if p1 >= 1 and p2 >= p1 and (p2 - p1) <= 6:
                    for p in range(p1, p2 + 1):
                        pair = (cur_lpa, p)
                        if pair not in seen_int:
                            seen_int.add(pair)
                            int_refs.append(pair)
    return int_refs, str_refs


def build_upfront_extracts(
    diff_text: str,
    changed_files: list[str],
    raw_manifest: dict[str, Any] | None = None,
) -> str:
    """Build bounded upfront primary-source context for cited pages in changed parsed/*.json files."""
    root = raw_dir()
    lpas = sorted(
        {
            p.split("/", 1)[1][:-5]
            for p in changed_files
            if p.startswith("parsed/") and p.endswith(".json") and LPA_CODE_RE.fullmatch(p.split("/", 1)[1][:-5])
        }
    )
    if not lpas:
        return ""
    if root is None or not root.is_dir():
        return "- `/raw` corpus is not mounted on this reviewer instance."

    manifest = _normalize_manifest(raw_manifest, root)
    lines: list[str] = ["#### Manifest Provenance (trusted `main` `raw/manifest.json`)"]
    for code in lpas:
        e = manifest.get(code)
        if not e:
            lines.append(f"- `{code}`: not listed in `raw/manifest.json`")
            continue
        lines.append(
            f"- `{code}`: status=`{e.get('status')}`, file_type=`{e.get('file_type')}`, "
            f"sha256=`{str(e.get('sha256') or '')[:16]}...`, last_modified=`{e.get('last_modified')}`, "
            f"fetched_at_utc=`{e.get('fetched_at_utc')}`, url={e.get('final_url') or e.get('url')}"
        )

    int_refs, str_refs = extract_cited_refs(diff_text)
    used_chars = len("\n".join(lines))
    pages_included = 0
    seen_page_keys: set[tuple[str, int]] = set()

    def append_page(code: str, page_num: int, reason: str) -> None:
        nonlocal used_chars, pages_included
        if pages_included >= MAX_UPFRONT_PAGES or used_chars >= MAX_UPFRONT_CHARS:
            return
        if (code, page_num) in seen_page_keys:
            return
        res = read_raw_page_tool(code, page_num, raw_manifest=raw_manifest)
        if not res.get("ok"):
            note = f"\n#### `{code}` p.{page_num} ({reason})\nUnavailable: {res.get('error')}\n"
            if used_chars + len(note) <= MAX_UPFRONT_CHARS:
                lines.append(note)
                used_chars += len(note)
                seen_page_keys.add((code, page_num))
            return
        budget = min(MAX_PAGE_CHARS, max(500, MAX_UPFRONT_CHARS - used_chars - 200))
        snippet = _truncate(str(res["content"]), budget)
        block = (
            f"\n#### `{code}` ({res['file_type']}, sha256=`{str(res['sha256'])[:12]}...`) — "
            f"page/section {res['page']}/{res['total_pages']} ({reason})\n```\n{snippet}\n```\n"
        )
        lines.append(block)
        used_chars += len(block)
        pages_included += 1
        seen_page_keys.add((code, page_num))

    for code, page_num in int_refs:
        append_page(code, page_num, "cited in diff")

    for code, label in str_refs:
        if pages_included >= MAX_UPFRONT_PAGES or used_chars >= MAX_UPFRONT_CHARS:
            break
        hit = search_raw_text_tool(code, label, max_matches=1, raw_manifest=raw_manifest)
        if hit.get("ok") and hit.get("matches"):
            append_page(code, int(hit["matches"][0]["page"]), f"matched label {label!r}")

    return "\n".join(lines)
