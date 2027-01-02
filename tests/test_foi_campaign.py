"""Integrity and statutory-deadline tests for the London 2025/26 IFS FOI campaign."""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import scripts.foi_campaign as foi_campaign

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_statutory_deadline_follows_foia_s10_uk_wide_bank_holidays() -> None:
    cfg = foi_campaign.load_wdtk_config()
    holidays, covered_years = foi_campaign.parse_bank_holidays(cfg)

    # Verify flat uk_bank_holidays equals the exact sorted union of per-division GOV.UK lists.
    by_div = cfg["uk_bank_holidays_by_division"]
    assert set(by_div.keys()) == {"england-and-wales", "scotland", "northern-ireland"}
    union_dates = sorted({d for dates in by_div.values() for d in dates})
    assert cfg["uk_bank_holidays"] == union_dates

    # Under FOIA s.10(6), 2027-01-04 is Scotland's 2nd January substitute bank holiday (non-working day).
    # Received Sat 2 Jan 2027 (Day 0) -> Day 1 = Tue 5 Jan 2027 -> Day 20 = Mon 1 Feb 2027.
    day1, due = foi_campaign.statutory_due_date(dt.date(2027, 1, 2), holidays, covered_years)
    assert day1 == dt.date(2027, 1, 5)
    assert due == dt.date(2027, 2, 1)

    # Received Mon 4 Jan 2027 (Day 0) -> Day 1 = Tue 5 Jan 2027 -> Day 20 = Mon 1 Feb 2027.
    day1_mon, due_mon = foi_campaign.statutory_due_date(dt.date(2027, 1, 4), holidays, covered_years)
    assert day1_mon == dt.date(2027, 1, 5)
    assert due_mon == dt.date(2027, 2, 1)

    # Normal non-holiday weekend: Sat 9 Jan 2027 (Day 0) -> Day 1 = Mon 11 Jan -> Day 20 = Fri 5 Feb 2027.
    day1_wknd, due_wknd = foi_campaign.statutory_due_date(dt.date(2027, 1, 9), holidays, covered_years)
    assert day1_wknd == dt.date(2027, 1, 11)
    assert due_wknd == dt.date(2027, 2, 5)

    # Crossing NI St Patrick's Day (17 Mar), Good Friday (26 Mar), Easter Monday (29 Mar) -> Wed 7 Apr 2027.
    day1_e, due_e = foi_campaign.statutory_due_date(dt.date(2027, 3, 5), holidays, covered_years)
    assert day1_e == dt.date(2027, 3, 8)
    assert due_e == dt.date(2027, 4, 7)

    # Crossing into 2028 skips 2027-12-27/28 and 2028-01-03/04 cleanly.
    day1_28, due_28 = foi_campaign.statutory_due_date(dt.date(2027, 12, 20), holidays, covered_years)
    assert day1_28 == dt.date(2027, 12, 21)
    assert due_28 == dt.date(2028, 1, 21)

    # Uncovered calendar year fails loudly instead of silently miscounting bank holidays.
    with pytest.raises(ValueError, match="covered_bank_holiday_years"):
        foi_campaign.statutory_due_date(dt.date(2028, 12, 20), holidays, covered_years)


def test_wdtk_config_matches_active_london_lpas_and_has_provenance() -> None:
    cfg_path = REPO_ROOT / "config" / "wdtk_authorities.json"
    cfg = foi_campaign.load_wdtk_config(cfg_path)

    # Cryptographic SHA-256 provenance snapshots recorded for both upstream sources.
    snaps = cfg["source_snapshots"]
    for key in ("wdtk_all_authorities_csv", "gov_uk_bank_holidays_json"):
        assert re.fullmatch(r"[0-9a-f]{64}", snaps[key]["sha256"]), key
        assert snaps[key]["url"].startswith("https://")

    with (REPO_ROOT / "config" / "london_lpas.csv").open("r", encoding="utf-8") as fh:
        lpa_rows = list(csv.DictReader(fh))
    active_csv_codes = sorted(r["lpa_code"] for r in lpa_rows if r["status"] == "active")
    legacy_csv_codes = sorted(r["lpa_code"] for r in lpa_rows if r["status"] == "legacy_transition")
    assert legacy_csv_codes == ["MDC-LLDC"]

    authorities = cfg["authorities"]
    assert sorted(authorities.keys()) == active_csv_codes

    for code, entry in authorities.items():
        assert isinstance(entry["wdtk_id"], int) and entry["wdtk_id"] > 0, code
        assert foi_campaign.validate_wdtk_slug(entry["wdtk_slug"]) == entry["wdtk_slug"]
        if entry.get("direct_foi_email"):
            assert re.fullmatch(r"[a-z0-9._-]+@[a-z0-9.-]+\.gov\.uk", entry["direct_foi_email"]), code
        if entry.get("direct_foi_portal"):
            portal = foi_campaign._validate_https_url(f"{code} portal", entry["direct_foi_portal"])
            lower_portal = portal.lower()
            for tok in ("jsessionid", "csrfhash", "sessionid", "token="):
                assert tok not in lower_portal, f"{code}: session token {tok} in portal URL"

    for code in ("E09000004", "E09000017"):
        assert authorities[code]["wdtk_webform_pushback_warning"] is True
        assert authorities[code].get("wdtk_pushback_note_excerpt")


def test_wave1_drafts_clean_and_retired_drafts_are_already_published() -> None:
    parsed_dir = REPO_ROOT / "parsed"
    parsed_docs = {
        json.loads(p.read_text(encoding="utf-8"))["lpa_code"]: json.loads(p.read_text(encoding="utf-8"))
        for p in parsed_dir.glob("*.json")
    }
    missing_codes = sorted(
        code for code, doc in parsed_docs.items() if doc.get("compliance_status") == "missing_2025_26"
    )
    assert len(missing_codes) == 11

    for code in foi_campaign.RETIRED_WAVE1_CODES:
        doc = parsed_docs[code]
        assert doc["compliance_status"] in foi_campaign.PUBLISHED_STATUSES
        assert doc["source_documents"] and doc["source_documents"][0]["url"].startswith("https://")
        assert not (REPO_ROOT / "data" / "foi_drafts" / f"{code}_foi_draft.txt").exists()

    draft_files = sorted((REPO_ROOT / "data" / "foi_drafts").glob("*_foi_draft.txt"))
    draft_codes = [p.name.removesuffix("_foi_draft.txt") for p in draft_files]
    assert draft_codes == missing_codes

    for p in draft_files:
        text = p.read_text(encoding="utf-8")
        assert "Schedule 2 Paragraph 1 CIL report" in text, p.name
        assert "Schedule 2 Paragraph 2 CIL report" not in text, p.name
        assert "appropriate cost limit" in text, p.name


def test_active_targets_registered_and_csv_matches_dispatch_pack() -> None:
    rows, retired, _cfg = foi_campaign.build_campaign_rows()
    assert len(rows) == 11
    assert len(retired) == 5

    for row in rows:
        draft_path = REPO_ROOT / row["draft_path"]
        assert draft_path.is_file(), f"Missing draft: {draft_path}"

        parsed_short = urlsplit(row["wdtk_launch_url"])
        assert parsed_short.scheme == "https" and parsed_short.netloc == "www.whatdotheyknow.com"
        assert parsed_short.path == f"/new/{row['wdtk_slug']}"
        assert len(row["wdtk_launch_url"]) < foi_campaign.MAX_WDTK_SHORT_URL_LEN
        qs_short = parse_qs(parsed_short.query)
        assert qs_short["title"][0] == foi_campaign.clean_wdtk_title(row["subject"])
        assert "london_ifs_2025_26" in qs_short["tags"][0]

        parsed_full = urlsplit(row["wdtk_prefill_url"])
        qs_full = parse_qs(parsed_full.query)
        body = qs_full["default_letter"][0]
        assert not body.lower().startswith("dear "), row["lpa_code"]
        assert "[Local LCC" not in body and "[Applicant Name" not in body, row["lpa_code"]

    with (REPO_ROOT / "data" / "foi_campaign" / "campaign_register.csv").open("r", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == 11
    csv_by_code = {r["lpa_code"]: r for r in csv_rows}
    for row in rows:
        assert csv_by_code[row["lpa_code"]]["wdtk_launch_url"] == row["wdtk_launch_url"]

    md_text = (REPO_ROOT / "data" / "foi_campaign" / "DISPATCH_PACK.md").read_text(encoding="utf-8")
    for row in rows:
        assert row["wdtk_launch_url"] in md_text
    for item in retired:
        assert item["lpa_code"] in md_text
        assert item["source_url"].startswith("https://") and item["source_url"] in md_text


def test_url_markdown_and_tag_validation() -> None:
    url = foi_campaign.build_wdtk_url(
        "ealing_borough_council",
        "FOIA / EIR Request — S106 & CIL Reconciliation (A&B)",
        ["london_ifs_2025_26", "wave1", "lpa:e09000009"],
        body="Line 1: S106 & CIL\nLine 2: £100?",
    )
    qs = parse_qs(urlsplit(url).query)
    assert qs["title"][0] == "S106 & CIL Reconciliation (A&B)"
    assert qs["default_letter"][0] == "Line 1: S106 & CIL\nLine 2: £100?"

    assert foi_campaign._md_cell("A | B [link]\n`code`") == r"A \| B \[link\] \`code\`"

    with pytest.raises(ValueError, match="Invalid WhatDoTheyKnow slug"):
        foi_campaign.build_wdtk_url("bad/slug?x=1", "Valid", ["tag"])
    with pytest.raises(ValueError, match="Invalid WhatDoTheyKnow tag"):
        foi_campaign.build_wdtk_url("ealing_borough_council", "Valid", ["bad tag&x=1"])
    with pytest.raises(ValueError, match="exceeds 180 chars"):
        foi_campaign.build_wdtk_url("ealing_borough_council", "x" * 181, ["tag"])
    with pytest.raises(ValueError, match="must be < 400 chars"):
        foi_campaign.build_wdtk_url(
            "london_borough_of_barking_and_dagenham_council",
            "A" * 179,
            ["london_ifs_2025_26", "lcc_foi", "wave1", "extra_long_tag_" * 8],
            body=None,
        )
    with pytest.raises(ValueError, match="must be https://"):
        foi_campaign._validate_https_url("portal", "javascript:alert(1)")


def test_deadlines_receipt_ordering_archival_escalation_and_forged_csv_guard(tmp_path: Path) -> None:
    reg_csv = tmp_path / "campaign_register.csv"
    dispatch_md = tmp_path / "DISPATCH_PACK.md"

    rows, retired, cfg = foi_campaign.build_campaign_rows(register_csv_path=reg_csv)
    bank_holidays, covered_years = foi_campaign.parse_bank_holidays(cfg)

    with pytest.raises(ValueError, match="cannot be earlier than submitted_date"):
        foi_campaign._compute_deadline_fields("2027-01-05", "2027-01-04", bank_holidays, covered_years)
    with pytest.raises(ValueError, match="Invalid ISO date"):
        foi_campaign._compute_deadline_fields("2027/01/05", "", bank_holidays, covered_years, context="E09000009")
    with pytest.raises(SystemExit, match="email address"):
        foi_campaign._reject_email_pii("--notes", "Contact jane.doe@council.gov.uk")
    with pytest.raises(SystemExit, match="email address"):
        foi_campaign._reject_email_pii("--ref", "mailto:officer@example.org")

    ealing = next(r for r in rows if r["lpa_code"] == "E09000009")
    ealing["status"] = "ico_complaint"
    ealing["submitted_date"] = "2027-01-04"
    ealing["received_date"] = "2027-01-05"
    ealing["wdtk_request_url"] = "https://www.whatdotheyknow.com/request/ealing_2025_26_ifs"
    ealing["council_ref"] = "FOI-2027-001"
    camden = next(r for r in rows if r["lpa_code"] == "E09000007")
    camden["status"] = "sent"
    camden["notes"] = "Sent via postal backup"
    foi_campaign.write_campaign_files(rows, retired, cfg, reg_csv, dispatch_md)

    # Simulate Ealing and Camden later publishing 2025/26:
    # - Ealing's open ico_complaint MUST NOT be downgraded to closed_ingested.
    # - Camden's notes/status-only history MUST be preserved as closed_ingested.
    parsed_copy = tmp_path / "parsed"
    parsed_copy.mkdir()
    for p in (REPO_ROOT / "parsed").glob("*.json"):
        doc = json.loads(p.read_text(encoding="utf-8"))
        if doc["lpa_code"] in ("E09000009", "E09000007"):
            doc["compliance_status"] = "published_late"
        (parsed_copy / p.name).write_text(json.dumps(doc), encoding="utf-8")

    archived_rows, archived_retired, _ = foi_campaign.build_campaign_rows(
        parsed_dir=parsed_copy, register_csv_path=reg_csv
    )
    ealing_arch = next(r for r in archived_rows if r["lpa_code"] == "E09000009")
    assert ealing_arch["status"] == "ico_complaint"
    assert ealing_arch["deadline_basis"] == "confirmed_from_receipt"
    assert ealing_arch["statutory_due_date"] == "2027-02-02"
    camden_arch = next(r for r in archived_rows if r["lpa_code"] == "E09000007")
    assert camden_arch["status"] == "closed_ingested"
    assert camden_arch["notes"] == "Sent via postal backup"

    foi_campaign.write_campaign_files(archived_rows, archived_retired, cfg, reg_csv, dispatch_md)
    assert "Open Escalations" in dispatch_md.read_text(encoding="utf-8")

    overdue_after, _ = foi_campaign.find_deadlines(archived_rows, dt.date(2027, 2, 3))
    assert [r["lpa_code"] for r in overdue_after] == ["E09000009"]

    # Forged/unknown LPA row in CSV is rejected on rebuild.
    bad_csv = tmp_path / "forged.csv"
    bad_csv.write_text(
        reg_csv.read_text(encoding="utf-8")
        + "P0,wave_1_overdue,E99999999,Fake,sent,2027-01-04,,,2027-01-05,2027-02-01,fake,,https://evil.example/x,,,,false,,,\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unknown LPA code"):
        foi_campaign.build_campaign_rows(parsed_dir=parsed_copy, register_csv_path=bad_csv)
