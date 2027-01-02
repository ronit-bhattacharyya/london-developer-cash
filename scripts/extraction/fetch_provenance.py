"""Resilient fetch provenance capture and deterministic HTML/DOCX pagination."""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

BOT_GATE_STATUSES = frozenset({403, 429, 503})
MAX_FETCH_BYTES = 50 * 1024 * 1024
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
_JS_CHALLENGE_RE = re.compile(r"(cf-browser-verification|just a moment|enable javascript|checking your browser|captcha)", re.I)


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


def _validate_http_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"Disallowed URL scheme or missing host: {url}")


def _is_challenge_html(content_type: str, body: bytes) -> bool:
    return "html" in content_type.lower() and len(body) <= 512_000 and bool(_JS_CHALLENGE_RE.search(body[:8192].decode("utf-8", errors="ignore")))


def _default_http_fetch(url: str, timeout: int, max_bytes: int = MAX_FETCH_BYTES) -> tuple[bytes, str, int, str, str | None, str | None]:
    _validate_http_url(url)
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "LCC-IFS-Harvester/1.0"}), timeout=timeout) as resp:
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError(f"Response exceeded {max_bytes} byte limit for {url}")
        return body, resp.geturl(), int(getattr(resp, "status", 200)), resp.headers.get("Content-Type", ""), resp.headers.get("ETag"), resp.headers.get("Last-Modified")


def fetch_with_fallback(
    url: str, dest_path: Path, *,
    http_fetcher: Callable[[str, int], tuple[bytes, str, int, str, str | None, str | None]] | None = None,
    browser_fallback: Callable[[str, Path], tuple[str, int, str]] | None = None,
    timeout: int = 20, max_bytes: int = MAX_FETCH_BYTES,
) -> FetchProvenance:
    """Fetch an HTTP(S) URL with bounded reads and verified browser fallback on bot/JS gates."""
    _validate_http_url(url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
    need_fallback, http_exc = False, None
    try:
        raw = http_fetcher(url, timeout) if http_fetcher else _default_http_fetch(url, timeout, max_bytes)
        body, final_url, status, ctype, etag, last_mod = raw
        if len(body) > max_bytes:
            raise ValueError(f"Response exceeded {max_bytes} byte limit for {url}")
        if status in BOT_GATE_STATUSES or _is_challenge_html(ctype, body):
            need_fallback = True
        else:
            dest_path.write_bytes(body)
            return FetchProvenance(url, final_url, status, ctype, hashlib.sha256(body).hexdigest(), len(body), now_utc, "http", etag, last_mod)
    except urllib.error.HTTPError as exc:
        if exc.code not in BOT_GATE_STATUSES:
            raise
        http_exc, need_fallback = exc, True

    if need_fallback and browser_fallback is not None:
        fd, tmp_name = tempfile.mkstemp(prefix=".lcc_fetch_", dir=dest_path.parent)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.unlink(missing_ok=True)
            final_url, status, ctype = browser_fallback(url, tmp_path)
            if not (200 <= status < 300) or status in BOT_GATE_STATUSES or not tmp_path.is_file():
                raise RuntimeError(f"Browser fallback failed (HTTP {status}) or wrote no fresh file for {url}")
            with tmp_path.open("rb") as fh:
                body = fh.read(max_bytes + 1)
            if not body or len(body) > max_bytes or _is_challenge_html(ctype, body):
                raise RuntimeError(f"Browser fallback returned empty, blocked, or oversized body for {url}")
            tmp_path.replace(dest_path)
            return FetchProvenance(url, final_url, status, ctype, hashlib.sha256(body).hexdigest(), len(body), now_utc, "browser_render")
        finally:
            tmp_path.unlink(missing_ok=True)
    if http_exc is not None:
        raise http_exc
    raise RuntimeError(f"Fetch blocked or JS-gated for {url} and no browser fallback supplied")


def record_fetch_provenance(manifest: dict[str, Any], lpa_code: str, lpa_name: str, prov: FetchProvenance, local_path: str) -> dict[str, Any]:
    """Merge fetch provenance into raw/manifest.json without discarding unrelated keys."""
    entry = manifest.setdefault(lpa_code, {})
    if not isinstance(entry, dict):
        entry = manifest[lpa_code] = {}
    entry.setdefault("lpa_name", lpa_name)
    entry.update({"source_url": prov.source_url, "final_url": prov.final_url, "http_status": prov.http_status, "content_type": prov.content_type, "sha256": prov.sha256, "bytes_written": prov.bytes_written, "fetched_at_utc": prov.fetched_at_utc, "capture_method": prov.capture_method, "local_path": local_path, "etag": prov.etag, "last_modified": prov.last_modified})
    return entry


def extract_html_sections(html_text: str) -> dict[str, str]:
    """Extract HTML text keyed by 'all' plus data-page/id anchors; disambiguate conflicting keys."""
    stack: list[tuple[str, str, str]] = []
    all_parts: list[str] = []
    by_dp: dict[str, list[str]] = {}
    by_id: dict[str, list[str]] = {}
    class _P(HTMLParser):
        skip = 0
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            self.skip += t in {"script", "style"}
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
                for dp in {s[1] for s in stack if s[1] and s[1] != "all"}:
                    by_dp.setdefault(dp, []).append(txt)
                for el in {s[2] for s in stack if s[2] and s[2] != "all"}:
                    by_id.setdefault(el, []).append(txt)
    p = _P(convert_charrefs=True)
    p.feed(html_text)
    p.close()
    dp_map, id_map = {k: " ".join(v) for k, v in by_dp.items()}, {k: " ".join(v) for k, v in by_id.items()}
    res = {"all": " ".join(all_parts)}
    for k in sorted(set(dp_map) | set(id_map)):
        dv, iv = dp_map.get(k), id_map.get(k)
        if dv is not None and iv is not None and dv != iv:
            res[f"data-page:{k}"], res[f"id:{k}"] = dv, iv
        else:
            res[k] = dv if dv is not None else (iv or "")
    return res


def normalize_docx_pagination(docx_path: Path, *, pdf_converter: Callable[[Path, Path], Path] | None = None) -> tuple[dict[int, str], str]:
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
