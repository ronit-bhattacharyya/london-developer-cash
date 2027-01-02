"""Deterministic HTML section parsing and DOCX pagination normalization."""
from __future__ import annotations

import importlib
import tempfile
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path

_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_P_STOP = frozenset(
    {"table", "ul", "ol", "dl", "section", "article", "div", "aside", "header", "footer", "main", "nav", "blockquote", "form"}
)
_P_CLOSERS = _P_STOP | frozenset({"pre", "hr"}) | _HEADINGS
_RESERVED_KEYS = frozenset({"all", "html"})
_NS_PREFIXES = ("id:", "data-page:")
_IMPLIED_CLOSE: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    **{b: (frozenset({"p"}), _P_STOP) for b in _P_CLOSERS},
    "p": (frozenset({"p"}) | _HEADINGS, _P_STOP),
    **{h: (frozenset({"p"}) | _HEADINGS, frozenset({"table", "ul", "ol"})) for h in _HEADINGS},
    "li": (frozenset({"li"}), frozenset({"ul", "ol"})),
    "dt": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "dd": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "tr": (frozenset({"tr"}), frozenset({"table"})),
    "td": (frozenset({"td", "th"}), frozenset({"table", "tr"})),
    "th": (frozenset({"td", "th"}), frozenset({"table", "tr"})),
    "option": (frozenset({"option"}), frozenset({"select"})),
}


def extract_html_sections(html_text: str) -> dict[str, str]:
    """Extract HTML text keyed by 'all' plus data-page/id anchors; fail closed on duplicates/clashes."""
    stack: list[tuple[str, list[str] | None, list[str] | None]] = []
    all_parts: list[str] = []
    dp_occs: dict[str, list[list[str]]] = {}
    id_occs: dict[str, list[list[str]]] = {}

    class _SectionParser(HTMLParser):
        skip = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            self.skip += t in {"script", "style"}
            if t in _IMPLIED_CLOSE:
                close_on, stop_at = _IMPLIED_CLOSE[t]
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i][0] in close_on:
                        del stack[i:]
                        break
                    if stack[i][0] in stop_at:
                        break
            am = {k.lower(): (v or "").strip() for k, v in attrs}
            el = am.get("id", "")
            id_buf: list[str] | None = [] if el and el not in _RESERVED_KEYS else None
            if id_buf is not None:
                id_occs.setdefault(el, []).append(id_buf)
            if t not in _VOID_TAGS:
                dp = am.get("data-page", "")
                dp_buf: list[str] | None = [] if dp and dp not in _RESERVED_KEYS else None
                if dp_buf is not None:
                    dp_occs.setdefault(dp, []).append(dp_buf)
                stack.append((t, dp_buf, id_buf))

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            self.skip -= bool(self.skip and t in {"script", "style"})
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == t:
                    del stack[i:]
                    break

        def handle_data(self, data: str) -> None:
            txt = "" if self.skip else data.strip()
            if txt:
                all_parts.append(txt)
                for _, dp_buf, id_buf in stack:
                    if dp_buf is not None:
                        dp_buf.append(txt)
                    if id_buf is not None:
                        id_buf.append(txt)

    parser = _SectionParser(convert_charrefs=True)
    parser.feed(html_text)
    parser.close()
    dp_map: dict[str, str] = {}
    id_map: dict[str, str] = {}
    amb_dp: set[str] = set()
    amb_id: set[str] = set()
    for k, occs in dp_occs.items():
        texts = {" ".join(v) for v in occs}
        if len(texts) > 1:
            amb_dp.add(k)
        else:
            dp_map[k] = next(iter(texts))
    for k, occs in id_occs.items():
        if len(occs) > 1:
            amb_id.add(k)
        else:
            id_map[k] = " ".join(occs[0])
    res = {"all": " ".join(all_parts)}
    for k in sorted(set(dp_map) | set(id_map)):
        dv, iv = dp_map.get(k), id_map.get(k)
        if k.startswith(_NS_PREFIXES) or k in amb_dp or k in amb_id or (dv is not None and iv is not None and dv != iv):
            if dv is not None:
                res[f"data-page:{k}"] = dv
            if iv is not None:
                res[f"id:{k}"] = iv
        else:
            res[k] = dv if dv is not None else (iv or "")
    return res


def normalize_docx_pagination(
    docx_path: Path, *, pdf_converter: Callable[[Path, Path], Path] | None = None
) -> tuple[dict[int, str], str]:
    """Standalone helper for future DOCX wiring: 1-based page text via PDF converter or OOXML breaks."""
    if pdf_converter is not None:
        with tempfile.TemporaryDirectory(prefix="lcc_docx_") as td:
            from pypdf import PdfReader

            reader = PdfReader(str(pdf_converter(docx_path, Path(td) / f"{docx_path.stem}.pdf")))
            return ({i + 1: p.extract_text() or "" for i, p in enumerate(reader.pages)}, "converted_pdf")
    try:
        _ev = importlib.import_module("scripts.extract_and_validate")
    except ImportError:
        _ev = importlib.import_module("extract_and_validate")
    return _ev.extract_docx_pages_with_table_breaks(docx_path), "ooxml_breaks"
