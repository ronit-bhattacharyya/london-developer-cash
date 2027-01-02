"""Integrity tests for Wave 1 FOI drafts, dispatch pack, and campaign register."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
RETIRED_WAVE1_CODES = ("E09000010", "E09000017", "E09000027", "E09000030", "E09000033")
PUBLISHED_STATUSES = ("published_on_time", "published_late", "published_date_unknown")


def test_wave1_drafts_match_missing_lpas_and_retired_drafts_removed() -> None:
    parsed_docs = {
        (doc := json.loads(p.read_text(encoding="utf-8")))["lpa_code"]: doc
        for p in (REPO_ROOT / "parsed").glob("*.json")
    }
    missing_codes = sorted(
        code for code, doc in parsed_docs.items() if doc.get("compliance_status") == "missing_2025_26"
    )
    assert len(missing_codes) == 11

    for code in RETIRED_WAVE1_CODES:
        assert parsed_docs[code]["compliance_status"] in PUBLISHED_STATUSES
        assert not (REPO_ROOT / "data" / "foi_drafts" / f"{code}_foi_draft.txt").exists()

    draft_files = sorted((REPO_ROOT / "data" / "foi_drafts").glob("*_foi_draft.txt"))
    assert [p.name.removesuffix("_foi_draft.txt") for p in draft_files] == missing_codes

    for p in draft_files:
        text = p.read_text(encoding="utf-8")
        assert "Schedule 2 Paragraph 1 CIL report" in text, p.name
        assert "Schedule 2 Paragraph 2 CIL report" not in text, p.name
        assert "appropriate cost limit" in text, p.name


def test_wave1_campaign_register_and_dispatch_pack_stay_in_sync() -> None:
    csv_path = REPO_ROOT / "data" / "foi_campaign" / "campaign_register.csv"
    md_text = (REPO_ROOT / "data" / "foi_campaign" / "DISPATCH_PACK.md").read_text(encoding="utf-8")
    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    assert len(rows) == 11
    draft_codes = sorted(
        p.name.removesuffix("_foi_draft.txt")
        for p in (REPO_ROOT / "data" / "foi_drafts").glob("*_foi_draft.txt")
    )
    assert sorted(r["lpa_code"] for r in rows) == draft_codes

    for row in rows:
        url = row["wdtk_new_request_url"]
        parsed = urlsplit(url)
        assert parsed.scheme == "https" and parsed.netloc == "www.whatdotheyknow.com"
        assert parsed.path.startswith("/new/")
        assert (REPO_ROOT / row["draft_path"]).is_file()
        assert url in md_text
        assert row["lpa_code"] in md_text
        assert row["draft_path"] in md_text
        lower_contact = row["direct_foi_contact"].lower()
        for tok in ("jsessionid", "csrfhash", "sessionid"):
            assert tok not in lower_contact
