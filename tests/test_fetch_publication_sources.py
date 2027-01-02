from __future__ import annotations

import hashlib
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import fetch_publication_sources as fetch_module


def _provenance(body: bytes) -> SimpleNamespace:
    return SimpleNamespace(sha256=hashlib.sha256(body).hexdigest(), bytes_written=len(body))


def test_city_origin_retry_requires_exact_manifest_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = b"pinned official IFS bytes"
    calls: list[str] = []

    def fake_fetch(url: str, target: Path, *, max_bytes: int) -> SimpleNamespace:
        calls.append(url)
        if url == fetch_module.CITY_IFS_URL:
            raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)
        target.write_bytes(body)
        return _provenance(body)

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)
    target = tmp_path / "raw" / "E09000001" / "ifs.pdf"

    result = fetch_module._fetch_pinned_source(
        fetch_module.CITY_IFS_URL,
        target,
        hashlib.sha256(body).hexdigest(),
        len(body),
    )

    assert calls == [fetch_module.CITY_IFS_URL, fetch_module.SOURCE_FETCH_MIRRORS[fetch_module.CITY_IFS_URL]]
    assert target.read_bytes() == body
    assert result.sha256 == hashlib.sha256(body).hexdigest()


def test_city_origin_retry_rejects_mismatched_mirror_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_fetch(url: str, target: Path, *, max_bytes: int) -> SimpleNamespace:
        calls.append(url)
        if url == fetch_module.CITY_IFS_URL:
            raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)
        body = b"different edition"
        target.write_bytes(body)
        return _provenance(body)

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)
    target = tmp_path / "raw" / "E09000001" / "ifs.pdf"

    with pytest.raises(ValueError, match="checksum and byte count"):
        fetch_module._fetch_pinned_source(fetch_module.CITY_IFS_URL, target, "0" * 64, 25)

    assert len(calls) == 2
    assert not target.exists()


def test_non_403_errors_do_not_use_city_origin_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_fetch(url: str, target: Path, *, max_bytes: int) -> SimpleNamespace:
        calls.append(url)
        raise urllib.error.HTTPError(url, 503, "unavailable", {}, None)

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)
    target = tmp_path / "raw" / "E09000001" / "ifs.pdf"

    with pytest.raises(urllib.error.HTTPError) as error:
        fetch_module._fetch_pinned_source(fetch_module.CITY_IFS_URL, target, "0" * 64, 25)

    assert error.value.code == 503
    assert error.value.__notes__ == [f"pinned_source_url={fetch_module.CITY_IFS_URL}"]
    assert calls == [fetch_module.CITY_IFS_URL]
    assert not target.exists()


def test_city_origin_retry_failure_reports_both_urls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_fetch(url: str, target: Path, *, max_bytes: int) -> SimpleNamespace:
        calls.append(url)
        raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)
    target = tmp_path / "raw" / "E09000001" / "ifs.pdf"

    with pytest.raises(urllib.error.HTTPError) as error:
        fetch_module._fetch_pinned_source(fetch_module.CITY_IFS_URL, target, "0" * 64, 25)

    assert error.value.__notes__ == [
        f"primary_source_url={fetch_module.CITY_IFS_URL}",
        f"retry_source_url={fetch_module.SOURCE_FETCH_MIRRORS[fetch_module.CITY_IFS_URL]}",
    ]
    assert calls == [fetch_module.CITY_IFS_URL, fetch_module.SOURCE_FETCH_MIRRORS[fetch_module.CITY_IFS_URL]]
    assert not target.exists()


def test_lbbd_retry_uses_generic_user_agent_and_still_pins_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = b"pinned LBBD AMR/IFS bytes"
    calls: list[tuple[str, dict[str, str] | None]] = []

    def fake_fetch(
        url: str, target: Path, *, max_bytes: int, request_headers: dict[str, str] | None = None
    ) -> SimpleNamespace:
        calls.append((url, request_headers))
        if request_headers is None:
            raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)
        assert request_headers == {"User-Agent": "Mozilla/5.0"}
        target.write_bytes(body)
        return _provenance(body)

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)
    target = tmp_path / "raw" / "E09000002" / "ifs.pdf"

    result = fetch_module._fetch_pinned_source(
        fetch_module.LBBD_IFS_URL,
        target,
        hashlib.sha256(body).hexdigest(),
        len(body),
    )

    assert calls == [
        (fetch_module.LBBD_IFS_URL, None),
        (fetch_module.LBBD_IFS_URL, {"User-Agent": "Mozilla/5.0"}),
    ]
    assert target.read_bytes() == body
    assert result.sha256 == hashlib.sha256(body).hexdigest()
