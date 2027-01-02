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
_RESERVED_KEYS = frozenset({"all", "html"})
_IMPLIED_CLOSE: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "p": (frozenset({"p"}) | _HEADINGS, frozenset({"table", "ul", "ol", "section", "article"})),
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
    """Extract HTML text keyed by 'all' plus data-page/id anchors; disambiguate conflicting keys."""
    stack: list[tuple[str, str, str]] = []
    all_parts: list[str] = []
    by_dp: dict[str, list[str]] = {}
    by_id: dict[str, list[str]] = {}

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
            if t not in _VOID_TAGS:
                am = {k.lower(): (v or "").strip() for k, v in attrs}
                stack.append((t, am.get("data-page", ""), am.get("id", "")))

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
                for dp in {s[1] for s in stack if s[1] and s[1] not in _RESERVED_KEYS}:
                    by_dp.setdefault(dp, []).append(txt)
                for el in {s[2] for s in stack if s[2] and s[2] not in _RESERVED_KEYS}:
                    by_id.setdefault(el, []).append(txt)

    parser = _SectionParser(convert_charrefs=True)
    parser.feed(html_text)
    parser.close()
    dp_map = {k: " ".join(v) for k, v in by_dp.items()}
    id_map = {k: " ".join(v) for k, v in by_id.items()}
    res = {"all": " ".join(all_parts)}
    for k in sorted(set(dp_map) | set(id_map)):
        dv, iv = dp_map.get(k), id_map.get(k)
        if dv is not None and iv is not None and dv != iv:
            res[f"data-page:{k}"], res[f"id:{k}"] = dv, iv
        else:
            res[k] = dv if dv is not None else (iv or "")
    return res


def normalize_docx_pagination(
    docx_path: Path, *, pdf_converter: Callable[[Path, Path], Path] | None = None
) -> tuple[dict[int, str], str]:
    """Return 1-based DOCX page text using deterministic PDF conversion or OOXML breaks."""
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
