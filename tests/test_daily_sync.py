"""Unit & regression tests for Story H5 daily_sync provenance preservation & Stage 2.2 wiring."""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import scripts.daily_sync as daily_sync
from scripts.extract_and_validate import validate_record


def _promotion_record(
    lpa_code: str,
    source_path: str,
    source_url: str,
    sha256: str,
    *,
    template_code: str = "E09000001",
) -> dict[str, Any]:
    template_root = Path(__file__).resolve().parent.parent / "parsed"
    record = json.loads((template_root / f"{template_code}.json").read_text(encoding="utf-8"))
    record["lpa_code"] = lpa_code
    record["source_documents"] = [record["source_documents"][0]]
    record["source_documents"][0].update(
        {"url": source_url, "file_type": "html", "local_path": source_path, "sha256": sha256}
    )
    for section_name in ("cil_schedule_2_para_1", "s106_schedule_2_para_3"):
        for field in record[section_name].values():
            if isinstance(field, dict) and "amount_gbp" in field:
                field["amount_gbp"] = None
    record["cil_schedule_2_para_1"].update(
        {"mayoral_cil_excluded_gbp": None, "total_unspent_borough_cil_gbp": None, "ncil_open_bidding_window": None}
    )
    record["s106_schedule_2_para_3"]["para_3e_allocated_not_spent"]["reporting_basis"] = "in_year"
    record["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"]["citation"][
        "verbatim_row_label"
    ] = "3(i). Monies retained at 31/05/2026"
    record["transport_and_active_travel_pots"] = []
    record["reconciliation_checks"].update(
        {"cil_retained_sum_diff_gbp": None, "s106_retained_sum_diff_gbp": None, "needs_human_review": False, "flags": []}
    )
    return record


def _write_live_snapshot_inputs(repo: Path) -> None:
    config_dir = repo / "config"
    raw_dir = repo / "raw"
    config_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "trusted_ifs_sources.json").write_text('{"sources":{}}', encoding="utf-8")
    (raw_dir / "manifest.json").write_text("{}", encoding="utf-8")


def _run_real_daily_sync_command(cmd: list[str], label: str) -> str:
    project_root = Path(__file__).resolve().parent.parent
    completed = subprocess.run(cmd, cwd=project_root, capture_output=True, text=True, check=False)
    output = completed.stdout + completed.stderr
    if completed.returncode:
        raise RuntimeError(f"Step '{label}' failed with exit code {completed.returncode}:\n{output}")
    return output


class _DummyHeadResponse:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers

    def __enter__(self) -> _DummyHeadResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def test_trusted_remote_check_hashes_bytes_even_when_manifest_has_validators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"official source bytes"
    digest = hashlib.sha256(body).hexdigest()
    source_url = "https://borough.gov.uk/ifs.pdf"
    calls: list[str] = []
    remote_body = [body]

    class Response:
        headers: dict[str, str] = {}

        def __init__(self, content: bytes = b"") -> None:
            self.content = content

        def __enter__(self) -> Response:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def geturl(self) -> str:
            return source_url

        def read(self, _size: int = -1) -> bytes:
            content, self.content = self.content, b""
            return content

    class Opener:
        def open(self, request: urllib.request.Request, timeout: int = 30) -> Response:
            del timeout
            assert request.full_url == source_url
            calls.append(request.get_method())
            return Response(remote_body[0] if request.get_method() == "GET" else b"")

    def fake_build_opener(*_handlers: Any) -> Opener:
        return Opener()

    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)
    trusted = {
        "sources": {
            "E09000099": {
                "source_url": source_url,
                "final_url": source_url,
                "sha256": digest,
                "publisher_domain": "borough.gov.uk",
            }
        }
    }
    manifest = {"E09000099": {"sha256": digest, "etag": 'W/"unchanged-but-not-byte-proof"'}}
    registry = tmp_path / "london_lpas.csv"
    registry.write_text(
        "lpa_code,lpa_name,primary_domain\nE09000099,Test Borough,borough.gov.uk\n", encoding="utf-8"
    )

    daily_sync.check_trusted_source_remotes(trusted, manifest, registry)

    assert calls == ["HEAD", "GET"]
    remote_body[0] = b"changed remote bytes with the same ETag"
    with pytest.raises(RuntimeError, match="remote bytes differ"):
        daily_sync.check_trusted_source_remotes(trusted, manifest, registry)
    assert calls == ["HEAD", "GET", "HEAD", "GET"]


def test_trusted_remote_checks_redirect_and_official_publisher_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"linked authority document bytes"
    source_url = "https://drive.google.com/uc?id=doc-42"
    final_url = "https://drive.usercontent.google.com/download?id=doc-42"
    evidence_url = "https://borough.gov.uk/ifs"
    calls: list[str] = []
    redirect_target = [final_url]
    evidence_body = [b'<a href="https://drive.google.com/file/d/doc-42/view">2025/26 IFS</a>']

    class Response:
        headers: dict[str, str] = {}

        def __init__(self, url: str, content: bytes = b"") -> None:
            self.url = url
            self.content = content

        def __enter__(self) -> Response:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def geturl(self) -> str:
            return self.url

        def read(self, _size: int = -1) -> bytes:
            content, self.content = self.content, b""
            return content

    class Opener:
        def open(self, request: urllib.request.Request, timeout: int = 30) -> Response:
            del timeout
            url = request.full_url
            calls.append(url)
            if url == source_url:
                raise urllib.error.HTTPError(url, 302, "Found", {"Location": redirect_target[0]}, None)
            if url == final_url:
                return Response(url, body if request.get_method() == "GET" else b"")
            if url == evidence_url:
                return Response(url, evidence_body[0])
            raise AssertionError(f"Unexpected remote request: {url}")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: Opener())
    digest = hashlib.sha256(body).hexdigest()
    trusted = {
        "sources": {
            "E09000099": {
                "source_url": source_url,
                "final_url": final_url,
                "sha256": digest,
                "publisher_domain": "borough.gov.uk",
                "source_host_override": "drive.google.com",
                "publisher_evidence_url": evidence_url,
                "publisher_document_id": "doc-42",
            }
        }
    }
    manifest = {"E09000099": {"sha256": digest}}
    registry = tmp_path / "london_lpas.csv"
    registry.write_text(
        "lpa_code,lpa_name,primary_domain\nE09000099,Test Borough,borough.gov.uk\n", encoding="utf-8"
    )

    daily_sync.check_trusted_source_remotes(trusted, manifest, registry)
    assert calls == [source_url, final_url, source_url, final_url, evidence_url]

    evidence_body[0] = b"official page with a different document"
    with pytest.raises(RuntimeError, match="does not link the pinned document ID"):
        daily_sync.check_trusted_source_remotes(trusted, manifest, registry)

    redirect_target[0] = "https://attacker.example/steal"
    with pytest.raises(RuntimeError, match="not the exact pinned destination"):
        daily_sync.check_trusted_source_remotes(trusted, manifest, registry)
    assert "https://attacker.example/steal" not in calls


def test_no_promote_does_not_recover_or_read_production_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "parsed").mkdir(parents=True)
    (repo / "parsed" / "record.json").write_text("{}", encoding="utf-8")
    (repo / "data" / "staging").mkdir(parents=True)
    production = repo / "data" / "lcc_search.db"
    production.write_bytes(b"production marker")
    recovery = repo / "data" / ".lcc_search.promotion-recovery.json"
    recovery.write_text("not valid JSON; no-promote must ignore this", encoding="utf-8")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(daily_sync, "build_stage2_validation_commands", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("sys.argv", [
        "daily_sync.py", "--parsed-dir", "parsed", "--no-promote", "--skip-evaluation",
        "--staging-db", "data/staging/candidate.db",
    ])

    def build_staging(cmd: list[str], _label: str) -> None:
        Path(cmd[cmd.index("--db") + 1]).write_bytes(b"staging index")

    monkeypatch.setattr(daily_sync, "run_step", build_staging)
    assert daily_sync.main() == 0
    assert production.read_bytes() == b"production marker"
    assert recovery.read_text(encoding="utf-8").startswith("not valid JSON")


@pytest.mark.parametrize(
    "url",
    [
        "https://borough.gov.uk\\@attacker.example/ifs.pdf",
        "https://user@borough.gov.uk/ifs.pdf",
        "https://borough.gov.uk:443/ifs.pdf",
        "https://borough.gov.uk/ifs.pdf#fragment",
    ],
)
def test_trusted_source_url_rejects_ambiguous_https_syntax(url: str) -> None:
    assert daily_sync._is_unambiguous_https_url(url) is False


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
    assert "--audit-strict" not in local_steps[0][0]
    assert "--verify-cache" in local_steps[1][0]

    promotion_steps = daily_sync.build_stage2_validation_commands(
        parsed_dir, raw_dir, cache_path, is_fixture_run=False, require_raw_audit=True
    )
    assert "--raw-dir" in promotion_steps[0][0]
    assert "--audit-strict" in promotion_steps[0][0]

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


def test_live_no_promote_success_keeps_production_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "parsed").mkdir(parents=True)
    (repo / "data").mkdir()
    production = repo / "data" / "lcc_search.db"
    production.write_bytes(b"production database marker")
    (repo / "parsed" / "live.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(daily_sync, "snapshot_db_summary", lambda _: {"pots": {}, "compliance": {}})
    monkeypatch.setattr(daily_sync, "build_stage2_validation_commands", lambda *a, **k: [])
    monkeypatch.setattr(daily_sync, "run_step", lambda *a, **k: None)
    promoted: list[tuple[Path, Path]] = []
    monkeypatch.setattr(daily_sync.os, "replace", lambda src, dst: promoted.append((src, dst)))
    monkeypatch.setattr("sys.argv", ["daily_sync.py", "--parsed-dir", "parsed", "--no-promote"])

    assert daily_sync.main() == 0
    assert production.read_bytes() == b"production database marker"
    assert promoted == []


def test_live_promotion_fails_when_one_batch_record_has_missing_raw_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    parsed_dir = repo / "parsed"
    raw_dir = repo / "raw"
    data_dir = repo / "data"
    parsed_dir.mkdir(parents=True)
    (raw_dir / "E09000001").mkdir(parents=True)
    data_dir.mkdir(parents=True)
    raw_file = raw_dir / "E09000001" / "ifs.html"
    raw_file.write_text("<html><body>Verified source document.</body></html>", encoding="utf-8")
    digest = hashlib.sha256(raw_file.read_bytes()).hexdigest()
    valid = _promotion_record(
        "E09000001", "raw/E09000001/ifs.html", "https://example.test/e01.html", digest
    )
    missing = _promotion_record(
        "E09000002", "raw/E09000002/ifs.html", "https://example.test/e02.html", "0" * 64, template_code="E09000002"
    )
    (parsed_dir / "E09000001.json").write_text(json.dumps(valid), encoding="utf-8")
    (parsed_dir / "E09000002.json").write_text(json.dumps(missing), encoding="utf-8")
    (data_dir / "geocode_cache.json").write_text("{}", encoding="utf-8")
    _write_live_snapshot_inputs(repo)
    production = data_dir / "lcc_search.db"
    production.write_bytes(b"production database marker")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(daily_sync, "snapshot_db_summary", lambda _: {"pots": {}, "compliance": {}})
    monkeypatch.setattr("sys.argv", ["daily_sync.py", "--parsed-dir", "parsed", "--check-remote"])
    monkeypatch.setattr(daily_sync, "check_remote_headers", lambda *args, **kwargs: [])
    monkeypatch.setattr(daily_sync, "check_trusted_source_remotes", lambda *_: None)

    def execute_validator(cmd: list[str], label: str) -> None:
        if label != "Stage 2.2a Schema & Reconciliation":
            pytest.fail(f"Unexpected stage ran after raw verification failure: {label}")
        assert "--raw-dir" in cmd
        assert "--audit-strict" in cmd
        _run_real_daily_sync_command(cmd, label)

    monkeypatch.setattr(daily_sync, "run_step", execute_validator)
    with pytest.raises(RuntimeError, match="raw file missing at") as exc_info:
        daily_sync.main()
    assert "[PASS] E09000001" in str(exc_info.value)
    assert "[FAIL] E09000002" in str(exc_info.value)
    assert production.read_bytes() == b"production database marker"


def test_live_promotion_aborts_if_raw_files_disappear_before_strict_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "parsed").mkdir(parents=True)
    (repo / "parsed" / "live.json").write_text("{}", encoding="utf-8")
    data_dir = repo / "data"
    data_dir.mkdir()
    (data_dir / "geocode_cache.json").write_text("{}", encoding="utf-8")
    _write_live_snapshot_inputs(repo)
    production = data_dir / "lcc_search.db"
    production.write_bytes(b"production database marker")

    availability = iter([True, False])
    checks = 0

    def raw_files_available(_: Path) -> bool:
        nonlocal checks
        checks += 1
        return next(availability)

    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(daily_sync, "snapshot_db_summary", lambda _: {"pots": {}, "compliance": {}})
    monkeypatch.setattr(daily_sync, "has_downloaded_raw_files", raw_files_available)
    monkeypatch.setattr(daily_sync, "run_step", lambda *a, **k: pytest.fail("No stage may run without strict raw audit"))
    monkeypatch.setattr("sys.argv", ["daily_sync.py", "--parsed-dir", "parsed", "--check-remote"])
    monkeypatch.setattr(daily_sync, "check_remote_headers", lambda *args, **kwargs: [])
    monkeypatch.setattr(daily_sync, "check_trusted_source_remotes", lambda *_: None)

    with pytest.raises(RuntimeError, match="requires a strict raw-source audit"):
        daily_sync.main()

    assert checks == 2
    assert production.read_bytes() == b"production database marker"


def test_live_promotion_fails_when_geocode_cache_provenance_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    parsed_dir = repo / "parsed"
    raw_dir = repo / "raw" / "E09000001"
    data_dir = repo / "data"
    parsed_dir.mkdir(parents=True)
    raw_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    raw_file = raw_dir / "ifs.html"
    raw_file.write_text(
        "<html><body><p>Borough CIL Table 1.</p><p>Total unspent Borough CIL closing balance for 2025/26 £100.00.</p>"
        "<p>Borough CIL approved cycleway works allocated but unspent £100.00.</p></body></html>",
        encoding="utf-8",
    )
    digest = hashlib.sha256(raw_file.read_bytes()).hexdigest()
    record = _promotion_record(
        "E09000001", "raw/E09000001/ifs.html", "https://example.test/e01.html", digest
    )
    record["transport_and_active_travel_pots"] = [
        {
            "funding_stream": "Borough_CIL",
            "category": "healthy_streets_public_realm",
            "status": "allocated_unspent",
            "amount_gbp": 100.0,
            "planning_ref": None,
            "site_address": "High Road London",
            "postcode": None,
            "ward": None,
            "lat": 51.5,
            "lon": -0.1,
            "clawback_expiry_date": None,
            "description": "Approved cycleway works.",
            "citation": {
                "source_url": "https://example.test/e01.html",
                "page_number": 1,
                "table_ref": "Borough CIL Table 1",
                "verbatim_row_label": "Borough CIL approved cycleway works allocated but unspent",
            },
        }
    ]
    (parsed_dir / "E09000001.json").write_text(json.dumps(record), encoding="utf-8")
    cache_path = data_dir / "geocode_cache.json"
    cache_path.write_text("{}", encoding="utf-8")
    _write_live_snapshot_inputs(repo)
    production = data_dir / "lcc_search.db"
    production.write_bytes(b"production database marker")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(daily_sync, "snapshot_db_summary", lambda _: {"pots": {}, "compliance": {}})
    monkeypatch.setattr("sys.argv", ["daily_sync.py", "--parsed-dir", "parsed", "--check-remote"])
    monkeypatch.setattr(daily_sync, "check_remote_headers", lambda *args, **kwargs: [])
    monkeypatch.setattr(daily_sync, "check_trusted_source_remotes", lambda *_: None)

    seen_stages: list[str] = []

    def execute_cache_check(cmd: list[str], label: str) -> None:
        seen_stages.append(label)
        _run_real_daily_sync_command(cmd, label)

    monkeypatch.setattr(daily_sync, "run_step", execute_cache_check)
    with pytest.raises(RuntimeError, match="has no provenance entry"):
        daily_sync.main()
    assert seen_stages == [
        "Stage 2.2a Schema & Reconciliation",
        "Stage 2.2b Geocode Cache Provenance (--verify-cache)",
    ]
    assert production.read_bytes() == b"production database marker"


def test_verified_live_promotion_uses_immutable_snapshot_and_canonical_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate and build MUST consume the same immutable snapshot; mutating parsed/ mid-run cannot affect promotion."""
    repo = tmp_path / "repo"
    parsed_dir = repo / "parsed"
    raw_lpa_dir = repo / "raw" / "E09000028"
    data_dir = repo / "data"
    project_root = Path(__file__).resolve().parent.parent
    parsed_dir.mkdir(parents=True)
    raw_lpa_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)

    source_url = "https://www.southwark.gov.uk/sites/default/files/2026-12/Infrastructure-Funding-Statement-2025-2026.pdf"
    raw_file = raw_lpa_dir / "ifs.html"
    raw_file.write_text(
        "<html><body><p>Borough CIL year-end 2025/26 Table 1. S106 Table 1.</p>"
        "<p>Infrastructure Funding Statement 2025/26.</p>"
        "<p>Total unspent Borough CIL closing balance for 2025/26 £100.00.</p>"
        "<p>Mandela Way cycle infrastructure Old Kent Road S106 allocated but unspent £100.00.</p></body></html>",
        encoding="utf-8",
    )
    digest = hashlib.sha256(raw_file.read_bytes()).hexdigest()
    record = _promotion_record(
        "E09000028", "raw/E09000028/ifs.html", source_url, digest, template_code="E09000028"
    )
    record["cil_schedule_2_para_1"].update(
        {
            "total_unspent_borough_cil_gbp": 100.0,
            "total_unspent_borough_cil_gbp_citation": {
                "source_url": source_url,
                "page_number": 1,
                "table_ref": "Borough CIL year-end 2025/26 Table 1",
                "verbatim_row_label": "Total unspent Borough CIL closing balance for 2025/26 £100.00",
            },
        }
    )
    record["reconciliation_checks"]["flags"].append("para_1l breakdown not reported; headline scalar is directly cited")
    record["transport_and_active_travel_pots"] = [
        {
            "funding_stream": "S106",
            "category": "cycling_active_travel",
            "status": "allocated_unspent",
            "amount_gbp": 100.0,
            "planning_ref": None,
            "site_address": "Mandela Way, Old Kent Road",
            "postcode": "SE15 5GG",
            "ward": None,
            "lat": 51.4912,
            "lon": -0.0785,
            "clawback_expiry_date": None,
            "description": "Mandela Way cycle infrastructure Old Kent Road S106.",
            "citation": {
                "source_url": source_url,
                "page_number": 1,
                "table_ref": "S106 Table 1",
                "verbatim_row_label": "Mandela Way cycle infrastructure Old Kent Road S106 allocated but unspent £100.00",
            },
        }
    ]
    (parsed_dir / "E09000028.json").write_text(json.dumps(record), encoding="utf-8")

    config_dir = repo / "config"
    config_dir.mkdir()
    (config_dir / "london_lpas.csv").write_text(
        "lpa_code,lpa_name,primary_domain,seed_ifs_2025_26_url\n"
        f"E09000028,Southwark,southwark.gov.uk,{source_url}\n",
        encoding="utf-8",
    )
    trusted_source = {
        "inventory_version": "2025/26-audit-1",
        "sources": {
            "E09000028": {
                "reporting_year": "2025/26",
                "source_url": source_url,
                "final_url": source_url,
                "local_path": "raw/E09000028/ifs.html",
                "sha256": digest,
                "publisher_domain": "southwark.gov.uk",
                "source_role": "main_ifs",
            }
        },
    }
    (config_dir / "trusted_ifs_sources.json").write_text(json.dumps(trusted_source), encoding="utf-8")
    (repo / "raw" / "manifest.json").write_text(
        json.dumps(
            {
                "E09000028": {
                    "url": source_url,
                    "final_url": source_url,
                    "status": "downloaded",
                    "http_status": 200,
                    "sha256": digest,
                    "local_path": "raw/E09000028/ifs.html",
                }
            }
        ),
        encoding="utf-8",
    )

    # Reject TfL pass-through row assigned to Borough_CIL transport pot under strict audit
    bad_stream = copy.deepcopy(record)
    bad_stream["transport_and_active_travel_pots"][0]["funding_stream"] = "Borough_CIL"
    bad_stream["transport_and_active_travel_pots"][0]["citation"]["verbatim_row_label"] = (
        "TfL pass-through cycleway allocated but unspent £100.00"
    )
    schema = json.loads((project_root / "config" / "ifs_schema.json").read_text(encoding="utf-8"))
    ok_stream, stream_errs, _ = validate_record(bad_stream, schema, audit_strict=True, raw_dir=repo / "raw")
    assert ok_stream is False
    assert any("contradicts funding_stream" in err or "Mayoral CIL" in err for err in stream_errs)

    cache_path = data_dir / "geocode_cache.json"
    cache_path.write_text(
        json.dumps({"pc:SE155GG": {"lat": 51.4912, "lon": -0.0785, "admin_district": "Southwark"}}),
        encoding="utf-8",
    )
    eval_dir = repo / "eval"
    eval_dir.mkdir()
    golden_path = eval_dir / "golden_queries.json"
    golden_path.write_text(
        json.dumps(
            {
                "version": "test-canonical",
                "cases": [
                    {
                        "id": "T01_southwark",
                        "query": "Mandela Way cycle infrastructure Old Kent Road S106",
                        "borough": "Southwark",
                        "expected_lpa_code": "E09000028",
                        "expected_pot_ids": ["E09000028-POT-001"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    production = data_dir / "lcc_search.db"
    conn = sqlite3.connect(production)
    conn.execute("CREATE TABLE pots (pot_id TEXT, lpa_code TEXT, amount_gbp REAL, status TEXT)")
    conn.execute("INSERT INTO pots VALUES ('old-pot', 'E09000001', 1.0, 'allocated_unspent')")
    conn.execute("CREATE TABLE lpas (lpa_code TEXT, compliance_status TEXT)")
    conn.execute("INSERT INTO lpas VALUES ('E09000001', 'published_on_time')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(
        "sys.argv", ["daily_sync.py", "--parsed-dir", "parsed", "--golden", str(golden_path), "--check-remote"]
    )
    monkeypatch.setattr(daily_sync, "check_remote_headers", lambda *args, **kwargs: [])
    monkeypatch.setattr(daily_sync, "check_trusted_source_remotes", lambda *_: None)
    seen_parsed_dirs: list[str] = []
    completed_stages: list[str] = []

    def execute_real_stage(cmd: list[str], label: str) -> None:
        if "--parsed-dir" in cmd:
            seen_parsed_dirs.append(cmd[cmd.index("--parsed-dir") + 1])
        if label == "Stage 2.2b Geocode Cache Provenance (--verify-cache)":
            # Tamper with live parsed_dir AFTER validation started — immutable snapshot must isolate build!
            tampered = copy.deepcopy(record)
            tampered["transport_and_active_travel_pots"][0]["amount_gbp"] = 999_999_999.0
            (parsed_dir / "E09000028.json").write_text(json.dumps(tampered), encoding="utf-8")
        _run_real_daily_sync_command(cmd, label)
        completed_stages.append(label)

    monkeypatch.setattr(daily_sync, "run_step", execute_real_stage)
    assert daily_sync.main() == 0
    # All 3 stages that read parsed JSONs consumed the EXACT SAME snapshot directory (not live parsed_dir)
    assert len(set(seen_parsed_dirs)) == 1
    assert Path(seen_parsed_dirs[0]).resolve() != parsed_dir.resolve()
    assert completed_stages == [
        "Stage 2.2a Schema & Reconciliation",
        "Stage 2.2b Geocode Cache Provenance (--verify-cache)",
        "Stage 2.3 Build Staging Hybrid Index",
        "Stage 2.4 Retrieval CI Gates (--enforce-gates)",
    ]
    # Promoted DB contains ONLY the verified £100 pot, NOT the mid-run £999,999,999 mutation!
    with sqlite3.connect(production) as conn:
        amt = conn.execute("SELECT amount_gbp FROM pots WHERE pot_id='E09000028-POT-001'").fetchone()[0]
        assert amt == 100.0

    bad_record = copy.deepcopy(record)
    bad_record["transport_and_active_travel_pots"][0]["citation"]["source_url"] = "https://attacker.example/ifs.pdf"
    bad_parsed_dir = tmp_path / "unapproved-citation"
    bad_parsed_dir.mkdir()
    (bad_parsed_dir / "E09000028.json").write_text(json.dumps(bad_record), encoding="utf-8")
    with pytest.raises(RuntimeError, match="outside its trusted document inventory"):
        daily_sync.validate_trusted_source_inventory(
            bad_parsed_dir,
            repo / "raw",
            config_dir / "london_lpas.csv",
            repo / "raw" / "manifest.json",
            config_dir / "trusted_ifs_sources.json",
        )

    duplicate_parsed_dir = tmp_path / "duplicate-authority"
    duplicate_parsed_dir.mkdir()
    (duplicate_parsed_dir / "first.json").write_text(json.dumps(record), encoding="utf-8")
    (duplicate_parsed_dir / "second.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Duplicate published authority record"):
        daily_sync.validate_trusted_source_inventory(
            duplicate_parsed_dir,
            repo / "raw",
            config_dir / "london_lpas.csv",
            repo / "raw" / "manifest.json",
            config_dir / "trusted_ifs_sources.json",
        )


def test_staging_path_rejects_lock_changelog_and_sidecar_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "parsed").mkdir(parents=True)
    (repo / "parsed" / "live.json").write_text("{}", encoding="utf-8")
    (repo / "data").mkdir()
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    for bad_target in ("data/lcc_search.promotion.lock", "data/daily_changelog.json", "data/lcc_search.db-wal"):
        monkeypatch.setattr(
            "sys.argv",
            ["daily_sync.py", "--parsed-dir", "parsed", "--no-promote", "--skip-evaluation", "--staging-db", bad_target],
        )
        with pytest.raises(RuntimeError, match="must be a new file under"):
            daily_sync.main()


def test_malformed_changelog_aborts_before_production_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    bad_changelog = repo / "data" / "daily_changelog.json"
    bad_changelog.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        daily_sync._load_and_precheck_changelog(bad_changelog)


def test_changelog_replace_failure_rolls_back_production_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    production = tmp_path / "lcc_search.db"
    staging = tmp_path / "staging.db"
    changelog = tmp_path / "daily_changelog.json"
    production.write_bytes(b"previous production database")
    staging.write_bytes(b"evaluated staging database")
    changelog.write_text('[{"run_at_utc":"prior"}]', encoding="utf-8")
    original_changelog = changelog.read_bytes()
    real_replace = daily_sync.os.replace
    failed_once = False

    def fail_changelog_replace(source: str | Path, target: str | Path) -> None:
        nonlocal failed_once
        if Path(target) == changelog and not failed_once:
            failed_once = True
            raise OSError("simulated read-only changelog")
        real_replace(source, target)

    monkeypatch.setattr(daily_sync.os, "replace", fail_changelog_replace)
    with pytest.raises(RuntimeError, match="production DB and changelog were restored"):
        daily_sync._promote_db_with_changelog(staging, production, changelog, [{"run_at_utc": "new"}])

    assert production.read_bytes() == b"previous production database"
    assert changelog.read_bytes() == original_changelog


def test_interrupted_changelog_swap_recovers_both_outputs_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    production = tmp_path / "lcc_search.db"
    staging = tmp_path / "staging.db"
    changelog = tmp_path / "daily_changelog.json"
    production.write_bytes(b"previous production database")
    staging.write_bytes(b"evaluated staging database")
    changelog.write_text('[{"run_at_utc":"prior"}]', encoding="utf-8")
    original_changelog = changelog.read_bytes()
    real_replace = daily_sync.os.replace

    def interrupt_after_database_swap(source: str | Path, target: str | Path) -> None:
        if Path(target) == changelog:
            raise KeyboardInterrupt("simulated process termination")
        real_replace(source, target)

    monkeypatch.setattr(daily_sync.os, "replace", interrupt_after_database_swap)
    with pytest.raises(KeyboardInterrupt, match="simulated process termination"):
        daily_sync._promote_db_with_changelog(staging, production, changelog, [{"run_at_utc": "new"}])

    monkeypatch.setattr(daily_sync.os, "replace", real_replace)
    recovery_path = production.with_name(f".{production.name}.promotion-recovery.json")
    assert recovery_path.exists()
    daily_sync._recover_interrupted_promotion(recovery_path)

    assert production.read_bytes() == b"previous production database"
    assert changelog.read_bytes() == original_changelog
    assert not recovery_path.exists()


def test_sqlite_sidecar_blocks_production_database_replacement(tmp_path: Path) -> None:
    production = tmp_path / "lcc_search.db"
    production.write_bytes(b"production database marker")
    sidecar = Path(f"{production}-wal")
    sidecar.write_bytes(b"uncheckpointed WAL marker")

    with pytest.raises(RuntimeError, match="Production SQLite sidecars exist"):
        daily_sync._require_sqlite_quiescent(production)

    assert production.read_bytes() == b"production database marker"


def test_failed_live_retrieval_gate_keeps_production_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    parsed_dir = repo / "parsed"
    raw_dir = repo / "raw" / "E09000028"
    data_dir = repo / "data"
    config_dir = repo / "config"
    parsed_dir.mkdir(parents=True)
    raw_dir.mkdir(parents=True)
    data_dir.mkdir()
    config_dir.mkdir()
    (parsed_dir / "record.json").write_text("{}", encoding="utf-8")
    (raw_dir / "source.html").write_text("verified fixture bytes", encoding="utf-8")
    (data_dir / "geocode_cache.json").write_text("{}", encoding="utf-8")
    (config_dir / "trusted_ifs_sources.json").write_text('{"sources":{}}', encoding="utf-8")
    (repo / "raw" / "manifest.json").write_text("{}", encoding="utf-8")
    production = data_dir / "lcc_search.db"
    production.write_bytes(b"production database marker")

    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(daily_sync, "snapshot_db_summary", lambda _: {"pots": {}, "compliance": {}})
    monkeypatch.setattr(daily_sync, "validate_trusted_source_inventory", lambda *args, **kwargs: None)
    monkeypatch.setattr(daily_sync, "check_remote_headers", lambda *args, **kwargs: [])
    monkeypatch.setattr(daily_sync, "check_trusted_source_remotes", lambda *_: None)
    monkeypatch.setattr("sys.argv", ["daily_sync.py", "--parsed-dir", "parsed", "--check-remote"])

    def run_stage(cmd: list[str], label: str) -> None:
        if label == "Stage 2.3 Build Staging Hybrid Index":
            staging = Path(cmd[cmd.index("--db") + 1])
            staging.write_bytes(b"candidate index")
        elif label == "Stage 2.4 Retrieval CI Gates (--enforce-gates)":
            raise RuntimeError("canonical retrieval threshold failed")

    monkeypatch.setattr(daily_sync, "run_step", run_stage)
    with pytest.raises(RuntimeError, match="canonical retrieval threshold failed"):
        daily_sync.main()

    assert production.read_bytes() == b"production database marker"


def test_live_promotion_rejects_custom_golden_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    parsed_dir = repo / "parsed"
    eval_dir = repo / "eval"
    parsed_dir.mkdir(parents=True)
    eval_dir.mkdir()
    (parsed_dir / "live.json").write_text("{}", encoding="utf-8")
    (eval_dir / "golden_queries.json").write_text('{"cases": []}', encoding="utf-8")
    custom = tmp_path / "custom.json"
    custom.write_text('{"cases": []}', encoding="utf-8")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr("sys.argv", ["daily_sync.py", "--golden", str(custom)])
    with pytest.raises(RuntimeError, match="requires the canonical golden suite"):
        daily_sync.main()


def test_staging_path_must_not_alias_production_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "parsed").mkdir(parents=True)
    (repo / "parsed" / "live.json").write_text("{}", encoding="utf-8")
    data_dir = repo / "data"
    data_dir.mkdir()
    production = data_dir / "lcc_search.db"
    production.write_bytes(b"production database sentinel")
    old_bytes = production.read_bytes()

    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr(
        "sys.argv",
        [
            "daily_sync.py",
            "--parsed-dir",
            "parsed",
            "--no-promote",
            "--skip-evaluation",
            "--staging-db",
            "data/lcc_search.db",
        ],
    )
    steps: list[str] = []
    monkeypatch.setattr(daily_sync, "run_step", lambda _cmd, label: steps.append(label))
    with pytest.raises(RuntimeError, match="must be a new file under"):
        daily_sync.main()
    assert steps == []
    assert production.read_bytes() == old_bytes


def test_live_sync_requires_raw_verification_before_promotion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "parsed").mkdir(parents=True)
    (repo / "parsed" / "live.json").write_text("{}", encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "geocode_cache.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(daily_sync, "REPO_ROOT", repo)
    monkeypatch.setattr("sys.argv", ["daily_sync.py"])

    with pytest.raises(RuntimeError, match="requires local downloaded raw documents"):
        daily_sync.main()
