#!/usr/bin/env python3
"""
FOI / EIR Campaign Manager for London IFS Tracker.

Manages Wave 1 overdue 2025/26 LPA requests (data/foi_drafts/) and any Wave 2
clarification drafts present in data/foi_campaign/wave2/.

Subcommands:
  python scripts/foi_campaign.py build
  python scripts/foi_campaign.py prefill --lpa E09000009
  python scripts/foi_campaign.py log --lpa E09000009 --date 2027-01-04 --received-date 2027-01-04 --wdtk-url https://www.whatdotheyknow.com/request/...
  python scripts/foi_campaign.py status
  python scripts/foi_campaign.py check-deadlines --as-of 2027-02-02
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_WDTK_PATH = REPO_ROOT / "config" / "wdtk_authorities.json"
PARSED_DIR = REPO_ROOT / "parsed"
WAVE1_DIR = REPO_ROOT / "data" / "foi_drafts"
CAMPAIGN_DIR = REPO_ROOT / "data" / "foi_campaign"
WAVE2_DIR = CAMPAIGN_DIR / "wave2"
REGISTER_CSV = CAMPAIGN_DIR / "campaign_register.csv"
DISPATCH_PACK_MD = CAMPAIGN_DIR / "DISPATCH_PACK.md"

WDTK_ORIGIN = "https://www.whatdotheyknow.com"
WDTK_SLUG_RE = re.compile(r"^[a-z0-9_]+$")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
MAX_WDTK_TITLE_LEN = 180
WDTK_PREFILL_MAX_URL_LEN = 6000

VALID_STATUSES = (
    "ready_to_send",
    "sent",
    "acknowledged",
    "clarification_requested",
    "response_received",
    "overdue",
    "internal_review",
    "ico_complaint",
    "closed_ingested",
)

CSV_FIELDS = (
    "priority",
    "wave",
    "lpa_code",
    "lpa_name",
    "status",
    "submitted_date",
    "received_date",
    "deadline_basis",
    "first_working_day",
    "statutory_due_date",
    "wdtk_slug",
    "wdtk_new_request_url",
    "wdtk_request_url",
    "council_ref",
    "direct_foi_email",
    "direct_foi_portal",
    "wdtk_webform_pushback_warning",
    "draft_path",
    "response_date",
    "notes",
)

WAVE_SPECS = {
    "wave_1_overdue": {
        "label": "Wave 1 — Overdue 2025/26 IFS (Statutory Deadline Missed)",
        "short_tag": "wave1",
        "priority": "P0",
    },
    "wave_2a_full_quarantine": {
        "label": "Wave 2A — Full-Quarantine Published IFS (Clarification)",
        "short_tag": "wave2a",
        "priority": "P0",
    },
    "wave_2b_headline_quarantine": {
        "label": "Wave 2B — Headline-Quarantined Published IFS (Reconciliation)",
        "short_tag": "wave2b",
        "priority": "P1",
    },
    "wave_2c_schedule2_omissions": {
        "label": "Wave 2C — Statutory Schedule 2 Omissions (Clarification)",
        "short_tag": "wave2c",
        "priority": "P2",
    },
}

WAVE2_FULL_QUARANTINE = {"E09000011", "E09000013", "E09000026"}
WAVE2_SCHEDULE2_OMISSIONS = {"E09000017", "E09000031"}


def load_wdtk_config(path: Path = CONFIG_WDTK_PATH) -> dict[str, Any]:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("schema_version") != 1:
        raise ValueError(f"Unsupported wdtk_authorities schema_version: {cfg.get('schema_version')!r}")
    return cfg


def parse_bank_holidays(cfg: dict[str, Any]) -> tuple[set[dt.date], set[int]]:
    holidays = {dt.date.fromisoformat(d) for d in cfg.get("uk_bank_holidays", [])}
    years = {int(y) for y in cfg.get("covered_bank_holiday_years", [])}
    if not years:
        raise ValueError("covered_bank_holiday_years must not be empty")
    return holidays, years


def is_uk_working_day(day: dt.date, bank_holidays: set[dt.date], covered_years: set[int]) -> bool:
    """FOIA 2000 s.10(6) / EIR 2004 reg. 2(1): excludes weekends and bank holidays in any part of the UK."""
    if day.year not in covered_years:
        raise ValueError(
            f"Year {day.year} is outside covered_bank_holiday_years ({sorted(covered_years)}); "
            "update config/wdtk_authorities.json from https://www.gov.uk/bank-holidays.json."
        )
    return day.weekday() < 5 and day not in bank_holidays


def statutory_due_date(
    received: dt.date,
    bank_holidays: set[dt.date],
    covered_years: set[int],
    working_days: int = 20,
) -> tuple[dt.date, dt.date]:
    """Compute (first_working_day_day1, statutory_due_date_day20) under FOIA s.10(1) / EIR reg. 5(2).

    Per ICO guidance, the date of authority receipt (even on a weekend or bank holiday) is Day 0.
    Counting starts on Day 1 = the first UK working day strictly following the date of receipt.
    """
    cur = received
    first_day: dt.date | None = None
    counted = 0
    while counted < working_days:
        cur += dt.timedelta(days=1)
        if is_uk_working_day(cur, bank_holidays, covered_years):
            counted += 1
            if first_day is None:
                first_day = cur
    assert first_day is not None
    return first_day, cur


def extract_subject_and_wdtk_body(draft_text: str) -> tuple[str, str]:
    """Extract Subject line and body stripped of Dear.../Yours faithfully... for WDTK default_letter."""
    lines = draft_text.replace("\r\n", "\n").strip().splitlines()
    subject = ""
    body_lines: list[str] = []
    idx = 0
    if lines and lines[0].lower().startswith("subject:"):
        subject = lines[0].split(":", 1)[1].strip()
        idx = 1

    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and lines[idx].strip().lower().startswith("dear "):
        idx += 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    for line in lines[idx:]:
        if line.strip().lower().startswith("yours faithfully"):
            break
        body_lines.append(line)

    return subject, "\n".join(body_lines).strip()


def clean_wdtk_title(subject: str) -> str:
    title = subject.strip()
    for prefix in ("Freedom of Information / EIR Request — ", "FOIA / EIR Request — "):
        if title.startswith(prefix):
            title = title[len(prefix) :].strip()
            break
    if not title:
        raise ValueError("FOI draft subject must not be empty")
    if len(title) > MAX_WDTK_TITLE_LEN:
        raise ValueError(
            f"Cleaned WDTK title exceeds {MAX_WDTK_TITLE_LEN} chars ({len(title)}): {title!r}"
        )
    return title


def validate_wdtk_slug(slug: str) -> str:
    if not isinstance(slug, str) or not WDTK_SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid WhatDoTheyKnow slug: {slug!r}")
    return slug


def build_wdtk_url(
    wdtk_slug: str,
    subject: str,
    tags: list[str],
    body: str | None = None,
) -> str:
    """Build a host-validated Alaveteli/WhatDoTheyKnow new-request URL."""
    slug = validate_wdtk_slug(wdtk_slug)
    base_url = f"{WDTK_ORIGIN}/new/{slug}"
    parsed = urlsplit(base_url)
    if parsed.scheme != "https" or parsed.netloc != "www.whatdotheyknow.com":
        raise ValueError(f"Unexpected WhatDoTheyKnow host: {base_url!r}")

    title = clean_wdtk_title(subject)
    params: dict[str, str] = {"title": title, "tags": " ".join(tags)}
    if body is not None:
        params["default_letter"] = body
    url = f"{base_url}?{urlencode(params)}"
    if body is not None and len(url) > WDTK_PREFILL_MAX_URL_LEN:
        raise ValueError(
            f"Prefill URL for {slug} exceeds {WDTK_PREFILL_MAX_URL_LEN} chars ({len(url)}); shorten draft."
        )
    return url


def classify_wave(code: str, parsed_doc: dict[str, Any]) -> str | None:
    st = parsed_doc.get("compliance_status")
    if st == "missing_2025_26":
        return "wave_1_overdue"
    if st == "legacy_transition":
        return None
    if code in WAVE2_FULL_QUARANTINE:
        return "wave_2a_full_quarantine"
    if code in WAVE2_SCHEDULE2_OMISSIONS:
        return "wave_2c_schedule2_omissions"
    rc = parsed_doc.get("reconciliation_checks") or {}
    if rc.get("needs_human_review") or rc.get("headline_needs_review"):
        return "wave_2b_headline_quarantine"
    return None


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _load_existing_csv(register_csv_path: Path) -> dict[str, dict[str, str]]:
    if not register_csv_path.is_file():
        return {}
    with register_csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or "lpa_code" not in reader.fieldnames:
            raise ValueError(f"Malformed campaign register CSV header in {register_csv_path}")
        return {row["lpa_code"]: row for row in reader if row.get("lpa_code")}


def _compute_deadline_fields(
    submitted_date: str,
    received_date: str,
    bank_holidays: set[dt.date],
    covered_years: set[int],
) -> tuple[str, str, str]:
    """Return (deadline_basis, first_working_day, statutory_due_date) preferring actual receipt date."""
    if received_date:
        first_d, due_d = statutory_due_date(
            dt.date.fromisoformat(received_date), bank_holidays, covered_years
        )
        return "confirmed_from_receipt", first_d.isoformat(), due_d.isoformat()
    if submitted_date:
        first_d, due_d = statutory_due_date(
            dt.date.fromisoformat(submitted_date), bank_holidays, covered_years
        )
        return "indicative_from_submission", first_d.isoformat(), due_d.isoformat()
    return "", "", ""


def build_campaign_rows(
    parsed_dir: Path = PARSED_DIR,
    wave1_dir: Path = WAVE1_DIR,
    wave2_dir: Path = WAVE2_DIR,
    wdtk_config_path: Path = CONFIG_WDTK_PATH,
    register_csv_path: Path = REGISTER_CSV,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cfg = load_wdtk_config(wdtk_config_path)
    authorities = cfg["authorities"]
    bank_holidays, covered_years = parse_bank_holidays(cfg)
    existing_by_code = _load_existing_csv(register_csv_path)
    has_wave2_dir = wave2_dir.is_dir() and any(wave2_dir.glob("*_clarification_foi.txt"))

    wave_order = {
        "wave_1_overdue": 1,
        "wave_2a_full_quarantine": 2,
        "wave_2b_headline_quarantine": 3,
        "wave_2c_schedule2_omissions": 4,
    }

    rows: list[dict[str, Any]] = []
    for p in sorted(parsed_dir.glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        code = doc["lpa_code"]
        name = doc["lpa_name"]
        wave = classify_wave(code, doc)
        if not wave:
            continue

        if wave == "wave_1_overdue":
            draft_file = wave1_dir / f"{code}_foi_draft.txt"
            if not draft_file.is_file():
                raise FileNotFoundError(f"Missing Wave 1 FOI draft for {code} ({name}): {draft_file}")
        else:
            if not has_wave2_dir:
                continue
            draft_file = wave2_dir / f"{code}_clarification_foi.txt"
            if not draft_file.is_file():
                raise FileNotFoundError(f"Missing Wave 2 FOI draft for {code} ({name}): {draft_file}")

        auth = authorities.get(code)
        if not auth:
            raise KeyError(f"Missing verified WDTK authority record for {code} in {wdtk_config_path}")

        slug = validate_wdtk_slug(auth["wdtk_slug"])
        draft_text = draft_file.read_text(encoding="utf-8")
        subject, wdtk_body = extract_subject_and_wdtk_body(draft_text)
        spec = WAVE_SPECS[wave]
        tags = ["london_ifs_2025_26", "lcc_foi", spec["short_tag"], f"lpa:{code.lower()}"]

        short_launch_url = build_wdtk_url(slug, subject, tags, body=None)
        prefill_url = build_wdtk_url(slug, subject, tags, body=wdtk_body)

        prev = existing_by_code.get(code, {})
        submitted_date = (prev.get("submitted_date") or "").strip()
        received_date = (prev.get("received_date") or "").strip()
        deadline_basis, first_day_str, due_day_str = _compute_deadline_fields(
            submitted_date, received_date, bank_holidays, covered_years
        )

        rel_draft = draft_file.relative_to(REPO_ROOT).as_posix()
        rows.append(
            {
                "priority": spec["priority"],
                "wave": wave,
                "lpa_code": code,
                "lpa_name": name,
                "status": (prev.get("status") or "ready_to_send").strip(),
                "submitted_date": submitted_date,
                "received_date": received_date,
                "deadline_basis": deadline_basis,
                "first_working_day": first_day_str,
                "statutory_due_date": due_day_str,
                "wdtk_slug": slug,
                "wdtk_new_request_url": f"{WDTK_ORIGIN}/new/{slug}",
                "wdtk_launch_url": short_launch_url,
                "wdtk_prefill_url": prefill_url,
                "wdtk_body": wdtk_body,
                "wdtk_request_url": (prev.get("wdtk_request_url") or "").strip(),
                "council_ref": (prev.get("council_ref") or "").strip(),
                "direct_foi_email": auth.get("direct_foi_email") or "",
                "direct_foi_portal": auth.get("direct_foi_portal") or "",
                "wdtk_webform_pushback_warning": bool(auth.get("wdtk_webform_pushback_warning")),
                "draft_path": rel_draft,
                "response_date": (prev.get("response_date") or "").strip(),
                "notes": (prev.get("notes") or "").strip(),
                "subject": subject,
            }
        )

    rows.sort(key=lambda r: (wave_order[r["wave"]], r["lpa_name"]))
    return rows, cfg


def write_campaign_files(
    rows: list[dict[str, Any]],
    cfg: dict[str, Any],
    register_csv_path: Path = REGISTER_CSV,
    dispatch_md_path: Path = DISPATCH_PACK_MD,
) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_FIELDS), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        csv_row = {k: row.get(k, "") for k in CSV_FIELDS}
        csv_row["wdtk_webform_pushback_warning"] = (
            "true" if row.get("wdtk_webform_pushback_warning") else "false"
        )
        writer.writerow(csv_row)
    _atomic_write_text(register_csv_path, buf.getvalue())

    bank_holidays, covered_years = parse_bank_holidays(cfg)
    sat_day1, sat_due = statutory_due_date(dt.date(2027, 1, 2), bank_holidays, covered_years)
    tue_day1, tue_due = statutory_due_date(dt.date(2027, 1, 5), bank_holidays, covered_years)
    counts = {w: sum(1 for r in rows if r["wave"] == w) for w in WAVE_SPECS}
    active_wave_summary = " + ".join(
        f"**{counts[w]} {WAVE_SPECS[w]['short_tag'].upper()}**" for w in WAVE_SPECS if counts[w] > 0
    )

    md: list[str] = [
        "# London 2025/26 IFS FOI / EIR Campaign — Dispatch Pack",
        "",
        f"> **Active targets in register:** {len(rows)} London LPAs ({active_wave_summary}).  ",
        "> **Registry scope:** `config/wdtk_authorities.json` covers all 34 current London LPAs (32 London boroughs + City of London Corporation + `MDC-OPDC`). The 35th authority in `config/london_lpas.csv` (`MDC-LLDC`) is `legacy_transition` following the 1 December 2024 return of planning powers to Hackney, Newham, Tower Hamlets, and Waltham Forest.  ",
        "> **Primary channel:** [WhatDoTheyKnow.com](https://www.whatdotheyknow.com/) (requests and applicant names are permanently public and attributable).  ",
        f"> **Worked clock example (FOIA s.10(1) & s.10(6) / EIR reg. 5(2)):** Under FOIA s.10(6), UK-wide bank holidays (including Scotland's 2nd January substitute on Mon 4 Jan 2027) are non-working days, and Day 0 is the date of actual authority receipt. A request received on **Sat 2 Jan – Mon 4 Jan 2027** starts Day 1 on **{sat_day1.strftime('%a %d %b %Y')}** → indicative due date **{sat_due.strftime('%a %d %b %Y')}**; received **Tue 5 Jan 2027** → Day 1 **{tue_day1.strftime('%a %d %b %Y')}** → indicative due date **{tue_due.strftime('%a %d %b %Y')}**. Record `--received-date` once the authority acknowledges receipt to switch `deadline_basis` from `indicative_from_submission` to `confirmed_from_receipt`.",
        "",
        "## Pre-Flight Legal & Operational Checklist",
        "",
        "1. **Real name & public permanence (FOIA 2000 s.8(1)(b)):** Sign in to WhatDoTheyKnow using your real name (or a real coordinator's name); your display name and correspondence will be permanently public. Run `python scripts/foi_campaign.py prefill --lpa <LPA_CODE>` for the full `default_letter` URL or stripped body text (without duplicate `Dear ...` / `Yours faithfully` lines).",
        "2. **Compact launch links (< 400 chars):** Every link below carries space-separated Alaveteli tags (`london_ifs_2025_26 lcc_foi <wave> lpa:<code>`) and validated titles (<= 180 chars) to avoid HTTP 414/431 errors.",
        "3. **Web-form pushback notice (Bexley & Hillingdon):** Both `E09000004` (Bexley) and `E09000017` (Hillingdon) carry WhatDoTheyKnow's official warning that requests sent via WDTK email are legally valid under FOIA s.8 — do **not** re-submit via a council web-form if pushed back; cite ICO guidance and escalate if refused.",
        "4. **Rate pacing & public-repo privacy:** Submit in small daily batches (5–8/day) to respect WhatDoTheyKnow anti-spam controls. Never paste private caseworker emails or personal details into `--notes` (the register CSV is public).",
        "5. **Log every sent request immediately:**",
        "   ```bash",
        "   python scripts/foi_campaign.py prefill --lpa E09000009",
        "   python scripts/foi_campaign.py log --lpa E09000009 --date 2027-01-04 --received-date 2027-01-04 --wdtk-url https://www.whatdotheyknow.com/request/<slug>",
        "   python scripts/foi_campaign.py status",
        "   python scripts/foi_campaign.py check-deadlines",
        "   ```",
        "",
    ]

    for wave_key, spec in WAVE_SPECS.items():
        wave_rows = [r for r in rows if r["wave"] == wave_key]
        if not wave_rows:
            continue
        md.append(f"## {spec['label']} ({len(wave_rows)} LPAs — {spec['priority']})")
        md.append("")
        if wave_key != "wave_1_overdue":
            md.append(
                "> *Audit note:* Wave 2 clarification letters query quarantined or unresolved Schedule 2 figures from published 2025/26 statements; figures quoted are under human review and should not be cited as verified spendable balances until reconciled."
            )
            md.append("")
        md.append("| Priority | LPA | Status | Statutory Due | WhatDoTheyKnow Launch | Draft File | Fallback / Notes |")
        md.append("| --- | --- | --- | --- | --- | --- | --- |")
        for r in wave_rows:
            due = r["statutory_due_date"] or "—"
            launch = f"[Open on WDTK]({r['wdtk_launch_url']})"
            draft_link = f"`{r['draft_path']}`"
            notes_parts: list[str] = []
            if r["wdtk_webform_pushback_warning"]:
                notes_parts.append("WDTK web-form pushback note")
            if r["direct_foi_email"]:
                notes_parts.append(f"`{r['direct_foi_email']}`")
            elif r["direct_foi_portal"]:
                notes_parts.append(f"[Portal]({r['direct_foi_portal']})")
            if r["wdtk_request_url"]:
                notes_parts.append(f"[Live Request]({r['wdtk_request_url']})")
            fallback = "; ".join(notes_parts) or f"[WDTK Body]({WDTK_ORIGIN}/body/{r['wdtk_slug']})"
            md.append(
                f"| {r['priority']} | **{r['lpa_name']}** (`{r['lpa_code']}`) | `{r['status']}` | {due} | {launch} | {draft_link} | {fallback} |"
            )
        md.append("")

    md.extend(
        [
            "## Overdue Chaser & Internal Review Template (Day 21+)",
            "",
            "Use this template on WhatDoTheyKnow if an authority fails to respond by its confirmed `statutory_due_date` (20 working days from authority receipt under FOIA s.10(1) / EIR reg. 5(2)):",
            "",
            "```text",
            "Dear Freedom of Information Officer,",
            "",
            "Please pass this on to the person who conducts Freedom of Information / Environmental Information Regulations reviews.",
            "",
            "I am writing to request an internal review of [Authority Name]'s handling of my FOI/EIR request '[Subject]' (received on [Received Date]).",
            "",
            "By law, under Section 10(1) of the Freedom of Information Act 2000 and Regulation 5(2) of the Environmental Information Regulations 2004, the authority should have responded promptly and in any event within 20 working days (by [Statutory Due Date]). As of today, no substantive response has been received.",
            "",
            "Please provide the requested information without further delay and confirm when the overdue 2025/26 Infrastructure Funding Statement / reconciliation will be published. If a response is not received within 10 working days, I will refer the delay to the Information Commissioner's Office (ICO).",
            "",
            "Yours faithfully,",
            "[Applicant Name]",
            "```",
            "",
        ]
    )

    _atomic_write_text(dispatch_md_path, "\n".join(md))


def cmd_build(_args: argparse.Namespace) -> int:
    rows, cfg = build_campaign_rows()
    write_campaign_files(rows, cfg)
    print(
        f"Built FOI campaign register ({len(rows)} LPAs): "
        f"{REGISTER_CSV.relative_to(REPO_ROOT)}, {DISPATCH_PACK_MD.relative_to(REPO_ROOT)}"
    )
    return 0


def cmd_prefill(args: argparse.Namespace) -> int:
    rows, _cfg = build_campaign_rows()
    target = next((r for r in rows if r["lpa_code"].upper() == args.lpa.upper()), None)
    if not target:
        raise SystemExit(f"Unknown campaign LPA code: {args.lpa}")
    print(f"LPA: {target['lpa_code']} ({target['lpa_name']}) [{target['wave']}]")
    print(f"Title: {clean_wdtk_title(target['subject'])}")
    print(f"Short Launch URL ({len(target['wdtk_launch_url'])} chars): {target['wdtk_launch_url']}")
    print(f"Full Prefill URL ({len(target['wdtk_prefill_url'])} chars): {target['wdtk_prefill_url']}")
    print("\n--- WDTK Body (stripped of salutation/sign-off) ---")
    print(target["wdtk_body"])
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    if args.notes and EMAIL_RE.search(args.notes):
        raise SystemExit("Refusing to store an email address in public campaign notes; remove PII and retry.")
    rows, cfg = build_campaign_rows()
    bank_holidays, covered_years = parse_bank_holidays(cfg)
    target = next((r for r in rows if r["lpa_code"].upper() == args.lpa.upper()), None)
    if not target:
        raise SystemExit(f"Unknown campaign LPA code: {args.lpa}")

    target["status"] = args.status
    if args.date:
        target["submitted_date"] = dt.date.fromisoformat(args.date).isoformat()
    if args.received_date:
        target["received_date"] = dt.date.fromisoformat(args.received_date).isoformat()

    basis, first_d, due_d = _compute_deadline_fields(
        target["submitted_date"], target["received_date"], bank_holidays, covered_years
    )
    target["deadline_basis"] = basis
    target["first_working_day"] = first_d
    target["statutory_due_date"] = due_d

    if args.wdtk_url:
        parsed = urlsplit(args.wdtk_url.strip())
        if parsed.scheme != "https" or parsed.netloc != "www.whatdotheyknow.com":
            raise SystemExit(f"Expected a https://www.whatdotheyknow.com/... URL, got: {args.wdtk_url!r}")
        target["wdtk_request_url"] = args.wdtk_url.strip()
    if args.ref:
        target["council_ref"] = args.ref.strip()
    if args.response_date:
        target["response_date"] = dt.date.fromisoformat(args.response_date).isoformat()
    if args.notes is not None:
        target["notes"] = args.notes.strip()

    write_campaign_files(rows, cfg)
    print(
        f"Logged {target['lpa_code']} ({target['lpa_name']}): status={target['status']} "
        f"submitted={target['submitted_date']} received={target['received_date']} "
        f"due={target['statutory_due_date']} ({target['deadline_basis']})"
    )
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    rows, _cfg = build_campaign_rows()
    print(f"London 2025/26 IFS FOI Campaign — {len(rows)} active LPAs")
    print("By wave:")
    for wave in WAVE_SPECS:
        cnt = sum(1 for r in rows if r["wave"] == wave)
        if cnt:
            print(f"  {wave:<30} {cnt}")
    print("By status:")
    for st in sorted({r["status"] for r in rows}):
        cnt = sum(1 for r in rows if r["status"] == st)
        print(f"  {st:<30} {cnt}")
    return 0


def cmd_check_deadlines(args: argparse.Namespace) -> int:
    rows, _cfg = build_campaign_rows()
    as_of = (
        dt.date.fromisoformat(args.as_of)
        if args.as_of
        else dt.datetime.now(dt.timezone.utc).date()
    )
    overdue: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    for r in rows:
        due_str = r.get("statutory_due_date")
        if not due_str or r["status"] in ("response_received", "closed_ingested"):
            continue
        due = dt.date.fromisoformat(due_str)
        delta = (due - as_of).days
        if delta < 0:
            overdue.append(r)
        elif delta <= 5:
            upcoming.append(r)

    print(f"Deadline check as of {as_of.isoformat()} (UTC): {len(overdue)} overdue, {len(upcoming)} due within 5 days")
    for r in overdue:
        print(
            f"  OVERDUE  | {r['lpa_code']} {r['lpa_name']} | due {r['statutory_due_date']} "
            f"({r.get('deadline_basis') or ''}) | {r.get('wdtk_request_url') or ''}"
        )
    for r in upcoming:
        print(
            f"  UPCOMING | {r['lpa_code']} {r['lpa_name']} | due {r['statutory_due_date']} "
            f"({r.get('deadline_basis') or ''}) | {r.get('wdtk_request_url') or ''}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage the London 2025/26 IFS FOI/EIR Campaign.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("build", help="Rebuild campaign_register.csv and DISPATCH_PACK.md")

    p_pre = sub.add_parser("prefill", help="Print full WDTK prefill URL and stripped letter body for one LPA")
    p_pre.add_argument("--lpa", required=True, help="LPA code (e.g. E09000009 or MDC-OPDC)")

    p_log = sub.add_parser("log", help="Record a submitted or updated FOI request")
    p_log.add_argument("--lpa", required=True, help="LPA code (e.g. E09000009 or MDC-OPDC)")
    p_log.add_argument("--status", default="sent", choices=VALID_STATUSES)
    p_log.add_argument("--date", help="Submission date YYYY-MM-DD")
    p_log.add_argument("--received-date", help="Confirmed authority receipt date YYYY-MM-DD (preferred for FOIA s.10 clock)")
    p_log.add_argument("--wdtk-url", help="Public WhatDoTheyKnow request URL")
    p_log.add_argument("--ref", help="Council FOI reference number")
    p_log.add_argument("--response-date", help="Response received date YYYY-MM-DD")
    p_log.add_argument("--notes", help="Free-text notes (no personal emails/PII)")

    sub.add_parser("status", help="Show campaign summary counts")

    p_chk = sub.add_parser("check-deadlines", help="Check overdue and upcoming 20-working-day deadlines")
    p_chk.add_argument("--as-of", help="Reference date YYYY-MM-DD (defaults to UTC today)")

    args = parser.parse_args()
    if args.command == "build":
        return cmd_build(args)
    if args.command == "prefill":
        return cmd_prefill(args)
    if args.command == "log":
        return cmd_log(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "check-deadlines":
        return cmd_check_deadlines(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
