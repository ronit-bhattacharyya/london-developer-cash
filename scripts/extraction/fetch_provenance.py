"""Resilient fetch provenance capture and deterministic HTML/DOCX pagination."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BOT_GATE_STATUSES = frozenset({403, 429, 503})
_JS_CHALLENGE_RE = re.compile(
    r"(cf-browser-verification|just a moment|enable javascript|checking your browser|captcha)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FetchProvenance:
    """Audit provenance captured when fetching a raw council IFS document."""

    source_url: str
    final_url: str
    http_status: int
    content_type: str
    sha256: str
    bytes_written: int
    fetched_at_utc: str
    capture_method: str
    etag: str | None = None
    last_modified: str | None = None


def _is_challenge_html(content_type: str, body: bytes) -> bool:
    if "html" not in content_type.lower() or len(body) > 512_000:
        return False
    return bool(_JS_CHALLENGE_RE.search(body[:8192].decode("utf-8", errors="ignore")))


def _default_http_fetch(url: str, timeout: int) -> tuple[bytes, str, int, str, str | None, str | None]:
    req = urllib.request.Request(url, headers={"User-Agent": "LCC-IFS-Harvester/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return (
            resp.read(),
            resp.geturl(),
            int(getattr(resp, "status", 200)),
            resp.headers.get("Content-Type", ""),
            resp.headers.get("ETag"),
            resp.headers.get("Last-Modified"),
        )


def fetch_with_fallback(
    url: str,
    dest_path: Path,
    *,
    http_fetcher: Callable[[str, int], tuple[bytes, str, int, str, str | None, str | None]] | None = None,
    browser_fallback: Callable[[str, Path], tuple[str, int, str]] | None = None,
    timeout: int = 20,
) -> FetchProvenance:
    """Fetch a URL via HTTP and fall back to rendered browser capture on bot/JS gates."""
    fetcher = http_fetcher or _default_http_fetch
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
    need_fallback = False
    http_exc: Exception | None = None
    try:
        body, final_url, status, ctype, etag, last_mod = fetcher(url, timeout)
        if status in BOT_GATE_STATUSES or _is_challenge_html(ctype, body):
            need_fallback = True
        else:
            dest_path.write_bytes(body)
            return FetchProvenance(
                url, final_url, status, ctype, hashlib.sha256(body).hexdigest(), len(body), now_utc, "http", etag, last_mod
            )
    except urllib.error.HTTPError as exc:
        http_exc = exc
        if exc.code in BOT_GATE_STATUSES:
            need_fallback = True
        else:
            raise

    if need_fallback and browser_fallback is not None:
        final_url, status, ctype = browser_fallback(url, dest_path)
        body = dest_path.read_bytes()
        return FetchProvenance(
            url, final_url, status, ctype, hashlib.sha256(body).hexdigest(), len(body), now_utc, "browser_render"
        )
    if http_exc is not None:
        raise http_exc
    raise RuntimeError(f"Fetch blocked or JS-gated for {url} and no browser fallback supplied")


def record_fetch_provenance(
    manifest: dict[str, Any], lpa_code: str, lpa_name: str, prov: FetchProvenance, local_path: str
) -> dict[str, Any]:
    """Merge fetch provenance into raw/manifest.json without discarding unrelated keys."""
    entry = manifest.setdefault(lpa_code, {})
    if not isinstance(entry, dict):
        entry = {}
        manifest[lpa_code] = entry
    entry.setdefault("lpa_name", lpa_name)
    entry.update(
        {
            "source_url": prov.source_url,
            "final_url": prov.final_url,
            "http_status": prov.http_status,
            "content_type": prov.content_type,
            "sha256": prov.sha256,
            "bytes_written": prov.bytes_written,
            "fetched_at_utc": prov.fetched_at_utc,
            "capture_method": prov.capture_method,
            "local_path": local_path,
            "etag": prov.etag,
            "last_modified": prov.last_modified,
        }
    )
    return entry


def extract_html_sections(html_text: str) -> dict[str, str]:
    """Extract HTML text keyed by 'all' plus stable anchor id and data-page attributes."""
    from html.parser import HTMLParser

    void = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
    stack: list[tuple[str, str, str]] = []
    out: dict[str, list[str]] = {"all": []}
    by_id: dict[str, list[str]] = {}

    class _P(HTMLParser):
        skip = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            self.skip += t in {"script", "style"}
            if t not in void:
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
                out["all"].append(txt)
                for dp in {s[1] for s in stack if s[1] and s[1] != "all"}:
                    out.setdefault(dp, []).append(txt)
                for el in {s[2] for s in stack if s[2] and s[2] != "all"}:
                    by_id.setdefault(el, []).append(txt)

    p = _P(convert_charrefs=True)
    p.feed(html_text)
    p.close()
    res = {k: " ".join(v) for k, v in out.items()}
    return {**{k: " ".join(v) for k, v in by_id.items()}, **res}


def normalize_docx_pagination(
    docx_path: Path,
    *,
    pdf_converter: Callable[[Path, Path], Path] | None = None,
) -> tuple[dict[int, str], str]:
    """Return 1-based DOCX page text using deterministic PDF conversion or OOXML breaks."""
    if pdf_converter is not None:
        with tempfile.TemporaryDirectory(prefix="lcc_docx_") as td:
            pdf_out = pdf_converter(docx_path, Path(td) / f"{docx_path.stem}.pdf")
            from pypdf import PdfReader

            reader = PdfReader(str(pdf_out))
            return ({i + 1: p.extract_text() or "" for i, p in enumerate(reader.pages)}, "converted_pdf")

    import importlib

    try:
        _ev = importlib.import_module("scripts.extract_and_validate")
    except ImportError:
        _ev = importlib.import_module("extract_and_validate")
    return _ev.extract_docx_pages_with_table_breaks(docx_path), "ooxml_breaks"
