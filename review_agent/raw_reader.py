"""Read-only SHA-256-verified primary source reader for /raw (PDF/DOCX/HTML)."""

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
LPA_FIND_RE = re.compile(r"\b(E090000\d{2}|MDC-(?:OPDC|LLDC))\b")
DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
DIFF_PARSED_RE = re.compile(r"^diff --git .+ b/parsed/((?:E090000\d{2}|MDC-(?:OPDC|LLDC))\.json)$")
JSON_PAGE_NUM_RE = re.compile(r'"page_number"\s*:\s*(\d+|"[^"]{1,80}")')
JSON_SOURCE_URL_RE = re.compile(r'"source_url"\s*:\s*"([^"]{1,500})"')
PROSE_PAGE_RANGE_RE = re.compile(r"\bpp?\.\s*(\d{1,4})(?:\s*[-–]\s*(\d{1,4}))?")

MAX_PAGE_CHARS, MAX_TABLE_CHARS, MAX_SEARCH_CHARS, MAX_MANIFEST_CHARS = 6000, 3000, 6000, 6000
MAX_UPFRONT_CHARS, MAX_UPFRONT_PAGES, MAX_UPFRONT_ATTEMPTS = 60000, 24, 48
MAX_SEARCH_MATCHES_LIMIT, DEFAULT_SEARCH_MATCHES, MAX_QUERY_LEN, MAX_PAGE_ARG = 15, 8, 200, 2000
MAX_RAW_FILE_BYTES, MAX_DOCX_XML_BYTES, MAX_EXTRACTED_TEXT_BYTES = 50 * 1024 * 1024, 10 * 1024 * 1024, 20 * 1024 * 1024
MAX_PDF_PAGES, MAX_CACHE_BYTES, MAX_DIGEST_CACHE_ENTRIES = 300, 120 * 1024 * 1024, 256
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_SKIP_TAGS = ("script", "style", "noscript", "svg")

_GBP_NON_NULL_RE = re.compile(r'"[a-z0-9_]*gbp"\s*:\s*(?!null\b)(\S+)')
_GBP_TRAILING_KEY_RE = re.compile(r'"[a-z0-9_]*gbp"\s*:\s*$')
_BASIS_NON_REPORTED_RE = re.compile(r'"reporting_basis"\s*:\s*"(?!not_reported")([^"]+)"')
_STATUS_NON_MISSING_RE = re.compile(r'"compliance_status"\s*:\s*"(?!missing_2025_26")([^"]+)"')

RAW_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function", "name": "list_raw_manifest", "strict": True,
        "description": "List PR-scoped /raw manifest entries and SHA-256 status.",
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["lpa_code"],
            "properties": {"lpa_code": {"type": ["string", "null"], "description": "In-scope LPA code or null for all in-scope LPAs."}},
        },
    },
    {
        "type": "function", "name": "read_raw_page", "strict": True,
        "description": "Read verified in-scope /raw page/section text and tables.",
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["lpa_code", "page"],
            "properties": {
                "lpa_code": {"type": "string", "description": "In-scope LPA code."},
                "page": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_ARG, "description": "1-indexed page/section."},
            },
        },
    },
    {
        "type": "function", "name": "search_raw_text", "strict": True,
        "description": "Case-insensitive substring search across verified /raw page text.",
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["lpa_code", "query", "max_matches"],
            "properties": {
                "lpa_code": {"type": "string", "description": "In-scope LPA code."},
                "query": {"type": "string", "minLength": 2, "maxLength": MAX_QUERY_LEN, "description": "Search term."},
                "max_matches": {"type": ["integer", "null"], "minimum": 1, "maximum": MAX_SEARCH_MATCHES_LIMIT, "description": "Max matches (1-15 or null)."},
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
_DIGEST_CACHE: OrderedDict[tuple[str, int, int, int], str] = OrderedDict()
_CACHE_BYTES = 0


def clear_cache() -> None:
    global _CACHE_BYTES
    with _CACHE_LOCK:
        _DOC_CACHE.clear()
        _DIGEST_CACHE.clear()
        _CACHE_BYTES = 0


def _put_dcache(dkey: tuple[str, int, int, int], digest: str) -> None:
    with _CACHE_LOCK:
        _DIGEST_CACHE.pop(dkey, None)
        while len(_DIGEST_CACHE) >= MAX_DIGEST_CACHE_ENTRIES:
            _DIGEST_CACHE.popitem(last=False)
        _DIGEST_CACHE[dkey] = digest


def raw_dir() -> Path | None:
    val = os.environ.get("RAW_DIR", "").strip()
    if val:
        return Path(val)
    return Path("/raw") if os.environ.get("RAW_REQUIRE_MOUNT", "").strip().lower() in ("1", "true", "yes", "on") else None


def _chk(dl: float | None) -> None:
    if dl is not None and time.monotonic() > dl:
        raise TimeoutError("Review deadline exceeded.")


def _norm_repo_path(path: str) -> str:
    norm = path.replace("\\", "/").lstrip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _diff_lines(diff_text: str, target_norm_path: str) -> list[str]:
    in_target, in_hunk, out = False, False, []
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            m = DIFF_HEADER_RE.match(line)
            in_target = bool(m and target_norm_path in (_norm_repo_path(m.group(1).strip('"')), _norm_repo_path(m.group(2).strip('"'))))
            in_hunk = False
        elif in_target and line.startswith("@@ "):
            in_hunk = True
        elif in_target and in_hunk and line[:1] in ("+", "-", " ") and not line.startswith(("+++ ", "--- ")):
            out.append(line)
    return out


def extract_pr_lpa_scope(changed_files: list[str], diff_text: str = "") -> set[str]:
    lpas: set[str] = set()
    norm_files = {_norm_repo_path(p) for p in changed_files}
    for norm in norm_files:
        if norm.startswith("parsed/") and norm.endswith(".json"):
            code = norm[len("parsed/") : -len(".json")]
            if LPA_CODE_RE.fullmatch(code):
                lpas.add(code)
        elif norm.startswith("raw/"):
            parts = norm.split("/")
            if len(parts) >= 2 and LPA_CODE_RE.fullmatch(parts[1]):
                lpas.add(parts[1])
    if "data/geocode_cache.json" in norm_files and diff_text:
        for line in _diff_lines(diff_text, "data/geocode_cache.json"):
            if line[:1] in ("+", "-"):
                lpas.update(m.group(1) for m in re.finditer(r'"nom:((?:E090000\d{2}|MDC-(?:OPDC|LLDC))):', line))
    if "raw/manifest.json" in norm_files and diff_text:
        for line in _diff_lines(diff_text, "raw/manifest.json"):
            lpas.update(m.group(1) for m in LPA_FIND_RE.finditer(line))
    return lpas


def has_accessible_sources(
    allowed_lpas: set[str], raw_manifest: dict[str, Any] | None = None, *, allow_mounted_fallback: bool = True, deadline: float | None = None
) -> bool:
    _chk(deadline)
    root = raw_dir()
    if not allowed_lpas or root is None or not root.is_dir() or root.is_symlink():
        return False
    manifest, _ = _norm_man(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    for code in allowed_lpas:
        _chk(deadline)
        entry = manifest.get(code)
        exp = entry.get("sha256") if entry else None
        if entry and isinstance(exp, str) and len(exp) == 64 and _safe_path(root, code, entry) is not None:
            return True
    return False


def _norm_man(
    raw_manifest: dict[str, Any] | None, root: Path | None, *, allow_mounted_fallback: bool = True
) -> tuple[dict[str, dict[str, Any]], str]:
    source: Any = raw_manifest
    source_label = "trusted_main" if raw_manifest is not None else "unavailable"
    if source is None and allow_mounted_fallback and root is not None:
        mp = root / "manifest.json"
        try:
            if mp.is_file() and not mp.is_symlink():
                source, source_label = json.loads(mp.read_text(encoding="utf-8")), "mounted_raw"
        except Exception as exc:
            logger.warning("Failed to read mounted manifest at %s: %s", mp, exc)
            return {}, "unavailable"
    if not isinstance(source, dict):
        return {}, "unavailable"
    return {c: e for c, e in source.items() if isinstance(c, str) and LPA_CODE_RE.fullmatch(c) and isinstance(e, dict)}, source_label


def _safe_path(root: Path, lpa_code: str, entry: dict[str, Any]) -> Path | None:
    local_path = entry.get("local_path")
    if not LPA_CODE_RE.fullmatch(lpa_code) or not isinstance(local_path, str) or not local_path.strip():
        return None
    if "\\" in local_path or local_path.startswith("/") or root.is_symlink():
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
    candidate = cur.resolve()
    try:
        candidate.relative_to((root_resolved / lpa_code).resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def _read_bytes(path: Path, *, deadline: float | None = None) -> tuple[bytes | None, str | None]:
    _chk(deadline)
    try:
        st_size = path.stat().st_size
    except OSError as exc:
        return None, f"Failed to stat file: {exc}"
    if st_size > MAX_RAW_FILE_BYTES:
        return None, f"File > MAX_RAW_FILE_BYTES ({st_size})."
    buf = bytearray()
    with path.open("rb") as fh:
        while True:
            _chk(deadline)
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_RAW_FILE_BYTES:
                return None, "File > MAX_RAW_FILE_BYTES."
    return bytes(buf), None


def _fresh_ver(code: str, resolved: Path, expected_sha: str, *, compute: bool = False, deadline: float | None = None) -> tuple[bool, int | None]:
    try:
        st = resolved.stat()
    except OSError:
        return False, None
    exp_low = expected_sha.lower()
    dkey = (str(resolved), st.st_size, st.st_mtime_ns, st.st_ino)
    with _CACHE_LOCK:
        cached = _DOC_CACHE.get((code, str(resolved), exp_low))
        if cached is not None and (cached.size, cached.mtime_ns, cached.ino) == (st.st_size, st.st_mtime_ns, st.st_ino):
            return True, len(cached.pages_text)
        cached_digest = _DIGEST_CACHE.get(dkey)
        if cached_digest is not None:
            _DIGEST_CACHE.move_to_end(dkey)
            return cached_digest == exp_low, None
    if not compute:
        return False, None
    data, err = _read_bytes(resolved, deadline=deadline)
    if err is not None or data is None:
        return False, None
    digest = hashlib.sha256(data).hexdigest().lower()
    _put_dcache(dkey, digest)
    return digest == exp_low, None


def _find_unexpected_files(root: Path, manifest: dict[str, dict[str, Any]]) -> list[str]:
    """Return relative paths under /raw not declared in the trusted manifest (ignoring root manifest.json)."""
    declared: set[str] = set()
    for _code, entry in manifest.items():
        lp = entry.get("local_path")
        if isinstance(lp, str) and lp.startswith("raw/"):
            declared.add(lp[len("raw/") :].replace("\\", "/"))
    unexpected: list[str] = []
    root_resolved = root.resolve()
    try:
        for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
            dp = Path(dirpath)
            for dname in sorted(dirnames):
                dfull = dp / dname
                if dfull.is_symlink():
                    try:
                        unexpected.append(dfull.relative_to(root_resolved).as_posix())
                    except ValueError:
                        unexpected.append(dname)
            for fname in sorted(filenames):
                full = dp / fname
                try:
                    rel = full.relative_to(root_resolved).as_posix()
                except ValueError:
                    continue
                if rel == "manifest.json":
                    continue
                if rel not in declared:
                    unexpected.append(rel)
    except OSError as exc:
        logger.warning("Failed to scan %s for unexpected files: %s", root, exc)
        return ["<scan_error>"]
    return sorted(unexpected)


def get_corpus_status(
    raw_manifest: dict[str, Any] | None = None, *, allow_mounted_fallback: bool = True, verify_digests: bool = False
) -> dict[str, Any]:
    root = raw_dir()
    if root is None or not root.is_dir() or root.is_symlink():
        return {"raw_corpus_available": False, "raw_lpas_declared": 0, "raw_lpas_available": 0, "raw_lpas_verified": 0, "raw_unexpected_files": [], "raw_manifest_source": "unavailable"}
    manifest, source_label = _norm_man(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    declared = sum(1 for e in manifest.values() if isinstance(e.get("sha256"), str) and len(e["sha256"]) == 64)
    present, verified = 0, 0
    for code, entry in manifest.items():
        expected = entry.get("sha256")
        if not isinstance(expected, str) or len(expected) != 64:
            continue
        resolved = _safe_path(root, code, entry)
        if resolved is None:
            continue
        present += 1
        if _fresh_ver(code, resolved, expected, compute=verify_digests)[0]:
            verified += 1
    unexpected = _find_unexpected_files(root, manifest) if verify_digests else []
    avail = ((verified > 0 and not unexpected) if verify_digests else (present > 0))
    return {
        "raw_corpus_available": avail, "raw_lpas_declared": declared, "raw_lpas_available": present,
        "raw_lpas_verified": verified, "raw_unexpected_files": unexpected[:20], "raw_manifest_source": source_label,
    }


def _ftype(entry: dict[str, Any], path: Path) -> str:
    ft = str(entry.get("file_type") or "").strip().lower()
    if ft in ("pdf", "docx", "html"):
        return ft
    ext = path.suffix.lower().lstrip(".")
    return "html" if ext == "htm" else ext


def _pdf_pages(raw_bytes: bytes, *, deadline: float | None = None) -> tuple[list[str], bool]:
    from pypdf import PdfReader
    from pypdf.errors import LimitReachedError

    _chk(deadline)
    reader = PdfReader(io.BytesIO(raw_bytes))
    total = len(reader.pages)
    pages: list[str] = []
    ext_b = 0
    plumber_pdf: Any = None
    try:
        for i in range(min(total, MAX_PDF_PAGES)):
            _chk(deadline)
            try:
                txt = (reader.pages[i].extract_text() or "").strip()
            except LimitReachedError:
                if plumber_pdf is None:
                    import pdfplumber

                    plumber_pdf = pdfplumber.open(io.BytesIO(raw_bytes))
                txt = (plumber_pdf.pages[i].extract_text() or "").strip() if i < len(plumber_pdf.pages) else ""
            ext_b += len(txt.encode("utf-8", errors="ignore"))
            if ext_b > MAX_EXTRACTED_TEXT_BYTES:
                raise ValueError("PDF text > MAX_EXTRACTED_TEXT_BYTES.")
            pages.append(txt)
    finally:
        if plumber_pdf is not None:
            plumber_pdf.close()
    return pages, total > MAX_PDF_PAGES


def _pdf_tables(raw_bytes: bytes, page_num: int, *, deadline: float | None = None) -> tuple[str, str | None]:
    _chk(deadline)
    lines: list[str] = []
    acc_chars = 0
    try:
        import pdfplumber

        with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
            if page_num < 1 or page_num > len(pdf.pages):
                return "", None
            for t_idx, table in enumerate(pdf.pages[page_num - 1].extract_tables() or [], start=1):
                _chk(deadline)
                if not table:
                    continue
                hdr = f"[Table {t_idx}]"
                lines.append(hdr)
                acc_chars += len(hdr) + 1
                for row in table:
                    _chk(deadline)
                    cells = [" ".join((c or "").split()) for c in row]
                    if any(cells):
                        row_txt = " | ".join(cells)
                        lines.append(row_txt)
                        acc_chars += len(row_txt) + 1
                        if acc_chars > MAX_TABLE_CHARS:
                            return _truncate("\n".join(lines), MAX_TABLE_CHARS), None
    except TimeoutError:
        raise
    except Exception as exc:
        return "", f"table extraction warning: {exc}"
    return _truncate("\n".join(lines), MAX_TABLE_CHARS), None


def _extract_docx_pages(raw_bytes: bytes, *, deadline: float | None = None) -> tuple[list[str], bool]:
    _chk(deadline)
    pages: list[list[str]] = [[]]
    brk = False
    ext_b = 0

    def ensure_page(idx: int) -> None:
        while len(pages) <= idx:
            pages.append([])

    def new_page(explicit: bool) -> None:
        nonlocal brk
        if explicit or not brk:
            pages.append([])
            brk = True

    def add_line_at(idx: int, text: str) -> None:
        nonlocal brk, ext_b
        clean = " ".join(text.split())
        if clean:
            ext_b += len(clean.encode("utf-8", errors="ignore"))
            if ext_b > MAX_EXTRACTED_TEXT_BYTES:
                raise ValueError("DOCX text > MAX_EXTRACTED_TEXT_BYTES.")
            ensure_page(idx)
            pages[idx].append(clean)
            brk = False

    def walk_p(p_elem: ET.Element) -> list[str]:
        segs: list[str] = []
        buf: list[str] = []
        for el in p_elem.iter():
            if (el.tag == f"{WORD_NS}br" and el.attrib.get(f"{WORD_NS}type") == "page") or el.tag == f"{WORD_NS}lastRenderedPageBreak":
                if buf:
                    segs.append("".join(buf))
                    buf = []
                segs.append("__EXPLICIT_BREAK__" if el.tag == f"{WORD_NS}br" else "__RENDERED_BREAK__")
            elif el.tag == f"{WORD_NS}t" and el.text:
                buf.append(el.text)
            elif el.tag == f"{WORD_NS}tab":
                buf.append("\t")
        return segs + (["".join(buf)] if buf else [])

    def walk_table(tbl_elem: ET.Element) -> None:
        nonlocal brk
        for tr in tbl_elem.findall(f"{WORD_NS}tr"):
            _chk(deadline)
            base_idx = len(pages) - 1
            cell_slices: list[list[list[str]]] = []
            max_offset = 0
            for tc in tr.findall(f"{WORD_NS}tc"):
                slices: list[list[str]] = [[]]
                offset, prev_break = 0, False
                for child in tc:
                    if child.tag == f"{WORD_NS}p":
                        for seg in walk_p(child):
                            if seg == "__EXPLICIT_BREAK__" or (seg == "__RENDERED_BREAK__" and not prev_break):
                                offset += 1
                                while len(slices) <= offset:
                                    slices.append([])
                                prev_break = True
                            elif seg != "__RENDERED_BREAK__" and seg.strip():
                                slices[offset].append(" ".join(seg.split()))
                                prev_break = False
                    elif child.tag == f"{WORD_NS}tbl":
                        walk_table(child)
                max_offset = max(max_offset, offset)
                cell_slices.append(slices)
            for off in range(max_offset + 1):
                row_cells = [" ".join(cs[off]) if off < len(cs) else "" for cs in cell_slices]
                if any(c.strip() for c in row_cells):
                    add_line_at(base_idx + off, " | ".join(row_cells))
            ensure_page(base_idx + max_offset)
            if max_offset > 0 and not pages[base_idx + max_offset]:
                brk = True

    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        info = zf.getinfo("word/document.xml")
        if info.file_size > MAX_DOCX_XML_BYTES:
            raise ValueError(f"DOCX word/document.xml exceeds {MAX_DOCX_XML_BYTES} bytes ({info.file_size}).")
        with zf.open(info, "r") as fh:
            xml_bytes = fh.read(MAX_DOCX_XML_BYTES + 1)
        if len(xml_bytes) > MAX_DOCX_XML_BYTES:
            raise ValueError(f"DOCX word/document.xml exceeded {MAX_DOCX_XML_BYTES} bytes during inflation.")
    body = ET.fromstring(xml_bytes).find(f"{WORD_NS}body")
    if body is None:
        return [""], True
    for child in body:
        _chk(deadline)
        if child.tag == f"{WORD_NS}p":
            for seg in walk_p(child):
                if seg == "__EXPLICIT_BREAK__":
                    new_page(explicit=True)
                elif seg == "__RENDERED_BREAK__":
                    new_page(explicit=False)
                else:
                    add_line_at(len(pages) - 1, seg)
        elif child.tag == f"{WORD_NS}tbl":
            walk_table(child)
    return (["\n".join(lines).strip() for lines in pages] or [""]), True


class _MultiMainHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[tuple[str, str]] = []
        self._ch = "Document Overview"
        self._cl: list[str] = []
        self._ign, self._main, self._hd, self._td = 0, 0, 0, 0
        self._sm, self._ic = False, False
        self._hb: list[str] = []
        self._tr: list[str] = []
        self._rc: list[str] = []
        self._cb: list[str] = []
        self._bb: list[str] = []
        self._all: list[str] = []

    def _active(self) -> bool:
        return self._ign == 0 and (not self._sm or self._main > 0)

    def _fs(self) -> None:
        body = "\n".join(self._cl).strip()
        if body:
            self.sections.append((self._ch, body))
        self._cl = []

    def _fb(self) -> None:
        if self._bb:
            txt = " ".join("".join(self._bb).split())
            if txt:
                self._cl.append(txt)
            self._bb = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._ign += 1
            return
        if self._ign > 0:
            return
        if t == "main":
            if not self._sm:
                self._sm = True
                self.sections.clear()
                self._cl.clear()
                self._ch = "Document Overview"
            self._main += 1
            return
        if not self._active():
            return
        if t in ("h1", "h2", "h3", "h4"):
            self._fb()
            self._hd += 1
            self._hb = []
        elif t == "table":
            self._fb()
            if self._td == 0:
                self._tr = []
            self._td += 1
        elif t == "tr" and self._td == 1:
            self._rc = []
        elif t in ("th", "td") and self._td == 1:
            self._ic, self._cb = True, []
        elif t in ("p", "li", "br") and self._td == 0 and self._hd == 0:
            self._fb()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._ign > 0:
            self._ign -= 1
            return
        if self._ign > 0:
            return
        if t == "main" and self._main > 0:
            self._fb()
            self._fs()
            self._main -= 1
            return
        if not self._active():
            return
        if t in ("h1", "h2", "h3", "h4") and self._hd > 0:
            self._hd -= 1
            if self._hd == 0:
                heading = " ".join("".join(self._hb).split())
                if heading:
                    self._fs()
                    self._ch = heading
                self._hb = []
        elif t in ("th", "td") and self._td == 1 and self._ic:
            self._rc.append(" ".join("".join(self._cb).split()))
            self._ic, self._cb = False, []
        elif t == "tr" and self._td == 1:
            if any(self._rc):
                self._tr.append(" | ".join(self._rc))
            self._rc = []
        elif t == "table" and self._td > 0:
            self._td -= 1
            if self._td == 0 and self._tr:
                self._cl.append("[Table]\n" + "\n".join(self._tr))
                self._tr = []
        elif t in ("p", "li") and self._td == 0 and self._hd == 0:
            self._fb()

    def handle_data(self, data: str) -> None:
        if self._ign > 0:
            return
        self._all.append(data)
        if not self._active():
            return
        if self._hd > 0:
            self._hb.append(data)
        elif self._ic:
            self._cb.append(data)
        elif self._td == 0:
            self._bb.append(data)

    def finalize(self) -> list[tuple[str, str]]:
        self._fb()
        self._fs()
        if not self.sections:
            self.sections.append(("Document", " ".join("".join(self._all).split())))
        return self.sections


def _html_secs(raw_bytes: bytes, *, deadline: float | None = None) -> list[tuple[str, str]]:
    _chk(deadline)
    if len(raw_bytes) > MAX_EXTRACTED_TEXT_BYTES:
        raise ValueError("HTML > MAX_EXTRACTED_TEXT_BYTES.")
    parser = _MultiMainHTMLParser()
    parser.feed(raw_bytes.decode("utf-8", errors="replace"))
    parser.close()
    sections = parser.finalize()
    if sum(len(h.encode("utf-8")) + len(b.encode("utf-8")) for h, b in sections) > MAX_EXTRACTED_TEXT_BYTES:
        raise ValueError("HTML text > MAX_EXTRACTED_TEXT_BYTES.")
    return sections


def _load_doc(
    lpa_code: str, raw_manifest: dict[str, Any] | None = None, *, allowed_lpas: set[str] | None = None, allow_mounted_fallback: bool = True, deadline: float | None = None
) -> tuple[_VerifiedDoc | None, str | None]:
    global _CACHE_BYTES
    _chk(deadline)
    root = raw_dir()
    if root is None or not root.is_dir() or root.is_symlink():
        return None, "RAW_DIR unavailable."
    if not LPA_CODE_RE.fullmatch(lpa_code):
        return None, f"Invalid LPA code: {lpa_code!r}."
    if allowed_lpas is not None and lpa_code not in allowed_lpas:
        return None, f"LPA {lpa_code} is outside the PR scope ({sorted(allowed_lpas)})."
    manifest, _ = _norm_man(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    entry = manifest.get(lpa_code)
    if entry is None:
        return None, f"LPA {lpa_code} is not present in raw/manifest.json."
    expected_sha = entry.get("sha256")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        return None, f"No verified binary stored for {lpa_code} (manifest status={entry.get('status')!r})."
    path = _safe_path(root, lpa_code, entry)
    if path is None:
        return None, f"Missing/unsafe path for {lpa_code}."

    stat = path.stat()
    cache_key = (lpa_code, str(path), expected_sha.lower())
    with _CACHE_LOCK:
        cached = _DOC_CACHE.get(cache_key)
        if cached is not None and (cached.size, cached.mtime_ns, cached.ino) == (stat.st_size, stat.st_mtime_ns, stat.st_ino):
            _DOC_CACHE.move_to_end(cache_key)
            return cached, None

    raw_bytes, read_err = _read_bytes(path, deadline=deadline)
    if read_err is not None or raw_bytes is None:
        return None, f"Failed to read {lpa_code}: {read_err}"

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    _put_dcache((str(path), stat.st_size, stat.st_mtime_ns, stat.st_ino), actual_sha.lower())
    if actual_sha.lower() != expected_sha.lower():
        return None, f"SHA-256 verification FAILED for {lpa_code} (expected {expected_sha[:12]}..., got {actual_sha[:12]}...); failing closed."

    file_type = _ftype(entry, path)
    pages_truncated, approx_pagination, pdf_bytes = False, False, None
    try:
        if file_type == "pdf":
            pages_text, pages_truncated = _pdf_pages(raw_bytes, deadline=deadline)
            pdf_bytes = raw_bytes
        elif file_type == "docx":
            pages_text, approx_pagination = _extract_docx_pages(raw_bytes, deadline=deadline)
        elif file_type == "html":
            pages_text = [f"## {title}\n{body}" for title, body in _html_secs(raw_bytes, deadline=deadline)]
        else:
            return None, f"Unsupported file_type {file_type!r} for {lpa_code}."
    except TimeoutError:
        raise
    except Exception as exc:
        return None, f"Failed to parse {file_type} for {lpa_code}: {exc}"

    mem_bytes = sum(len(p.encode("utf-8", errors="ignore")) for p in pages_text) + (len(pdf_bytes) if pdf_bytes else 0)
    doc = _VerifiedDoc(
        lpa_code=lpa_code, path=path, sha256=actual_sha, file_type=file_type, size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, ino=stat.st_ino, pages_text=pages_text, pdf_bytes=pdf_bytes,
        pages_truncated=pages_truncated, approx_pagination=approx_pagination, approx_mem_bytes=mem_bytes,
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
    return text if len(text) <= limit else text[:limit].rstrip() + f"\n[... truncated {limit}/{len(text)} ...]"


def _err(msg: str, ver: bool = False) -> dict[str, Any]:
    return {"ok": False, "verification_error": True, "error": msg} if ver else {"ok": False, "error": msg}


def list_raw_manifest_tool(
    lpa_code: str | None = None, raw_manifest: dict[str, Any] | None = None, *, allowed_lpas: set[str] | None = None, allow_mounted_fallback: bool = True, deadline: float | None = None
) -> dict[str, Any]:
    _chk(deadline)
    root = raw_dir()
    manifest, source_label = _norm_man(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    if not manifest:
        return _err("No raw/manifest.json.", True)
    if lpa_code is not None:
        code = lpa_code.strip()
        if not LPA_CODE_RE.fullmatch(code):
            return _err(f"Invalid LPA: {code!r}.")
        if allowed_lpas is not None and code not in allowed_lpas:
            return _err(f"LPA {code} out of scope.")
        codes = [code] if code in manifest else []
    else:
        codes = sorted(c for c in manifest if allowed_lpas is None or c in allowed_lpas)
    entries: list[dict[str, Any]] = []
    for code in codes:
        _chk(deadline)
        e = manifest[code]
        present, verified, page_count = False, False, None
        if root is not None and root.is_dir() and not root.is_symlink():
            p = _safe_path(root, code, e)
            present = p is not None
            exp = e.get("sha256")
            if p is not None and isinstance(exp, str) and len(exp) == 64:
                verified, page_count = _fresh_ver(code, p, exp, compute=True, deadline=deadline)
        entries.append({**{k: e.get(k) for k in ("lpa_name", "status", "file_type", "sha256", "bytes_written", "last_modified", "fetched_at_utc")},
            "lpa_code": code, "final_url": e.get("final_url") or e.get("url"), "file_present": present, "sha256_verified": verified, "page_count": page_count})
    out: dict[str, Any] = {"ok": True, "manifest_source": source_label, "count": len(entries), "entries": entries}
    truncated = False
    while entries and len(json.dumps(out, ensure_ascii=False)) > MAX_MANIFEST_CHARS:
        entries.pop()
        truncated, out["count"], out["truncated"] = True, len(entries), True
    if truncated:
        out["note"] = "Truncated; pass lpa_code."
    return out


def read_raw_page_tool(
    lpa_code: str, page: int, raw_manifest: dict[str, Any] | None = None, *, allowed_lpas: set[str] | None = None, allow_mounted_fallback: bool = True, deadline: float | None = None
) -> dict[str, Any]:
    if page < 1 or page > MAX_PAGE_ARG:
        return _err(f"Page {page} out of bounds.")
    doc, err = _load_doc(lpa_code.strip(), raw_manifest, allowed_lpas=allowed_lpas, allow_mounted_fallback=allow_mounted_fallback, deadline=deadline)
    if err is not None or doc is None:
        return _err(err or "Unavailable", True)
    total = len(doc.pages_text)
    if page > total:
        return _err(f"Page {page} > {total} for {doc.lpa_code}.")
    _chk(deadline)
    text_budget = MAX_PAGE_CHARS - MAX_TABLE_CHARS - 80 if doc.file_type == "pdf" else MAX_PAGE_CHARS
    text = _truncate(doc.pages_text[page - 1], text_budget)
    tables_md, table_warning = _pdf_tables(doc.pdf_bytes, page, deadline=deadline) if (doc.file_type == "pdf" and doc.pdf_bytes is not None) else ("", None)
    combined = f"{text}\n\n--- Extracted Tables (pdfplumber, same SHA-256 buffer) ---\n{tables_md}" if tables_md else text
    rel_name = f"raw/{doc.lpa_code}/{doc.path.name}"
    if doc.file_type == "html":
        first_line = doc.pages_text[page - 1].splitlines()[0] if doc.pages_text[page - 1] else ""
        sec_title = first_line.lstrip("#").strip() or f"Section {page}"
        return {
            "ok": True, "lpa_code": doc.lpa_code, "filename": rel_name, "file_type": "html", "sha256": doc.sha256,
            "paginated": False, "locator_type": "html_section", "section": page, "total_sections": total,
            "section_title": sec_title, "page": page, "total_pages": total, "pages_truncated": doc.pages_truncated,
            "approx_pagination": False, "content": _truncate(combined, MAX_PAGE_CHARS),
        }
    out_pg: dict[str, Any] = {
        "ok": True, "lpa_code": doc.lpa_code, "filename": rel_name, "file_type": doc.file_type, "sha256": doc.sha256,
        "paginated": True, "locator_type": "page", "page": page, "total_pages": total, "pages_truncated": doc.pages_truncated,
        "approx_pagination": doc.approx_pagination, "content": _truncate(combined, MAX_PAGE_CHARS),
    }
    if table_warning:
        out_pg["table_warning"] = table_warning
    return out_pg


def search_raw_text_tool(
    lpa_code: str, query: str, max_matches: int | None = None, raw_manifest: dict[str, Any] | None = None, *, allowed_lpas: set[str] | None = None, allow_mounted_fallback: bool = True, deadline: float | None = None
) -> dict[str, Any]:
    q = query.strip()
    if len(q) < 2 or len(q) > MAX_QUERY_LEN:
        return _err(f"Query must be 2..{MAX_QUERY_LEN} chars.")
    doc, err = _load_doc(lpa_code.strip(), raw_manifest, allowed_lpas=allowed_lpas, allow_mounted_fallback=allow_mounted_fallback, deadline=deadline)
    if err is not None or doc is None:
        return _err(err or "Unavailable", True)
    limit = DEFAULT_SEARCH_MATCHES if max_matches is None else max(1, min(max_matches, MAX_SEARCH_MATCHES_LIMIT))
    q_low = " ".join(q.split()).lower()
    matches: list[dict[str, Any]] = []
    page_order = list(range(1, len(doc.pages_text) + 1))
    if doc.file_type == "html":
        page_order.sort(key=lambda idx: 0 if ("[Table]" in doc.pages_text[idx - 1] or q_low in doc.pages_text[idx - 1].splitlines()[0].lower()) else 1)
    for p_idx in page_order:
        _chk(deadline)
        norm_txt = " ".join(doc.pages_text[p_idx - 1].split())
        low = norm_txt.lower()
        pos = low.find(q_low)
        while pos >= 0:
            matches.append({"page": p_idx, "snippet": norm_txt[max(0, pos - 120) : min(len(norm_txt), pos + len(q_low) + 180)]})
            if len(matches) >= limit:
                break
            pos = low.find(q_low, pos + len(q_low))
        if len(matches) >= limit:
            break
    out: dict[str, Any] = {
        "ok": True, "lpa_code": doc.lpa_code, "file_type": doc.file_type, "sha256": doc.sha256,
        "search_scope": "pypdf_page_text" if doc.file_type == "pdf" else f"{doc.file_type}_text_and_tables",
        "total_pages": len(doc.pages_text), "match_count": len(matches), "matches": matches,
    }
    while matches and len(json.dumps(out, ensure_ascii=False)) > MAX_SEARCH_CHARS:
        matches.pop()
        out["match_count"], out["truncated"] = len(matches), True
    return out


def execute_tool(
    name: str, arguments_json: str, raw_manifest: dict[str, Any] | None = None, *, allowed_lpas: set[str] | None = None, allow_mounted_fallback: bool = True, deadline: float | None = None
) -> dict[str, Any]:
    _chk(deadline)
    ctx: dict[str, Any] = {"raw_manifest": raw_manifest, "allowed_lpas": allowed_lpas, "allow_mounted_fallback": allow_mounted_fallback, "deadline": deadline}
    try:
        args = json.loads(arguments_json) if arguments_json else {}
    except ValueError as exc:
        return _err(f"Bad JSON args: {exc}")
    if not isinstance(args, dict):
        return _err("Args must be JSON object.")
    if name == "list_raw_manifest":
        lpa = args.get("lpa_code")
        return list_raw_manifest_tool(lpa_code=lpa, **ctx) if (lpa is None or isinstance(lpa, str)) else _err("lpa_code must be str|null.")
    if name == "read_raw_page":
        lpa, page = args.get("lpa_code"), args.get("page")
        return read_raw_page_tool(lpa, page, **ctx) if (isinstance(lpa, str) and type(page) is int) else _err("Need str lpa_code, int page.")
    if name == "search_raw_text":
        lpa, q, mm = args.get("lpa_code"), args.get("query"), args.get("max_matches")
        if not isinstance(lpa, str) or not isinstance(q, str) or (mm is not None and type(mm) is not int):
            return _err("Need lpa_code, query, max_matches.")
        return search_raw_text_tool(lpa, q, mm, **ctx)
    return _err(f"Unknown tool: {name!r}.")


def extract_all_source_urls(diff_text: str) -> list[tuple[str, str]]:
    cur_lpa: str | None = None
    urls: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            m = DIFF_PARSED_RE.match(line)
            cur_lpa = m.group(1)[:-5] if m else None
            continue
        if cur_lpa is None or line[:1] not in ("+", " ") or line.startswith("+++ "):
            continue
        for um in JSON_SOURCE_URL_RE.finditer(line[1:]):
            url = um.group(1).strip()
            if url and (cur_lpa, url) not in seen:
                seen.add((cur_lpa, url))
                urls.append((cur_lpa, url))
    return urls


def verify_missing_year_abstention(diff_text: str, miss_lpas: set[str]) -> list[str]:
    if not miss_lpas:
        return []
    cur_lpa: str | None = None
    pending_gbp_val = False
    violations: list[str] = []
    flagged: set[str] = set()
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            m = DIFF_PARSED_RE.match(line)
            cur_lpa, pending_gbp_val = (m.group(1)[:-5] if m else None), False
            continue
        if line.startswith("@@ "):
            pending_gbp_val = False
            continue
        if cur_lpa not in miss_lpas or cur_lpa in flagged or line[:1] not in ("+", " ") or line.startswith("+++ "):
            continue
        content = line[1:].strip()
        if pending_gbp_val and content:
            pending_gbp_val = False
            if not content.startswith("null"):
                flagged.add(cur_lpa)
                violations.append(f"LPA `{cur_lpa}` is `missing_2025_26` in raw/manifest.json, but parsed JSON contains non-null GBP value.")
                continue
        if _GBP_TRAILING_KEY_RE.search(content):
            pending_gbp_val = True
        if _GBP_NON_NULL_RE.search(content) or _BASIS_NON_REPORTED_RE.search(content) or _STATUS_NON_MISSING_RE.search(content):
            flagged.add(cur_lpa)
            violations.append(f"LPA `{cur_lpa}` is `missing_2025_26` in raw/manifest.json, but parsed JSON violates abstention (non-null GBP, basis, or status).")
    return violations


def extract_cited_refs(diff_text: str) -> tuple[list[tuple[str, int, str | None]], list[tuple[str, str, str | None]]]:
    cur_lpa: str | None = None
    block_lines: list[tuple[str, bool]] = []
    int_refs: list[tuple[str, int, str | None]] = []
    str_refs: list[tuple[str, str, str | None]] = []
    seen_int: set[tuple[str, int, str | None]] = set()
    seen_str: set[tuple[str, str, str | None]] = set()

    def flush_block(lpa: str | None) -> None:
        if not lpa or not block_lines:
            block_lines.clear()
            return
        urls: list[str | None] = []
        for txt, _ in block_lines:
            for um in JSON_SOURCE_URL_RE.finditer(txt):
                u = um.group(1).strip()
                if u and u not in urls:
                    urls.append(u)
        if not urls:
            urls = [None]
        for txt, is_added in block_lines:
            for pm in JSON_PAGE_NUM_RE.finditer(txt):
                val = pm.group(1)
                for ref_url in urls:
                    if val.isdigit():
                        pnum = int(val)
                        if 1 <= pnum <= MAX_PAGE_ARG and (lpa, pnum, ref_url) not in seen_int:
                            seen_int.add((lpa, pnum, ref_url))
                            int_refs.append((lpa, pnum, ref_url))
                    else:
                        label = val.strip('"').strip()
                        if 3 <= len(label) <= MAX_QUERY_LEN and (lpa, label, ref_url) not in seen_str:
                            seen_str.add((lpa, label, ref_url))
                            str_refs.append((lpa, label, ref_url))
            if is_added:
                for rm in PROSE_PAGE_RANGE_RE.finditer(txt):
                    p1 = int(rm.group(1))
                    p2 = int(rm.group(2)) if rm.group(2) else p1
                    if 1 <= p1 <= MAX_PAGE_ARG and p2 >= p1 and (p2 - p1) <= 6:
                        for p in range(p1, min(p2, MAX_PAGE_ARG) + 1):
                            for ref_url in urls:
                                if (lpa, p, ref_url) not in seen_int:
                                    seen_int.add((lpa, p, ref_url))
                                    int_refs.append((lpa, p, ref_url))
        block_lines.clear()

    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            flush_block(cur_lpa)
            m = DIFF_PARSED_RE.match(line)
            cur_lpa = m.group(1)[:-5] if m else None
        elif line.startswith("@@ "):
            flush_block(cur_lpa)
        elif cur_lpa is not None and line[:1] in ("+", " ") and not line.startswith("+++ "):
            content = line[1:]
            if "{" in content and block_lines:
                flush_block(cur_lpa)
            block_lines.append((content, line.startswith("+")))
            if "}" in content:
                flush_block(cur_lpa)
    flush_block(cur_lpa)
    return int_refs, str_refs


def _round_robin_cited_refs(
    refs: list[tuple[str, Any, str | None]],
) -> list[tuple[str, Any, str | None]]:
    """Spread the bounded upfront source-read budget across every in-scope LPA."""
    by_lpa: OrderedDict[str, list[tuple[str, Any, str | None]]] = OrderedDict()
    for ref in refs:
        by_lpa.setdefault(ref[0], []).append(ref)
    ordered: list[tuple[str, Any, str | None]] = []
    while any(by_lpa.values()):
        for lpa_refs in by_lpa.values():
            if lpa_refs:
                ordered.append(lpa_refs.pop(0))
    return ordered


def _url_match_status(cited_url: str | None, entry: dict[str, Any]) -> tuple[bool, str]:
    if not cited_url:
        return True, ""
    known = {str(entry.get("final_url") or "").strip(), str(entry.get("url") or "").strip(), str(entry.get("source_page") or "").strip()} - {""}
    subpages = entry.get("subpage_urls")
    if isinstance(subpages, list):
        known.update(str(u).strip() for u in subpages if isinstance(u, str) and u.strip())
    if not known:
        return False, f" [SOURCE_URL_MISMATCH: diff cites {cited_url} while trusted manifest has no approved URL]"
    if cited_url in known:
        return True, ""
    return False, f" [SOURCE_URL_MISMATCH: diff cites {cited_url} vs trusted manifest {sorted(known)[0]}]"


def build_upfront_extracts(
    diff_text: str, changed_files: list[str], raw_manifest: dict[str, Any] | None = None, *, allow_mounted_fallback: bool = True, deadline: float | None = None
) -> tuple[str, set[str], set[str], list[str]]:
    _chk(deadline)
    root = raw_dir()
    parsed_paths = [_norm_repo_path(p) for p in changed_files if _norm_repo_path(p).startswith("parsed/") and _norm_repo_path(p).endswith(".json")]
    scoped_lpas = extract_pr_lpa_scope(changed_files, diff_text)
    if not parsed_paths and not scoped_lpas:
        return "", set(), set(), []

    reasons: list[str] = []
    parsed_lpas: set[str] = set()
    for norm in sorted(set(parsed_paths)):
        stem = norm[len("parsed/") : -len(".json")]
        if LPA_CODE_RE.fullmatch(stem):
            parsed_lpas.add(stem)
        else:
            reasons.append(f"Unrecognized parsed file `{norm}`.")

    target_lpas = sorted(parsed_lpas | scoped_lpas)
    if not target_lpas:
        return "", set(), set(), reasons
    if root is None or not root.is_dir() or root.is_symlink():
        reasons.append("`/raw` not mounted; in-scope LPAs unverified.")
        return "- `/raw` corpus is not mounted on this reviewer instance.", set(), set(), reasons

    manifest, source_label = _norm_man(raw_manifest, root, allow_mounted_fallback=allow_mounted_fallback)
    if not manifest:
        reasons.append("Trusted `raw/manifest.json` unavailable.")
        return "- No trusted `raw/manifest.json` available.", set(), set(), reasons

    unexpected = _find_unexpected_files(root, manifest)
    if unexpected:
        reasons.append(f"Unexpected file(s) in `/raw` not declared in trusted manifest: {', '.join(unexpected[:5])}.")

    allowed = set(target_lpas)
    ctx: dict[str, Any] = {"raw_manifest": raw_manifest, "allowed_lpas": allowed, "allow_mounted_fallback": allow_mounted_fallback, "deadline": deadline}
    lines: list[str] = [
        "#### Manifest Provenance (`main` `raw/manifest.json`)" if source_label == "trusted_main" else "#### Manifest Provenance (UNPINNED mounted `/raw/manifest.json`)"
    ]
    if source_label != "trusted_main":
        reasons.append("Manifest fell back to mounted `/raw/manifest.json`.")
    if unexpected:
        lines.append(f"- UNEXPECTED_FILES_IN_RAW: {', '.join(unexpected[:5])}")

    ver_lpas: set[str] = set()
    ev_lpas: set[str] = set()
    miss_lpas: set[str] = set()
    for code in target_lpas:
        _chk(deadline)
        e = manifest.get(code)
        if not e:
            lines.append(f"- `{code}`: not listed in `raw/manifest.json`")
            reasons.append(f"LPA `{code}` not in `raw/manifest.json`.")
        elif e.get("status") == "missing_2025_26" and not e.get("sha256"):
            ver_lpas.add(code)
            miss_lpas.add(code)
            lines.append(f"- `{code}`: `missing_2025_26` (abstention enforced).")
        else:
            doc, err = _load_doc(code, **ctx)
            if err is None and doc is not None:
                ver_lpas.add(code)
                fname = e.get("local_path") or f"raw/{code}/{doc.path.name}"
                if doc.file_type == "html":
                    lines.append(
                        f"- `{code}`: VERIFIED filename=`{fname}`, sha256=`{doc.sha256[:16]}...`, html (unpaginated, sections={len(doc.pages_text)}), "
                        f"url={e.get('final_url') or e.get('url')}"
                    )
                else:
                    lines.append(
                        f"- `{code}`: VERIFIED filename=`{fname}`, sha256=`{doc.sha256[:16]}...`, {doc.file_type}, pages={len(doc.pages_text)}, "
                        f"approx={doc.approx_pagination}, url={e.get('final_url') or e.get('url')}"
                    )
            else:
                lines.append(f"- `{code}`: UNVERIFIED ({err})")
                reasons.append(f"Primary source for `{code}` unverified ({err}).")

    violations = verify_missing_year_abstention(diff_text, miss_lpas)
    reasons.extend(violations)
    ev_lpas.update(c for c in miss_lpas if not any(f"`{c}`" in v for v in violations))

    bad_urls: set[tuple[str, str]] = set()
    for code, url in extract_all_source_urls(diff_text):
        ok_url, note = _url_match_status(url, manifest.get(code) or {})
        if not ok_url and (code, url) not in bad_urls:
            bad_urls.add((code, url))
            reasons.append(f"Cited source_url for `{code}` ({url}) not in trusted raw/manifest.json.")
            lines.append(f"- `{code}`{note}")

    if not parsed_lpas:
        return _truncate("\n".join(lines), MAX_UPFRONT_CHARS), ver_lpas, ev_lpas, reasons

    int_refs, str_refs = extract_cited_refs(diff_text)
    used_c, pg_inc, attempts = len("\n".join(lines)), 0, 0
    seen_keys: set[tuple[str, int, str | None]] = set()

    def _full() -> bool:
        return attempts >= MAX_UPFRONT_ATTEMPTS or pg_inc >= MAX_UPFRONT_PAGES or used_c >= MAX_UPFRONT_CHARS

    def _emit(note: str) -> None:
        nonlocal used_c
        if used_c + len(note) <= MAX_UPFRONT_CHARS:
            lines.append(note)
            used_c += len(note)

    def append_page(code: str, page_num: int, reason: str, cited_url: str | None) -> None:
        nonlocal used_c, pg_inc, attempts
        _chk(deadline)
        if _full() or (code, page_num, cited_url) in seen_keys:
            return
        ok_u, mismatch = _url_match_status(cited_url, manifest.get(code) or {})
        attempts += 1
        seen_keys.add((code, page_num, cited_url))
        if not ok_u:
            if cited_url and (code, cited_url) not in bad_urls:
                bad_urls.add((code, cited_url))
                reasons.append(f"Cited source_url for `{code}` ({cited_url}) is not in trusted raw/manifest.json.")
            return _emit(f"\n#### `{code}` p.{page_num} ({reason}){mismatch}\nSkipped: untrusted source_url.\n")
        res = read_raw_page_tool(code, page_num, **ctx)
        if not res.get("ok"):
            reasons.append(f"Upfront page read failed for `{code}` p.{page_num}: {res.get('error')}")
            return _emit(f"\n#### `{code}` p.{page_num} ({reason}){mismatch}\nUnavailable: {res.get('error')}\n")
        body = str(res.get("content") or "")
        if not body.strip():
            reasons.append(f"Upfront page read returned empty text for `{code}` p.{page_num}.")
            return
        fname = str(res.get("filename") or f"raw/{code}")
        if res.get("file_type") == "html":
            loc = f"section {res['section']}/{res['total_sections']} ({res.get('section_title') or 'section'}, unpaginated)"
        else:
            loc = f"p.{res['page']}/{res['total_pages']}"
        hdr = f"\n#### `{code}` (`{fname}`, {res['file_type']}, sha256=`{str(res['sha256'])[:12]}...`) {loc} ({reason}){mismatch}\n```\n"
        rem = MAX_UPFRONT_CHARS - used_c - len(hdr) - 5
        if rem < 120:
            return
        block = f"{hdr}{_truncate(body, min(MAX_PAGE_CHARS, rem))}\n```\n"
        lines.append(block)
        used_c += len(block)
        pg_inc += 1
        ev_lpas.add(code)

    round_robin_int_refs = _round_robin_cited_refs(int_refs)
    round_robin_str_refs = _round_robin_cited_refs(str_refs)

    # Reserve the first cited page/section for each changed parsed record before
    # spending the bounded budget on additional citations from one LPA.
    first_label_refs: set[tuple[str, str, str | None]] = set()
    for code in sorted(parsed_lpas):
        if code in miss_lpas:
            continue
        first_page_ref = next((ref for ref in round_robin_int_refs if ref[0] == code), None)
        if first_page_ref is not None:
            append_page(code, int(first_page_ref[1]), "first cited page for changed parsed record", first_page_ref[2])
            continue
        first_label_ref = next((ref for ref in round_robin_str_refs if ref[0] == code), None)
        if first_label_ref is not None:
            label, ref_url = str(first_label_ref[1]), first_label_ref[2]
            first_label_refs.add((code, label, ref_url))
            attempts += 1
            hit = search_raw_text_tool(code, label, max_matches=1, **ctx)
            matches = hit.get("matches") if hit.get("ok") else []
            if matches:
                append_page(code, int(matches[0]["page"]), f"first cited label {label!r}", ref_url)

    for code, page_num, ref_url in round_robin_int_refs:
        if _full():
            break
        append_page(code, page_num, "cited in diff", ref_url)
    for code, label, ref_url in round_robin_str_refs:
        if _full():
            break
        if (code, label, ref_url) in first_label_refs:
            continue
        _chk(deadline)
        if not _url_match_status(ref_url, manifest.get(code) or {})[0]:
            continue
        attempts += 1
        hit = search_raw_text_tool(code, label, max_matches=2, **ctx)
        if not hit.get("ok"):
            reasons.append(f"Upfront label search failed for `{code}` ({label!r}): {hit.get('error')}")
            continue
        for m in hit.get("matches") or []:
            append_page(code, int(m["page"]), f"label {label!r}", ref_url)
    return _truncate("\n".join(lines), MAX_UPFRONT_CHARS), ver_lpas, ev_lpas, reasons
