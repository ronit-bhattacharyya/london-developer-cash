"""Resilient fetch provenance capture with pinned-IP SSRF guards (fail-closed, no browser fallback)."""
from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import ipaddress
import os
import re
import socket
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BOT_GATE_STATUSES = frozenset({403, 429, 503})
MAX_FETCH_BYTES = 50 * 1024 * 1024
_JS_CHALLENGE_RE = re.compile(r"(cf-browser-verification|just a moment|enable javascript|checking your browser|captcha)", re.I)
_PinnedMap = dict[tuple[str, int], str]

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

def _pin_url(url: str, *, resolve_dns: bool = True) -> tuple[str, int, str | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"Disallowed URL scheme or missing host: {url}")
    host, port = parts.hostname.lower(), parts.port or (443 if scheme == "https" else 80)
    if not resolve_dns:
        return host, port, None
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"DNS lookup returned no addresses for {url}")
    first_ip: str | None = None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        addr = (ip.ipv4_mapped or ip) if isinstance(ip, ipaddress.IPv6Address) else ip
        if not addr.is_global or any((addr.is_private, addr.is_loopback, addr.is_link_local, addr.is_reserved, addr.is_multicast, addr.is_unspecified)):
            raise ValueError(f"Disallowed non-public IP {ip} for {url}")
        first_ip = first_ip or str(addr)
    return host, port, first_ip


class _BoundedFP:
    """Prevent HTTPRedirectHandler from draining unbounded redirect response bodies."""
    def __init__(self, fp: Any) -> None:
        self._fp, self.closed = fp, False

    def read(self, _amt: int = -1) -> bytes:
        return b""
    def close(self) -> Any:
        self.closed = True
        return self._fp.close()
    def __getattr__(self, name: str) -> Any:
        return getattr(self._fp, name)

class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, pinned: _PinnedMap | None = None) -> None:
        self._pinned = pinned

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> urllib.request.Request | None:
        if req.get_method() == "HEAD" and code == 303:
            raise urllib.error.HTTPError(req.full_url, code, "HEAD redirect via 303 disallowed", headers, fp)
        host, port, ip = _pin_url(newurl)
        if self._pinned is not None and ip is not None:
            self._pinned[(host, port)] = ip
        out = super().redirect_request(req, fp, code, msg, headers, newurl)
        if out is not None and req.get_method() == "HEAD":
            out.method = "HEAD"
        return out

    def http_error_302(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any) -> Any:
        bfp: Any = _BoundedFP(fp)
        try:
            return super().http_error_302(req, bfp, code, msg, headers)
        except Exception:
            if not bfp.closed:
                bfp.close()
            raise

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

def safe_urlopen(req_or_url: urllib.request.Request | str, timeout: int = 15) -> Any:
    """Open HTTP(S) request pinned to validated global IP with SSRF-guarded redirects."""
    url = req_or_url if isinstance(req_or_url, str) else req_or_url.full_url
    host, port, ip = _pin_url(url)
    assert ip is not None
    pinned, ctx = {(host, port): ip}, ssl.create_default_context()

    def _connect(conn: http.client.HTTPConnection) -> socket.socket:
        target = pinned.get((conn.host.lower(), conn.port))
        if target is None:
            raise ValueError(f"Unpinned host {conn.host}:{conn.port}")
        return socket.create_connection((target, conn.port), conn.timeout, getattr(conn, "source_address", None))

    class _PinnedHTTP(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = _connect(self)
    class _PinnedHTTPS(http.client.HTTPSConnection):
        def connect(self) -> None:
            sock = _connect(self)
            try:
                self.sock = ctx.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise
    class _H(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
            return self.do_open(_PinnedHTTP, req)
    class _HS(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
            return self.do_open(_PinnedHTTPS, req, context=ctx)

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _H(), _HS(context=ctx), _SafeRedirectHandler(pinned)).open(req_or_url, timeout=timeout)

def _atomic_write_bytes(dest_path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".lcc_fetch_", dir=dest_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, dest_path)
    finally:
        tmp_path.unlink(missing_ok=True)

def _is_challenge_html(ctype: str, body: bytes) -> bool:
    return "html" in ctype.lower() and bool(_JS_CHALLENGE_RE.search(body[:8192].decode("utf-8", errors="ignore")))

def _default_http_fetch(
    url: str, timeout: int, max_bytes: int = MAX_FETCH_BYTES, request_headers: Mapping[str, str] | None = None
) -> tuple[bytes, str, int, str, str | None, str | None]:
    headers = {"User-Agent": "LCC-IFS-Harvester/1.0"}
    headers.update(request_headers or {})
    req = urllib.request.Request(url, headers=headers)
    with safe_urlopen(req, timeout=timeout) as resp:
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError(f"Response exceeded {max_bytes} byte limit for {url}")
        length = resp.headers.get("Content-Length")
        if length is not None and len(body) < int(length):
            raise ValueError(f"Incomplete response for {url}: received {len(body)} of {length} bytes")
        return body, resp.geturl(), int(getattr(resp, "status", 200)), resp.headers.get("Content-Type", ""), resp.headers.get("ETag"), resp.headers.get("Last-Modified")

def fetch_with_fallback(
    url: str, dest_path: Path, *, http_fetcher: Callable[[str, int], tuple[bytes, str, int, str, str | None, str | None]] | None = None,
    timeout: int = 20, max_bytes: int = MAX_FETCH_BYTES, request_headers: Mapping[str, str] | None = None,
) -> FetchProvenance:
    """Fetch HTTP(S) URL with pinned-IP SSRF guards, atomic writes, and fail-closed bot-gate handling."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    _pin_url(url, resolve_dns=False)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
    body, final_url, status, ctype, etag, last_mod = http_fetcher(url, timeout) if http_fetcher else _default_http_fetch(url, timeout, max_bytes, request_headers)
    if len(body) > max_bytes:
        raise ValueError(f"Response exceeded {max_bytes} byte limit for {url}")
    if status in BOT_GATE_STATUSES or _is_challenge_html(ctype, body):
        raise RuntimeError(f"Fetch blocked or JS-gated for {url} (HTTP {status}); browser fallback disabled")
    if status != 200 or not body:
        raise RuntimeError(f"HTTP fetch returned status {status} or empty body for {url}")
    _atomic_write_bytes(dest_path, body)
    return FetchProvenance(url, final_url, status, ctype, hashlib.sha256(body).hexdigest(), len(body), now_utc, "http", etag, last_mod)

def record_fetch_provenance(manifest: dict[str, Any], lpa_code: str, lpa_name: str, prov: FetchProvenance, local_path: str) -> dict[str, Any]:
    """Merge fetch provenance into raw/manifest.json without discarding unrelated keys."""
    entry = manifest[lpa_code] if isinstance(manifest.get(lpa_code), dict) else manifest.setdefault(lpa_code, {})
    entry.setdefault("lpa_name", lpa_name)
    entry.update({"source_url": prov.source_url, "final_url": prov.final_url, "http_status": prov.http_status, "content_type": prov.content_type, "sha256": prov.sha256, "bytes_written": prov.bytes_written, "fetched_at_utc": prov.fetched_at_utc, "capture_method": prov.capture_method, "local_path": local_path, "etag": prov.etag, "last_modified": prov.last_modified})
    return entry
