"""Integrity, provenance, and statutory-deadline tests for the London 2025/26 IFS FOI campaign."""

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
GBP_TOKEN_RE = re.compile(r"£[0-9][0-9,]*(?:\.[0-9]+)?m?")


def test_statutory_deadline_follows_foia_s10_uk_wide_bank_holidays() -> None:
    cfg = foi_campaign.load_wdtk_config()
    holidays, covered_years = foi_campaign.parse_bank_holidays(cfg)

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


def test_wdtk_config_sanitized_and_pushback_warnings_accurate() -> None:
    cfg_path = REPO_ROOT / "config" / "wdtk_authorities.json"
    raw = cfg_path.read_text(encoding="utf-8")
    for forbidden in ("jsessionid", "csrfhash", "sessionid"):
        assert forbidden not in raw.lower(), f"Session token leaked into config: {forbidden}"

    cfg = foi_campaign.load_wdtk_config(cfg_path)
    authorities = cfg["authorities"]
    assert len(authorities) == 34
    assert authorities["E09000004"]["wdtk_webform_pushback_warning"] is True
    assert authorities["E09000017"]["wdtk_webform_pushback_warning"] is True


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


def test_wave2_monetary_figures_trace_verbatim_to_parsed_json() -> None:
    wave2_files = sorted((REPO_ROOT / "data" / "foi_campaign" / "wave2").glob("*_clarification_foi.txt"))
    assert len(wave2_files) == 20

    for p in wave2_files:
        code = p.name.removesuffix("_clarification_foi.txt")
        draft = p.read_text(encoding="utf-8")
        parsed_doc = json.loads((REPO_ROOT / "parsed" / f"{code}.json").read_text(encoding="utf-8"))
        # Decode JSON so unicode escapes match verbatim prose & numeric values
        parsed_text = json.dumps(parsed_doc, ensure_ascii=False)
        if code == "MDC-OPDC":
            parsed_text += "\n" + (REPO_ROOT / "audits" / "opdc-fund-holder-request.md").read_text(
                encoding="utf-8"
            )

        for token in GBP_TOKEN_RE.findall(draft):
            cleaned = token.rstrip(".,;:")
            if cleaned in parsed_text:
                continue
            num_str = cleaned.lstrip("£").replace(",", "")
            assert not num_str.endswith("m"), f"{code}: unbacked rounded figure {cleaned}"
            val = float(num_str)
            candidates = {
                num_str,
                str(val),
                f"{val:.2f}",
                f"{int(val)}" if val.is_integer() else num_str,
                f"£{int(val):,}" if val.is_integer() else f"£{val:,.2f}",
            }
            assert any(
                re.search(rf"(?<!\d){re.escape(c)}(?!\d)", parsed_text) for c in candidates
            ), f"{code}: monetary token {cleaned} not found in parsed/{code}.json"


def test_all_31_targets_registered_and_urls_safe_and_roundtrip() -> None:
    rows, _cfg = foi_campaign.build_campaign_rows()
    assert len(rows) == 31

    by_wave: dict[str, int] = {}
    for row in rows:
        by_wave[row["wave"]] = by_wave.get(row["wave"], 0) + 1
        draft_path = REPO_ROOT / row["draft_path"]
        assert draft_path.is_file(), f"Missing draft: {draft_path}"
        draft_text = draft_path.read_text(encoding="utf-8")

        if row["wave"] != "wave_1_overdue":
            parsed_doc = json.loads((REPO_ROOT / "parsed" / f"{row['lpa_code']}.json").read_text(encoding="utf-8"))
            src_url = parsed_doc["source_documents"][0]["url"]
            assert src_url in draft_text, f"{row['lpa_code']} missing verified source URL citation"

        # Short launch URL in DISPATCH_PACK.md stays compact (< 400 chars) and round-trips & safely
        parsed_short = urlsplit(row["wdtk_launch_url"])
        assert parsed_short.scheme == "https" and parsed_short.netloc == "www.whatdotheyknow.com"
        assert parsed_short.path == f"/new/{row['wdtk_slug']}"
        assert len(row["wdtk_launch_url"]) < 400
        qs_short = parse_qs(parsed_short.query)
        assert qs_short["title"][0] == foi_campaign.clean_wdtk_title(row["subject"])
        assert "london_ifs_2025_26" in qs_short["tags"][0]

        # Full prefill URL round-trips body cleanly without duplicate salutations/placeholders
        parsed_full = urlsplit(row["wdtk_prefill_url"])
        qs_full = parse_qs(parsed_full.query)
        body = qs_full["default_letter"][0]
        assert not body.lower().startswith("dear "), row["lpa_code"]
        assert "[Local LCC" not in body and "[Applicant Name" not in body, row["lpa_code"]

    assert by_wave == {
        "wave_1_overdue": 11,
        "wave_2a_full_quarantine": 3,
        "wave_2b_headline_quarantine": 15,
        "wave_2c_schedule2_omissions": 2,
    }

    with (REPO_ROOT / "data" / "foi_campaign" / "campaign_register.csv").open("r", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == 31
    hillingdon_csv = next(r for r in csv_rows if r["lpa_code"] == "E09000017")
    assert hillingdon_csv["wdtk_webform_pushback_warning"] == "true"

    md_text = (REPO_ROOT / "data" / "foi_campaign" / "DISPATCH_PACK.md").read_text(encoding="utf-8")
    for row in rows:
        assert row["lpa_code"] in md_text
        assert row["wdtk_slug"] in md_text


def test_url_builder_validation_and_roundtrip_ampersand() -> None:
    url = foi_campaign.build_wdtk_url(
        "ealing_borough_council",
        "FOIA / EIR Request — S106 & CIL Reconciliation (A&B)",
        ["london_ifs_2025_26", "wave1"],
        body="Line 1: S106 & CIL\nLine 2: £100?",
    )
    qs = parse_qs(urlsplit(url).query)
    assert qs["title"][0] == "S106 & CIL Reconciliation (A&B)"
    assert qs["default_letter"][0] == "Line 1: S106 & CIL\nLine 2: £100?"

    with pytest.raises(ValueError, match="Invalid WhatDoTheyKnow slug"):
        foi_campaign.build_wdtk_url("bad/slug?x=1", "Valid", ["tag"])

    with pytest.raises(ValueError, match="exceeds 180 chars"):
        foi_campaign.build_wdtk_url("ealing_borough_council", "x" * 181, ["tag"])


def test_build_preserves_state_and_recomputes_deadlines_on_calendar_change(tmp_path: Path) -> None:
    reg_csv = tmp_path / "campaign_register.csv"
    dispatch_md = tmp_path / "DISPATCH_PACK.md"

    rows, cfg = foi_campaign.build_campaign_rows(register_csv_path=reg_csv)
    ealing = next(r for r in rows if r["lpa_code"] == "E09000009")
    ealing["status"] = "sent"
    ealing["submitted_date"] = "2027-01-04"
    ealing["first_working_day"] = "2027-01-05"
    ealing["statutory_due_date"] = "2027-01-29"  # intentionally stale
    ealing["wdtk_request_url"] = "https://www.whatdotheyknow.com/request/ealing_2025_26_ifs"
    ealing["council_ref"] = "FOI-2027-001"
    foi_campaign.write_campaign_files(rows, cfg, reg_csv, dispatch_md)

    rebuilt, _ = foi_campaign.build_campaign_rows(register_csv_path=reg_csv)
    ealing2 = next(r for r in rebuilt if r["lpa_code"] == "E09000009")
    assert ealing2["status"] == "sent"
    assert ealing2["submitted_date"] == "2027-01-04"
    assert ealing2["first_working_day"] == "2027-01-05"
    # Recomputed from live UK bank holidays rather than keeping stale 2027-01-29
    assert ealing2["statutory_due_date"] == "2027-02-01"
    assert ealing2["wdtk_request_url"] == "https://www.whatdotheyknow.com/request/ealing_2025_26_ifs"
    assert ealing2["council_ref"] == "FOI-2027-001"
