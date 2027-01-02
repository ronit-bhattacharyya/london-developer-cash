"""Integrity tests for Wave 1 FOI drafts, dispatch pack, and campaign register."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent


def _missing_2025_26_codes() -> list[str]:
    codes: list[str] = []
    for p in sorted((REPO_ROOT / "parsed").glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        if doc.get("compliance_status") == "missing_2025_26":
            codes.append(doc["lpa_code"])
    return sorted(codes)


def test_wave1_drafts_align_with_ifs_schema_schedule_2_sections() -> None:
    schema = json.loads((REPO_ROOT / "config" / "ifs_schema.json").read_text(encoding="utf-8"))
    required_sections = set(schema.get("required") or [])
    assert "cil_schedule_2_para_1" in required_sections
    assert "s106_schedule_2_para_3" in required_sections

    missing_codes = _missing_2025_26_codes()
    assert missing_codes, "Expected at least one missing_2025_26 LPA in parsed/*.json"

    for code in missing_codes:
        draft_path = REPO_ROOT / "data" / "foi_drafts" / f"{code}_foi_draft.txt"
        assert draft_path.is_file(), f"Missing Wave 1 draft for {code}"
        text = draft_path.read_text(encoding="utf-8")
        assert "Schedule 2 Paragraph 1 CIL report" in text, code
        assert "Paragraph 3 Section 106 summary" in text, code
        assert "Schedule 2 Paragraph 2 CIL report" not in text, code
        assert "appropriate cost limit" in text, code


def test_wave1_campaign_register_and_dispatch_pack_stay_in_sync() -> None:
    missing_codes = _missing_2025_26_codes()
    csv_path = REPO_ROOT / "data" / "foi_campaign" / "campaign_register.csv"
    md_text = (REPO_ROOT / "data" / "foi_campaign" / "DISPATCH_PACK.md").read_text(encoding="utf-8")
    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    assert sorted(r["lpa_code"] for r in rows) == missing_codes

    for row in rows:
        code = row["lpa_code"]
        url = row["wdtk_new_request_url"]
        parsed = urlsplit(url)
        assert parsed.scheme == "https" and parsed.netloc == "www.whatdotheyknow.com"
        assert parsed.path.startswith("/new/") and not parsed.query and not parsed.fragment
        assert (REPO_ROOT / row["draft_path"]).is_file()
        expected_row = (
            f"| **{row['lpa_name']}** | `{code}` | [Open on WDTK]({url}) | `{row['draft_path']}` |"
        )
        assert expected_row in md_text, f"Row mismatch between CSV and DISPATCH_PACK.md for {code}"
