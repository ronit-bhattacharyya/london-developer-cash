"""Unit tests for scripts.check_remote_publications."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

from scripts import check_remote_publications as crp


def test_emits_alert_and_errors_without_touching_manifest(tmp_path: Path) -> None:
    lpas = tmp_path / "lpas.csv"
    lpas.write_text("lpa_code,lpa_name,seed_ifs_2025_26_url\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    original = json.dumps({"E09000001": {"sha256": "abc123"}})
    manifest.write_text(original, encoding="utf-8")
    out = tmp_path / "alert.md"

    fake_events = [
        {
            "lpa_code": "E09000001",
            "lpa_name": "City of London",
            "event": "document_updated",
            "url": "https://example.gov.uk/ifs.pdf",
            "etag": "v2|@admin [click](https://evil.test)\n",
            "last_modified": "Fri, 02 Jan 2027 05:00:00 GMT",
        },
        {
            "lpa_code": "E09000006",
            "lpa_name": "Bromley",
            "url": "https://bromley.gov.uk/ifs.pdf",
            "event": "head_check_error",
            "error": "timeout",
        },
    ]
    with patch.object(crp, "check_remote_headers", return_value=fake_events) as mock_check:
        summary = crp.run_check(lpas, manifest, out)

    assert summary == {
        "alerts": 1,
        "errors": 1,
        "failed_urls": ["https://bromley.gov.uk/ifs.pdf"],
        "checked_events": 2,
    }
    assert manifest.read_text(encoding="utf-8") == original
    assert mock_check.call_args[0][1] != manifest
    body = out.read_text(encoding="utf-8")
    assert crp.ALERT_MARKER in body
    assert "document_updated" in body
    assert "### Failed HEAD checks" in body
    assert "https://bromley.gov.uk/ifs.pdf" in body
    assert "&#64;admin" in body
    assert "[click](" not in body


def test_errors_return_nonzero_from_main_and_write_report(tmp_path: Path) -> None:
    out = tmp_path / "alert.md"
    fake_events = [{"lpa_code": "E09000006", "url": "https://bromley.gov.uk/ifs.pdf", "event": "head_check_error", "error": "HTTP 500"}]
    with patch.object(crp, "check_remote_headers", return_value=fake_events), patch.object(
        sys, "argv", ["check_remote_publications.py", "--out", str(out)]
    ):
        rc = crp.main()

    assert rc == 1
    assert "Failed HEAD checks" in out.read_text(encoding="utf-8")


def test_clean_run_removes_stale_file_and_returns_zero(tmp_path: Path) -> None:
    lpas = tmp_path / "lpas.csv"
    lpas.write_text("lpa_code,lpa_name,seed_ifs_2025_26_url\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    out = tmp_path / "alert.md"
    out.write_text("stale", encoding="utf-8")

    with patch.object(crp, "check_remote_headers", return_value=[]):
        summary = crp.run_check(lpas, manifest, out)

    assert summary == {"alerts": 0, "errors": 0, "failed_urls": [], "checked_events": 0}
    assert not out.exists()
