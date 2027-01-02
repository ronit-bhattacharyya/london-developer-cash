"""Fail-soft source verification and quarantine behaviour (#CI blocker).

Covers the distinction between an integrity fault (untrusted record metadata, fatal) and an
availability fault (unreachable council server or drifted local bytes, quarantined) so one
blocked council cannot take down the whole refresh.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import fetch_publication_sources as fetch_module
from scripts.publication_provenance import main_ifs_source_error, source_bytes_error
from scripts.retrieval_engine import build_index

REPO_ROOT = Path(__file__).resolve().parent.parent

_DOMAIN = "westminster.gov.uk"
_URL = f"https://www.{_DOMAIN}/ifs-2025-26.pdf"
_BODY = b"pinned official IFS bytes"
_DIGEST = hashlib.sha256(_BODY).hexdigest()


def _doc(**overrides: object) -> dict[str, object]:
    doc: dict[str, object] = {
        "doc_role": "main_ifs",
        "reporting_year": "2025/26",
        "url": _URL,
        "file_type": "pdf",
        "sha256": _DIGEST,
        "local_path": "raw/E09000033/ifs_2025_26.pdf",
    }
    doc.update(overrides)
    return doc


def _manifest_entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "status": "downloaded",
        "bytes_written": len(_BODY),
        "url": _URL,
        "final_url": _URL,
        "sha256": _DIGEST,
        "local_path": "raw/E09000033/ifs_2025_26.pdf",
        "file_type": "pdf",
    }
    entry.update(overrides)
    return entry


def test_trusted_metadata_and_matching_bytes_reports_no_error(tmp_path: Path) -> None:
    source = tmp_path / "E09000033" / "ifs_2025_26.pdf"
    source.parent.mkdir(parents=True)
    source.write_bytes(_BODY)

    assert main_ifs_source_error(_doc(), "E09000033", _DOMAIN, "2025/26", _manifest_entry()) is None
    assert source_bytes_error("raw/E09000033/ifs_2025_26.pdf", _DIGEST, tmp_path) is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"url": "https://example.gov.uk/ifs.pdf"}, "off-domain source URL has no trusted source_page"),
        ({"url": "https://www.westminster.gov.uk/other.pdf"}, "source URL does not match the manifest"),
        ({"sha256": "0" * 64}, "sha256 does not match the manifest"),
        ({"local_path": "raw/E09000009/ifs.pdf"}, "local_path is not inside raw/E09000033/"),
        ({"local_path": "raw/E09000033/different.pdf"}, "local_path does not match the manifest"),
        ({"doc_role": "appendix"}, "source document is not a 2025/26 main IFS"),
        ({"reporting_year": "2024/25"}, "source document is not a 2025/26 main IFS"),
    ],
)
def test_untrusted_metadata_is_reported_as_an_integrity_fault(
    overrides: dict[str, object], expected: str
) -> None:
    """A record that disagrees with its manifest entry is never treated as merely unavailable."""
    assert main_ifs_source_error(_doc(**overrides), "E09000033", _DOMAIN, "2025/26", _manifest_entry()) == expected


def test_missing_manifest_entry_is_not_a_trust_error() -> None:
    """An unharvested authority has no manifest entry yet; that is availability, not tampering."""
    assert main_ifs_source_error(_doc(), "E09000033", _DOMAIN, "2025/26", None) == "no matching manifest entry"


def test_source_bytes_error_distinguishes_absent_from_drifted(tmp_path: Path) -> None:
    local_path, digest = "raw/E09000033/ifs_2025_26.pdf", _DIGEST
    assert "missing" in (source_bytes_error(local_path, digest, tmp_path) or "")

    source = tmp_path / "E09000033" / "ifs_2025_26.pdf"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"re-fetched bytes that differ")
    assert "do not match" in (source_bytes_error(local_path, digest, tmp_path) or "")


def _write_corpus(tmp_path: Path, *, entry: dict[str, object] | None, body: bytes | None) -> tuple[Path, Path]:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    record = json.loads((REPO_ROOT / "parsed" / "E09000033.json").read_text(encoding="utf-8"))
    record["compliance_status"] = "published_date_unknown"
    record["publication_date"] = None
    record["reconciliation_checks"] = {"needs_human_review": False, "flags": []}
    record["source_documents"] = [_doc()]
    (parsed / "E09000033.json").write_text(json.dumps(record), encoding="utf-8")

    raw = tmp_path / "raw"
    raw.mkdir()
    manifest = {} if entry is None else {"E09000033": entry}
    (raw / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if body is not None:
        source = raw / "E09000033" / "ifs_2025_26.pdf"
        source.parent.mkdir(parents=True)
        source.write_bytes(body)
    return parsed, raw


def test_absent_source_bytes_quarantine_the_authority_instead_of_failing_the_build(tmp_path: Path) -> None:
    """A clean checkout has no council PDFs; the build must quarantine, not crash."""
    parsed, raw = _write_corpus(tmp_path, entry=_manifest_entry(), body=None)

    summary = build_index(
        parsed,
        REPO_ROOT / "config" / "london_lpas.csv",
        REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        tmp_path / "idx.db",
        raw_dir=raw,
    )

    assert summary["quarantined_lpas"] == 1
    assert summary["pots_indexed"] == 0


def test_drifted_source_bytes_quarantine_the_authority(tmp_path: Path) -> None:
    parsed, raw = _write_corpus(tmp_path, entry=_manifest_entry(), body=b"re-fetched but different")

    summary = build_index(
        parsed,
        REPO_ROOT / "config" / "london_lpas.csv",
        REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        tmp_path / "idx.db",
        raw_dir=raw,
    )

    assert summary["quarantined_lpas"] == 1


def test_quarantine_reason_is_recorded_for_surfacing(tmp_path: Path) -> None:
    """The API must be able to explain why an authority returned nothing."""
    import sqlite3

    parsed, raw = _write_corpus(tmp_path, entry=_manifest_entry(), body=None)
    db = tmp_path / "idx.db"
    build_index(
        parsed,
        REPO_ROOT / "config" / "london_lpas.csv",
        REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db,
        raw_dir=raw,
    )

    with sqlite3.connect(db) as conn:
        flags_json = conn.execute(
            "SELECT reconciliation_flags_json FROM lpas WHERE lpa_code = 'E09000033'"
        ).fetchone()[0]
    flags = [str(flag) for flag in json.loads(flags_json)]
    assert any(flag.startswith("SOURCE_UNVERIFIED_QUARANTINED:") for flag in flags), flags


def test_untrusted_metadata_still_aborts_the_build(tmp_path: Path) -> None:
    """Integrity faults must never be downgraded to a quarantine."""
    parsed, raw = _write_corpus(tmp_path, entry=_manifest_entry(sha256="0" * 64), body=_BODY)

    with pytest.raises(ValueError, match="untrusted main IFS metadata"):
        build_index(
            parsed,
            REPO_ROOT / "config" / "london_lpas.csv",
            REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
            tmp_path / "idx.db",
            raw_dir=raw,
        )


def test_unreachable_council_is_quarantined_while_other_authorities_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The original CI failure: one 403 must not abort verification of every other authority."""
    parsed, raw = _write_corpus(tmp_path, entry=_manifest_entry(), body=None)
    # Add a second, healthy authority that should still verify.
    other = json.loads((REPO_ROOT / "parsed" / "E09000033.json").read_text(encoding="utf-8"))
    other_code, other_domain = "E09000005", "brent.gov.uk"
    other.update(lpa_code=other_code, lpa_name="Brent", compliance_status="published_date_unknown", publication_date=None)
    other["reconciliation_checks"] = {"needs_human_review": False, "flags": []}
    other_url = f"https://www.{other_domain}/ifs-2025-26.pdf"
    other_body = b"brent pinned bytes"
    other_digest = hashlib.sha256(other_body).hexdigest()
    other["source_documents"] = [
        _doc(url=other_url, sha256=other_digest, local_path=f"raw/{other_code}/ifs_2025_26.pdf")
    ]
    (parsed / f"{other_code}.json").write_text(json.dumps(other), encoding="utf-8")

    manifest = json.loads((raw / "manifest.json").read_text(encoding="utf-8"))
    manifest[other_code] = {
        "status": "downloaded",
        "bytes_written": len(other_body),
        "url": other_url,
        "final_url": other_url,
        "sha256": other_digest,
        "local_path": f"raw/{other_code}/ifs_2025_26.pdf",
        "file_type": "pdf",
    }
    (raw / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def fake_fetch(url: str, target: Path, *, max_bytes: int, **_: object) -> SimpleNamespace:
        if url == _URL:
            raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(other_body)
        return SimpleNamespace(
            sha256=other_digest,
            bytes_written=len(other_body),
            final_url=other_url,
        )

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)

    report = fetch_module.fetch_publication_sources(parsed, raw)

    assert report["verified"] == [other_code]
    assert list(report["unverified"]) == ["E09000033"]
    assert "unreachable" in report["unverified"]["E09000033"]


def test_drifted_local_copy_is_refetched_rather_than_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-fetched HTML bundle can legitimately differ; drift must trigger a re-pin, not an abort."""
    parsed, raw = _write_corpus(tmp_path, entry=_manifest_entry(), body=b"stale bytes from an older run")

    def fake_fetch(url: str, target: Path, *, max_bytes: int, **_: object) -> SimpleNamespace:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_BODY)
        return SimpleNamespace(sha256=_DIGEST, bytes_written=len(_BODY), final_url=_URL)

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)

    report = fetch_module.fetch_publication_sources(parsed, raw)

    assert report["verified"] == ["E09000033"]
    assert report["unverified"] == {}
    assert (raw / "E09000033" / "ifs_2025_26.pdf").read_bytes() == _BODY


def test_republished_upstream_source_is_quarantined_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A council that reissues its statement changes the checksum; withhold it, don't abort the run."""
    parsed, raw = _write_corpus(tmp_path, entry=_manifest_entry(), body=None)
    republished = b"the council reissued the statement with a corrected table"

    def fake_fetch(url: str, target: Path, *, max_bytes: int, **_: object) -> SimpleNamespace:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(republished)
        return SimpleNamespace(
            sha256=hashlib.sha256(republished).hexdigest(),
            bytes_written=len(republished),
            final_url=url,
        )

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)

    report = fetch_module.fetch_publication_sources(parsed, raw)

    assert report["verified"] == []
    assert "changed since it was pinned" in report["unverified"]["E09000033"]
    # Unpinned bytes must never be left behind for the indexer to pick up.
    assert not (raw / "E09000033" / "ifs_2025_26.pdf").exists()


def test_malformed_manifest_subpages_remain_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manifest shape is an integrity fault, so it still aborts rather than quarantining."""
    parsed, raw = _write_corpus(
        tmp_path, entry=_manifest_entry(subpage_urls="not-a-list"), body=None
    )

    def fake_fetch(url: str, target: Path, *, max_bytes: int, **_: object) -> SimpleNamespace:
        raise AssertionError("a malformed manifest must be rejected before any network call")

    monkeypatch.setattr(fetch_module, "fetch_with_fallback", fake_fetch)

    with pytest.raises(ValueError, match="subpage_urls must be a list of strings"):
        fetch_module.fetch_publication_sources(parsed, raw)
