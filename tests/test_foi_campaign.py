"""Integrity tests for Wave 1 FOI drafts, dispatch pack, and campaign register."""

from __future__ import annotations

import csv
import datetime as dt
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
VALID_REGISTER_STATUSES = {
    "ready_to_send",
    "sent",
    "acknowledged",
    "response_received",
    "internal_review",
    "closed_ingested",
}


def _missing_2025_26_codes() -> list[str]:
    codes: list[str] = []
    for p in sorted((REPO_ROOT / "parsed").glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise AssertionError(f"Invalid JSON in {p.name}: {exc}") from exc
        assert isinstance(doc, dict) and "lpa_code" in doc, f"Missing lpa_code in {p.name}"
        if doc.get("compliance_status") == "missing_2025_26":
            codes.append(doc["lpa_code"])
    return sorted(codes)


def _validate_register_row(row: dict[str, str]) -> None:
    code = row["lpa_code"]
    status = row["status"]
    if status not in VALID_REGISTER_STATUSES:
        raise ValueError(f"{code}: invalid status {status!r}")
    if status == "ready_to_send":
        if row["submitted_date"] or row["wdtk_request_url"]:
            raise ValueError(f"{code}: ready_to_send row must not have submitted_date or request URL")
    else:
        dt.date.fromisoformat(row["submitted_date"])
        req = urlsplit(row["wdtk_request_url"])
        if (
            req.scheme != "https"
            or req.netloc != "www.whatdotheyknow.com"
            or not req.path.startswith("/request/")
            or req.query
            or req.fragment
        ):
            raise ValueError(f"{code}: invalid WDTK request URL {row['wdtk_request_url']!r}")
    parsed = urlsplit(row["wdtk_new_request_url"])
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www.whatdotheyknow.com"
        or not parsed.path.startswith("/new/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{code}: invalid WDTK new-request URL {row['wdtk_new_request_url']!r}")


def test_wave1_drafts_cite_schedule_2_and_cost_limit_clause() -> None:
    missing_codes = _missing_2025_26_codes()
    assert missing_codes, "Expected at least one missing_2025_26 LPA in parsed/*.json"

    for code in missing_codes:
        draft_path = REPO_ROOT / "data" / "foi_drafts" / f"{code}_foi_draft.txt"
        assert draft_path.is_file(), f"Missing Wave 1 draft for {code}"
        text = draft_path.read_text(encoding="utf-8")
        assert "Schedule 2 CIL report and Section 106 summary" in text, code
        assert "Schedule 2 Paragraph 2 CIL report" not in text, code
        assert "Paragraph 3 Section 106 summary" not in text, code
        assert "MCIL1/MCIL2" in text, code
        assert "appropriate cost limit" in text, code


def test_wave1_campaign_register_and_dispatch_pack_stay_in_sync() -> None:
    missing_codes = _missing_2025_26_codes()
    csv_path = REPO_ROOT / "data" / "foi_campaign" / "campaign_register.csv"
    md_text = (REPO_ROOT / "data" / "foi_campaign" / "DISPATCH_PACK.md").read_text(encoding="utf-8")
    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    assert sorted(r["lpa_code"] for r in rows) == missing_codes

    for row in rows:
        _validate_register_row(row)
        code = row["lpa_code"]
        url = row["wdtk_new_request_url"]
        assert (REPO_ROOT / row["draft_path"]).is_file()
        expected_row = (
            f"| **{row['lpa_name']}** | `{code}` | [Open on WDTK]({url}) | `{row['draft_path']}` |"
        )
        assert expected_row in md_text, f"Row mismatch between CSV and DISPATCH_PACK.md for {code}"


def test_register_row_validator_enforces_submitted_and_url_rules() -> None:
    base = {
        "lpa_code": "E09000009",
        "status": "sent",
        "submitted_date": "2027-01-04",
        "wdtk_request_url": "https://www.whatdotheyknow.com/request/ealing_2025_26_ifs",
        "wdtk_new_request_url": "https://www.whatdotheyknow.com/new/ealing_borough_council",
    }
    _validate_register_row(base)

    with pytest.raises(ValueError, match="invalid status"):
        _validate_register_row({**base, "status": "unknown"})
    with pytest.raises(ValueError):
        _validate_register_row({**base, "submitted_date": "04-01-2027"})
    with pytest.raises(ValueError, match="invalid WDTK request URL"):
        _validate_register_row({**base, "wdtk_request_url": "https://example.org/foi"})
    with pytest.raises(ValueError, match="invalid WDTK new-request URL"):
        _validate_register_row({**base, "wdtk_new_request_url": "https://example.org/new/ealing"})
    with pytest.raises(ValueError, match="ready_to_send row must not have"):
        _validate_register_row({**base, "status": "ready_to_send"})
