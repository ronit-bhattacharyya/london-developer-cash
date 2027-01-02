from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from scripts import fetch_publication_sources_from_gcs as gcs_fetch


def _entry(code: str, payload: bytes) -> dict[str, object]:
    return {
        "status": "downloaded",
        "bytes_written": len(payload),
        "url": "https://www.example.test/ifs.pdf",
        "final_url": "https://www.example.test/ifs.pdf",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "local_path": f"raw/{code}/ifs.pdf",
        "file_type": "pdf",
    }


def _mock_gcloud(
    monkeypatch: pytest.MonkeyPatch,
    bucket_manifest: dict[str, object],
    payloads: dict[str, bytes],
) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(gcs_fetch.shutil, "which", lambda _name: "gcloud")

    def run(command: list[str], *, check: bool, capture_output: bool = False) -> subprocess.CompletedProcess[bytes]:
        assert check is True
        calls.append(command)
        if command[1:3] == ["storage", "cat"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(bucket_manifest).encode("utf-8"))
        object_name = command[-2].removeprefix("gs://trusted-bucket/")
        target = Path(command[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payloads[object_name])
        return subprocess.CompletedProcess(command, 0, b"")

    monkeypatch.setattr(gcs_fetch.subprocess, "run", run)
    return calls


def test_gcs_copy_uses_only_sources_matching_repository_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    code = "E09000002"
    payload = b"pinned council publication bytes"
    entry = _entry(code, payload)
    (raw_dir / "manifest.json").write_text(json.dumps({code: entry}), encoding="utf-8")
    calls = _mock_gcloud(monkeypatch, {code: entry}, {f"{code}/ifs.pdf": payload})

    assert gcs_fetch.sync_publication_sources_from_gcs(raw_dir, "trusted-bucket") == (1, 0, 0)
    assert (raw_dir / code / "ifs.pdf").read_bytes() == payload
    assert calls[1][-2] == f"gs://trusted-bucket/{code}/ifs.pdf"


def test_gcs_copy_skips_bucket_manifest_mismatch_without_touching_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    code = "E09000004"
    payload = b"repository-pinned bytes"
    entry = _entry(code, payload)
    bucket_entry = dict(entry, sha256="f" * 64)
    (raw_dir / "manifest.json").write_text(json.dumps({code: entry}), encoding="utf-8")
    calls = _mock_gcloud(monkeypatch, {code: bucket_entry}, {f"{code}/ifs.pdf": b"different bytes"})

    assert gcs_fetch.sync_publication_sources_from_gcs(raw_dir, "trusted-bucket") == (0, 0, 1)
    assert not (raw_dir / code / "ifs.pdf").exists()
    assert len(calls) == 1


def test_gcs_copy_rejects_download_that_differs_from_pinned_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    code = "E09000002"
    payload = b"pinned bytes"
    entry = _entry(code, payload)
    (raw_dir / "manifest.json").write_text(json.dumps({code: entry}), encoding="utf-8")
    _mock_gcloud(monkeypatch, {code: entry}, {f"{code}/ifs.pdf": b"not pinned"})

    with pytest.raises(ValueError, match="repository-pinned source checksum"):
        gcs_fetch.sync_publication_sources_from_gcs(raw_dir, "trusted-bucket")


def test_gcs_copy_rejects_unsafe_repository_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    code = "E09000002"
    entry = _entry(code, b"bytes")
    entry["local_path"] = f"raw/{code}/../outside.pdf"
    (raw_dir / "manifest.json").write_text(json.dumps({code: entry}), encoding="utf-8")
    calls = _mock_gcloud(monkeypatch, {code: entry}, {})

    with pytest.raises(ValueError, match="unsafe local_path"):
        gcs_fetch.sync_publication_sources_from_gcs(raw_dir, "trusted-bucket")
    assert len(calls) == 1
