"""Tests for pinned-IP SSRF fetch guards, bounded redirects, and HEAD polling."""
from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import ssl
import urllib.error
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import daily_sync
from scripts.extraction import fetch_provenance as fp


def _pub_dns(host: str, *_a: Any, **_k: Any) -> list[tuple[Any, ...]]:
    ip = "169.254.169.254" if host == "meta" else ("127.0.0.1" if host in {"127.0.0.1", "evil.test"} else "93.184.216.34")
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

def test_fetch_http_provenance_atomic_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dest, payload, swaps = tmp_path / "ifs.pdf", b"%PDF-1.4 fake bytes", []
    dest.write_bytes(b"old")
    real_replace = os.replace
    monkeypatch.setattr(fp.os, "replace", lambda src, dst: (swaps.append((Path(src), Path(dst))), real_replace(src, dst))[1])
    prov = fp.fetch_with_fallback("https://council.gov.uk/ifs", dest, http_fetcher=lambda _u, _t: (payload, "https://council.gov.uk/final/ifs.pdf", 200, "application/pdf", '"e1"', "Tue, 01 Dec 2026 00:00:00 GMT"))
    assert (prov.capture_method, prov.http_status, prov.bytes_written) == ("http", 200, len(payload))
    assert prov.sha256 == hashlib.sha256(payload).hexdigest() and dest.read_bytes() == payload
    assert len(swaps) == 1 and swaps[0][0] != dest and swaps[0][1] == dest and not list(tmp_path.glob(".lcc_fetch_*"))
    merged = fp.record_fetch_provenance({"E09000004": {"existing_note": "keep"}}, "E09000004", "Bexley", prov, "E09000004/ifs.pdf")
    assert merged["existing_note"] == "keep" and merged["final_url"] == prov.final_url
    for st, body, ctype, match in (
        (206, b"part", "application/pdf", "status 206"), (404, b"no", "text/html", "status 404"), (200, b"", "application/pdf", "empty body"),
        (403, b"denied", "text/html", "blocked or JS-gated"), (200, b"<html>Just a moment... enable javascript</html>" + b"x" * 512_001, "text/html", "blocked or JS-gated"),
    ):
        with pytest.raises(RuntimeError, match=match):
            fp.fetch_with_fallback("https://council.gov.uk/ifs", dest, http_fetcher=lambda _u, _t, s=st, b=body, c=ctype: (b, "https://council.gov.uk/ifs", s, c, None, None))
    with pytest.raises(ValueError, match="exceeded"):
        fp.fetch_with_fallback("https://council.gov.uk/big", dest, max_bytes=4, http_fetcher=lambda _u, _t: (b"12345", "https://council.gov.uk/big", 200, "application/pdf", None, None))
    with pytest.raises(ValueError, match="Disallowed URL scheme"):
        fp.fetch_with_fallback("file:///etc/passwd", dest)
    with pytest.raises(ValueError, match="positive"):
        fp.fetch_with_fallback("https://council.gov.uk/ifs", dest, max_bytes=-2, http_fetcher=lambda _u, _t: pytest.fail("fetch called"))
    assert dest.read_bytes() == payload

def test_default_fetch_rejects_truncated_content_length(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = SimpleNamespace(status=200, headers={"Content-Length": "9"}, read=lambda _n: b"short", geturl=lambda: "https://council.gov.uk/ifs")
    monkeypatch.setattr(fp, "safe_urlopen", lambda *_a, **_k: nullcontext(resp))
    with pytest.raises(ValueError, match="Incomplete response"):
        fp._default_http_fetch("https://council.gov.uk/ifs", timeout=2)

def test_safe_urlopen_pins_ip_preserves_host_and_sni(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, dns_calls, sni, sent = [], [], [], []
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *_a, **_k: (dns_calls.append(host), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if len(dns_calls) == 1 else "127.0.0.1", 443))])[1])
    class _FakeSock:
        def sendall(self, data: bytes) -> None: sent.append(data)
        def makefile(self, *_a: Any, **_k: Any) -> Any: return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: text/plain\r\n\r\nok")
        def close(self) -> None: pass
    monkeypatch.setattr(socket, "create_connection", lambda addr, *_a, **_k: (calls.append(addr), _FakeSock())[1])
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", lambda _self, sock, server_hostname=None: (sni.append(server_hostname), sock)[1])
    with fp.safe_urlopen(urllib.request.Request("https://council.gov.uk/ifs.pdf"), timeout=5) as resp:
        assert resp.read() == b"ok"
    assert calls == [("93.184.216.34", 443)] and sni == ["council.gov.uk"] and len(dns_calls) == 1 and b"Host: council.gov.uk\r\n" in b"".join(sent)

def test_safe_redirect_bounds_body_blocks_ssrf_and_rejects_head_303(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _pub_dns)
    class _SpyFP:
        def __init__(self) -> None: self.closed = False
        def read(self, *_a: Any) -> bytes: raise AssertionError("unbounded redirect body read")
        def close(self) -> None: self.closed = True
    handler, fp1, fp2 = fp._SafeRedirectHandler(), _SpyFP(), _SpyFP()
    with pytest.raises(ValueError, match="non-public IP"):
        handler.http_error_302(urllib.request.Request("https://council.gov.uk/ifs"), fp1, 302, "Found", {"location": "http://meta/latest/meta-data/"})
    with pytest.raises(urllib.error.HTTPError, match="303"):
        handler.http_error_303(urllib.request.Request("https://council.gov.uk/ifs", method="HEAD"), fp2, 303, "See Other", {"location": "https://council.gov.uk/other"})
    out = handler.redirect_request(urllib.request.Request("https://council.gov.uk/ifs", method="HEAD"), None, 302, "Found", {}, "https://council.gov.uk/new")
    assert fp1.closed and fp2.closed and out is not None and out.get_method() == "HEAD"

def test_check_remote_headers_uses_safe_urlopen_and_last_head_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lpas, manifest = tmp_path / "lpas.csv", tmp_path / "manifest.json"
    lpas.write_text("lpa_code,lpa_name,seed_ifs_2025_26_url\nE09000001,City of London,https://city.gov.uk/ifs.pdf\n", encoding="utf-8")
    manifest.write_text(json.dumps({"E09000001": {"source_url": "https://city.gov.uk/old.pdf", "final_url": "https://city.gov.uk/old.pdf", "capture_method": "http", "sha256": "abc"}}), encoding="utf-8")
    monkeypatch.setattr(socket, "getaddrinfo", _pub_dns)
    monkeypatch.setattr(daily_sync.urllib.request, "urlopen", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("raw urlopen")))
    class _FakeResp:
        status, headers = 200, {"ETag": '"e1"', "Last-Modified": "Wed, 02 Dec 2026 00:00:00 GMT", "Content-Type": "application/pdf"}
        def __enter__(self) -> _FakeResp: return self
        def __exit__(self, *_a: Any) -> None: pass
        def geturl(self) -> str: return "https://city.gov.uk/redirected.pdf"
    monkeypatch.setattr(daily_sync, "safe_urlopen", lambda *_a, **_k: _FakeResp())
    daily_sync.check_remote_headers(lpas, manifest)
    entry = json.loads(manifest.read_text(encoding="utf-8"))["E09000001"]
    assert entry["capture_method"] == "http" and entry["final_url"] == "https://city.gov.uk/old.pdf" and entry["sha256"] == "abc"
    assert entry["last_head_final_url"] == "https://city.gov.uk/redirected.pdf" and entry["last_head_status"] == 200 and entry["last_head_capture_method"] == "http_head" and "checked_at_utc" in entry
