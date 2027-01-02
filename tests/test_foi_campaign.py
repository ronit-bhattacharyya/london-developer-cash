"""Integrity and deadline-calculation tests for the London 2025/26 IFS FOI campaign."""

from __future__ import annotations

import csv
import datetime as dt
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import scripts.foi_campaign as foi_campaign

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_statutory_deadline_handles_weekends_and_bank_holidays() -> None:
    cfg = foi_campaign.load_wdtk_config()
    holidays = foi_campaign.parse_bank_holidays(cfg)

    # Saturday 2 Jan 2027 -> receipt Monday 4 Jan 2027 -> 20 working days = Monday 1 Feb 2027
    rec, due = foi_campaign.statutory_due_date(dt.date(2027, 1, 2), holidays)
    assert rec == dt.date(2027, 1, 4)
    assert due == dt.date(2027, 2, 1)

    # Monday 4 Jan 2027 -> same receipt day and same due date
    rec2, due2 = foi_campaign.statutory_due_date(dt.date(2027, 1, 4), holidays)
    assert rec2 == dt.date(2027, 1, 4)
    assert due2 == dt.date(2027, 2, 1)

    # New Year's Day (Fri 1 Jan 2027) is a bank holiday -> receipt Monday 4 Jan 2027
    rec_ny, due_ny = foi_campaign.statutory_due_date(dt.date(2027, 1, 1), holidays)
    assert rec_ny == dt.date(2027, 1, 4)
    assert due_ny == dt.date(2027, 2, 1)

    # Crossing Good Friday (26 Mar) and Easter Monday (29 Mar) adds 2 extra working days
    rec_e, due_e = foi_campaign.statutory_due_date(dt.date(2027, 3, 5), holidays)
    assert rec_e == dt.date(2027, 3, 5)
    assert due_e == dt.date(2027, 4, 6)


def test_wave1_drafts_are_clean_and_have_no_stale_published_files() -> None:
    parsed_dir = REPO_ROOT / "parsed"
    missing_codes = sorted(
        json.loads(p.read_text(encoding="utf-8"))["lpa_code"]
        for p in parsed_dir.glob("*.json")
        if json.loads(p.read_text(encoding="utf-8")).get("compliance_status") == "missing_2025_26"
    )
    assert len(missing_codes) == 11

    draft_files = sorted((REPO_ROOT / "data" / "foi_drafts").glob("*_foi_draft.txt"))
    draft_codes = [p.name.removesuffix("_foi_draft.txt") for p in draft_files]
    assert draft_codes == missing_codes

    for p in draft_files:
        text = p.read_text(encoding="utf-8")
        assert "Schedule 2 Paragraph 1 CIL report" in text, p.name
        assert "Schedule 2 Paragraph 2 CIL report" not in text, p.name
        assert "appropriate cost limit" in text, p.name


def test_wave2_drafts_cite_verified_source_urls_and_all_31_targets_registered() -> None:
    register = json.loads(
        (REPO_ROOT / "data" / "foi_campaign" / "campaign_register.json").read_text(encoding="utf-8")
    )
    assert register["total_requests"] == 31
    assert register["counts_by_wave"] == {
        "wave_1_overdue": 11,
        "wave_2a_full_quarantine": 3,
        "wave_2b_headline_quarantine": 15,
        "wave_2c_schedule2_omissions": 2,
    }

    for entry in register["requests"]:
        draft_path = REPO_ROOT / entry["draft_path"]
        assert draft_path.is_file(), f"Missing draft: {draft_path}"
        draft_text = draft_path.read_text(encoding="utf-8")

        # Wave 2 drafts must explicitly cite the authority's verified source IFS URL
        if entry["wave"] != "wave_1_overdue":
            assert entry["source_ifs_url"], entry["lpa_code"]
            assert entry["source_ifs_url"] in draft_text, f"{entry['lpa_code']} missing source URL citation"

        # Every pre-filled WDTK URL must point to whatdotheyknow.com/new/<slug> with stripped placeholders
        parsed_url = urlsplit(entry["wdtk_prefill_url"])
        assert parsed_url.scheme == "https"
        assert parsed_url.netloc == "www.whatdotheyknow.com"
        assert parsed_url.path == f"/new/{entry['wdtk_slug']}"
        qs = parse_qs(parsed_url.query)
        assert qs.get("title") and qs["title"][0]
        assert qs.get("tags") and "london_ifs_2025_26" in qs["tags"][0]
        assert entry["wdtk_body_prefilled"] is True
        body = qs["default_letter"][0]
        assert not body.lower().startswith("dear "), entry["lpa_code"]
        assert "[Local LCC" not in body and "[Applicant Name" not in body, entry["lpa_code"]

    # CSV and Markdown dispatch pack stay in sync with JSON
    csv_path = REPO_ROOT / "data" / "foi_campaign" / "campaign_register.csv"
    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 31

    md_text = (REPO_ROOT / "data" / "foi_campaign" / "DISPATCH_PACK.md").read_text(encoding="utf-8")
    for entry in register["requests"]:
        assert entry["lpa_code"] in md_text
        assert entry["wdtk_slug"] in md_text


def test_build_register_preserves_logged_submission_state(tmp_path: Path) -> None:
    reg_json = tmp_path / "campaign_register.json"
    reg_csv = tmp_path / "campaign_register.csv"
    dispatch_md = tmp_path / "DISPATCH_PACK.md"

    payload = foi_campaign.build_register(register_json_path=reg_json)
    ealing = next(r for r in payload["requests"] if r["lpa_code"] == "E09000009")
    ealing["status"] = "sent"
    ealing["submitted_date"] = "2027-01-04"
    ealing["wdtk_request_url"] = "https://www.whatdotheyknow.com/request/ealing_2025_26_ifs"
    ealing["council_ref"] = "FOI-2027-001"
    foi_campaign.write_register_files(payload, reg_json, reg_csv, dispatch_md)

    rebuilt = foi_campaign.build_register(register_json_path=reg_json)
    ealing2 = next(r for r in rebuilt["requests"] if r["lpa_code"] == "E09000009")
    assert ealing2["status"] == "sent"
    assert ealing2["submitted_date"] == "2027-01-04"
    assert ealing2["receipt_working_day"] == "2027-01-04"
    assert ealing2["statutory_due_date"] == "2027-02-01"
    assert ealing2["wdtk_request_url"] == "https://www.whatdotheyknow.com/request/ealing_2025_26_ifs"
    assert ealing2["council_ref"] == "FOI-2027-001"
