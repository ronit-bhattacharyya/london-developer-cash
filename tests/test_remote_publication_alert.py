"""Unit tests for scripts.check_remote_publications."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from scripts import check_remote_publications as crp


def test_emits_alert_for_discovered_and_updated_without_touching_manifest(tmp_path: Path) -> None:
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
            "etag": '"v2|bad\nheader"',
            "last_modified": "Fri, 02 Jan 2027 05:00:00 GMT",
        },
        {
            "lpa_code": "E09000006",
            "lpa_name": "Bromley",
            "event": "head_check_error",
            "error": "timeout",
        },
    ]
    with patch.object(crp, "check_remote_headers", return_value=fake_events) as mock_check:
        summary = crp.run_check(lpas, manifest, out)

    assert summary == {"alerts": 1, "errors": 1, "checked_events": 2}
    assert manifest.read_text(encoding="utf-8") == original
    assert mock_check.call_args[0][1] != manifest
    body = out.read_text(encoding="utf-8")
    assert crp.ALERT_MARKER in body
    assert "document_updated" in body
    assert "Bromley" not in body
    assert '"v2\\|bad header"' in body


def test_no_alert_file_written_for_errors_only(tmp_path: Path) -> None:
    lpas = tmp_path / "lpas.csv"
    lpas.write_text("lpa_code,lpa_name,seed_ifs_2025_26_url\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    out = tmp_path / "alert.md"
    out.write_text("stale", encoding="utf-8")

    with patch.object(crp, "check_remote_headers", return_value=[{"event": "head_check_error"}]):
        summary = crp.run_check(lpas, manifest, out)

    assert summary == {"alerts": 0, "errors": 1, "checked_events": 1}
    assert not out.exists()
