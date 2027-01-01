"""Unit & regression tests for Story H5 daily_sync provenance preservation & Stage 2.2 wiring."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import scripts.daily_sync as daily_sync


class _DummyHeadResponse:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers

    def __enter__(self) -> _DummyHeadResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def test_h5_1_check_remote_headers_preserves_sha256_and_local_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#142: ETag / Last-Modified update must merge into manifest[code] without wiping sha256 or local_path."""
    lpas_csv = tmp_path / "london_lpas.csv"
    lpas_csv.write_text(
        "lpa_code,lpa_name,authority_type,status,primary_domain,seed_ifs_2025_26_url,harvester_notes\n"
        "E09000028,Southwark,london_borough,active,southwark.gov.uk,https://www.southwark.gov.uk/ifs.pdf,\n",
        encoding="utf-8",
    )

    manifest_path = tmp_path / "manifest.json"
    initial_entry = {
        "lpa_name": "Southwark",
        "url": "https://www.southwark.gov.uk/ifs.pdf",
        "status": "downloaded",
        "http_status": 200,
        "bytes_written": 637012,
        "etag": '"old-etag-1"',
        "last_modified": "Wed, 23 Dec 2026 09:24:06 GMT",
        "sha256": "c6a8eeb057cc57d4897c62b0e31ca38f29f90b5f02a5bd928efe3119fa5f6a6e",
        "local_path": "raw/E09000028/ifs_2025_26.pdf",
        "file_type": "pdf",
    }
    manifest_path.write_text(json.dumps({"E09000028": initial_entry}), encoding="utf-8")

    def fake_urlopen(req: urllib.request.Request, timeout: int = 15) -> _DummyHeadResponse:
        return _DummyHeadResponse(
            {
                "ETag": '"new-etag-2"',
                "Last-Modified": "Thu, 31 Dec 2026 10:00:00 GMT",
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    events = daily_sync.check_remote_headers(lpas_csv, manifest_path)
    assert len(events) == 1
    assert events[0]["event"] == "document_updated"
    assert events[0]["etag"] == '"new-etag-2"'

    updated = json.loads(manifest_path.read_text(encoding="utf-8"))["E09000028"]
    assert updated["sha256"] == initial_entry["sha256"]
    assert updated["local_path"] == initial_entry["local_path"]
    assert updated["url"] == initial_entry["url"]
    assert updated["remote_url"] == "https://www.southwark.gov.uk/ifs.pdf"
    assert updated["bytes_written"] == 637012
    assert updated["status"] == "downloaded"
    assert updated["file_type"] == "pdf"
    assert updated["lpa_name"] == "Southwark"
    assert updated["remote_etag"] == '"new-etag-2"'
    assert updated["remote_last_modified"] == "Thu, 31 Dec 2026 10:00:00 GMT"
    assert "checked_at_utc" in updated


def test_h5_2_stage2_validation_commands_auto_wire_raw_dir_and_verify_cache(tmp_path: Path) -> None:
    """#143: Stage 2.2 omits --raw-dir on CI checkout (manifest only) and includes it when raw binaries exist."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir()
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "manifest.json").write_text("{}", encoding="utf-8")
    cache_path = tmp_path / "geocode_cache.json"
    cache_path.write_text("{}", encoding="utf-8")

    # 1. CI checkout: raw/ only has manifest.json (no gitignored binaries)
    assert daily_sync.has_downloaded_raw_files(raw_dir) is False
    ci_steps = daily_sync.build_stage2_validation_commands(parsed_dir, raw_dir, cache_path, is_fixture_run=False)
    assert len(ci_steps) == 2
    assert "--raw-dir" not in ci_steps[0][0]
    assert "--verify-cache" in ci_steps[1][0]

    # 2. Local checkout: raw/ has downloaded PDF binary
    lpa_raw = raw_dir / "E09000028"
    lpa_raw.mkdir()
    (lpa_raw / "ifs_2025_26.pdf").write_bytes(b"%PDF-1.4 mock")
    assert daily_sync.has_downloaded_raw_files(raw_dir) is True
    local_steps = daily_sync.build_stage2_validation_commands(parsed_dir, raw_dir, cache_path, is_fixture_run=False)
    assert len(local_steps) == 2
    assert "--raw-dir" in local_steps[0][0]
    assert "--verify-cache" in local_steps[1][0]

    # 3. Offline sample_data/parsed fixture smoke run skips live raw/cache checks
    fix_steps = daily_sync.build_stage2_validation_commands(parsed_dir, raw_dir, cache_path, is_fixture_run=True)
    assert len(fix_steps) == 1
    assert "--raw-dir" not in fix_steps[0][0]

    # A live run never silently skips geocode provenance when the cache is missing.
    missing_cache_steps = daily_sync.build_stage2_validation_commands(
        parsed_dir, raw_dir, tmp_path / "missing-cache.json", is_fixture_run=False
    )
    assert len(missing_cache_steps) == 2
    assert "--verify-cache" in missing_cache_steps[1][0]


def test_fixture_sync_never_replaces_production_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "sample_data" / "parsed").mkdir(parents=True)
    (repo / "sample_data" / "parsed" / "fixture.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(daily_sync, "build_stage2_validation_commands", lambda *a, **k: [])
    monkeypatch.setattr(daily_sync, "run_step", lambda *a, **k: None)
    promoted: list[tuple[Path, Path]] = []
    monkeypatch.setattr(daily_sync.os, "replace", lambda src, dst: promoted.append((src, dst)))
    monkeypatch.setattr("sys.argv", ["daily_sync.py"])

    assert daily_sync.main() == 0
    assert promoted == []


def test_live_sync_requires_raw_verification_before_promotion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "parsed").mkdir(parents=True)
    (repo / "parsed" / "live.json").write_text("{}", encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "geocode_cache.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr("sys.argv", ["daily_sync.py"])

    with pytest.raises(RuntimeError, match="requires downloaded raw source documents"):
        daily_sync.main()
