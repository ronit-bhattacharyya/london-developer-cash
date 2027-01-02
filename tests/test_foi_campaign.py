"""Integrity tests for Wave 1 FOI drafts, dispatch pack, and campaign register."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
EMAIL_RE = re.compile(r"^[a-z0-9._-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.gov\.uk$")


def _missing_2025_26_codes() -> list[str]:
    codes: list[str] = []
    for p in sorted((REPO_ROOT / "parsed").glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        if doc.get("compliance_status") == "missing_2025_26":
            codes.append(doc["lpa_code"])
    return sorted(codes)


def test_wave1_drafts_exist_and_cite_schedule_2_para_1() -> None:
    missing_codes = _missing_2025_26_codes()
    assert len(missing_codes) == 11

    for code in missing_codes:
        draft_path = REPO_ROOT / "data" / "foi_drafts" / f"{code}_foi_draft.txt"
        assert draft_path.is_file(), f"Missing Wave 1 draft for {code}"
        text = draft_path.read_text(encoding="utf-8")
        assert "Schedule 2 Paragraph 1 CIL report" in text, code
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
        url = row["wdtk_new_request_url"]
        parsed = urlsplit(url)
        assert parsed.scheme == "https" and parsed.netloc == "www.whatdotheyknow.com"
        assert parsed.path.startswith("/new/") and not parsed.query
        assert (REPO_ROOT / row["draft_path"]).is_file()
        assert url in md_text
        assert row["lpa_code"] in md_text
        assert row["draft_path"] in md_text

        contact = row["direct_foi_contact"]
        if contact.startswith("https://"):
            cp = urlsplit(contact)
            assert cp.netloc.endswith(".gov.uk") and not cp.query and not cp.fragment
        else:
            assert EMAIL_RE.fullmatch(contact), f"Unexpected direct_foi_contact: {contact!r}"
