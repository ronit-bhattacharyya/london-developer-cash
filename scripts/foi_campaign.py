#!/usr/bin/env python3
"""
FOI / EIR Campaign Manager for London IFS Tracker (Wave 1 + Wave 2).

Manages:
  - Wave 1 (11 overdue 2025/26 LPAs — drafts in data/foi_drafts/)
  - Wave 2A (3 full-quarantine published LPAs — drafts in data/foi_campaign/wave2/)
  - Wave 2B (15 headline-quarantined published LPAs — drafts in data/foi_campaign/wave2/)
  - Wave 2C (2 Schedule 2 omission LPAs — drafts in data/foi_campaign/wave2/)

Subcommands:
  python scripts/foi_campaign.py build
  python scripts/foi_campaign.py log --lpa E09000009 --date 2027-01-04 --wdtk-url https://www.whatdotheyknow.com/request/...
  python scripts/foi_campaign.py status
  python scripts/foi_campaign.py check-deadlines --as-of 2027-02-02
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_WDTK_PATH = REPO_ROOT / "config" / "wdtk_authorities.json"
PARSED_DIR = REPO_ROOT / "parsed"
WAVE1_DIR = REPO_ROOT / "data" / "foi_drafts"
CAMPAIGN_DIR = REPO_ROOT / "data" / "foi_campaign"
WAVE2_DIR = CAMPAIGN_DIR / "wave2"
REGISTER_JSON = CAMPAIGN_DIR / "campaign_register.json"
REGISTER_CSV = CAMPAIGN_DIR / "campaign_register.csv"
DISPATCH_PACK_MD = CAMPAIGN_DIR / "DISPATCH_PACK.md"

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

# Conservative safe GET URL ceiling across browsers/CDNs for WhatDoTheyKnow prefill links.
WDTK_PREFILL_MAX_URL_LEN = 6000


def load_wdtk_config(path: Path = CONFIG_WDTK_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_bank_holidays(cfg: dict[str, Any]) -> set[dt.date]:
    return {dt.date.fromisoformat(d) for d in cfg.get("england_and_wales_bank_holidays_2027", [])}


def is_working_day(day: dt.date, bank_holidays: set[dt.date]) -> bool:
    return day.weekday() < 5 and day not in bank_holidays


def receipt_working_day(submitted: dt.date, bank_holidays: set[dt.date]) -> dt.date:
    """First working day on or after submission (UK FOIA s.10 / EIR reg. 5 receipt rule)."""
    cur = submitted
    while not is_working_day(cur, bank_holidays):
        cur += dt.timedelta(days=1)
    return cur


def statutory_due_date(
    submitted: dt.date,
    bank_holidays: set[dt.date],
    working_days: int = 20,
) -> tuple[dt.date, dt.date]:
    """Return (receipt_day, statutory_due_date) = 20 working days after receipt_day."""
    rec = receipt_working_day(submitted, bank_holidays)
    cur = rec
    counted = 0
    while counted < working_days:
        cur += dt.timedelta(days=1)
        if is_working_day(cur, bank_holidays):
            counted += 1
    return rec, cur


def extract_subject_and_wdtk_body(draft_text: str) -> tuple[str, str]:
    """Extract Subject line and body stripped of Dear.../Yours faithfully... for WDTK default_letter."""
    lines = draft_text.replace("\r\n", "\n").strip().splitlines()
    subject = ""
    body_lines: list[str] = []
    idx = 0
    if lines and lines[0].lower().startswith("subject:"):
        subject = lines[0].split(":", 1)[1].strip()
        idx = 1

    # Skip blank lines and salutation line (WhatDoTheyKnow adds "Dear <Authority>," automatically)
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

    body = "\n".join(body_lines).strip()
    return subject, body


def build_wdtk_prefill_url(
    wdtk_new_request_url: str,
    subject: str,
    body: str,
    tags: list[str],
) -> tuple[str, bool]:
    """Build an Alaveteli/WDTK pre-filled new-request URL; return (url, prefill_body_included)."""
    # Strip leading generic prefixes to keep WDTK request title crisp (Alaveteli recommends <=200 chars)
    clean_title = subject
    for prefix in (
        "Freedom of Information / EIR Request — ",
        "FOIA / EIR Request — ",
    ):
        if clean_title.startswith(prefix):
            clean_title = clean_title[len(prefix) :]
            break
    clean_title = clean_title[:180].strip()

    tag_str = " ".join(tags)
    params_full = urlencode({"title": clean_title, "default_letter": body, "tags": tag_str})
    full_url = f"{wdtk_new_request_url}?{params_full}"
    if len(full_url) <= WDTK_PREFILL_MAX_URL_LEN:
        return full_url, True
    # Fallback: prefill title + tags only if body would exceed safe GET URL ceiling
    params_short = urlencode({"title": clean_title, "tags": tag_str})
    return f"{wdtk_new_request_url}?{params_short}", False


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


def build_register(
    parsed_dir: Path = PARSED_DIR,
    wave1_dir: Path = WAVE1_DIR,
    wave2_dir: Path = WAVE2_DIR,
    wdtk_config_path: Path = CONFIG_WDTK_PATH,
    register_json_path: Path = REGISTER_JSON,
) -> dict[str, Any]:
    cfg = load_wdtk_config(wdtk_config_path)
    authorities = cfg["authorities"]
    bank_holidays = parse_bank_holidays(cfg)

    existing_by_code: dict[str, dict[str, Any]] = {}
    if register_json_path.is_file():
        old = json.loads(register_json_path.read_text(encoding="utf-8"))
        for item in old.get("requests", []):
            existing_by_code[item["lpa_code"]] = item

    wave_order = {
        "wave_1_overdue": 1,
        "wave_2a_full_quarantine": 2,
        "wave_2b_headline_quarantine": 3,
        "wave_2c_schedule2_omissions": 4,
    }

    requests: list[dict[str, Any]] = []
    for p in sorted(parsed_dir.glob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        code = doc["lpa_code"]
        name = doc["lpa_name"]
        wave = classify_wave(code, doc)
        if not wave:
            continue

        if wave == "wave_1_overdue":
            draft_file = wave1_dir / f"{code}_foi_draft.txt"
        else:
            draft_file = wave2_dir / f"{code}_clarification_foi.txt"

        if not draft_file.is_file():
            raise FileNotFoundError(f"Missing FOI draft for {code} ({name}): {draft_file}")

        auth = authorities.get(code)
        if not auth:
            raise KeyError(f"Missing verified WDTK authority record for {code} in {wdtk_config_path}")

        draft_text = draft_file.read_text(encoding="utf-8")
        subject, wdtk_body = extract_subject_and_wdtk_body(draft_text)
        spec = WAVE_SPECS[wave]
        tags = ["london_ifs_2025_26", "lcc_foi", spec["short_tag"], f"lpa:{code.lower()}"]
        prefill_url, body_prefilled = build_wdtk_prefill_url(
            auth["wdtk_new_request_url"], subject, wdtk_body, tags
        )

        docs = doc.get("source_documents") or []
        source_ifs_url = docs[0].get("url") if docs else None
        rc = doc.get("reconciliation_checks") or {}
        flags_count = len(rc.get("flags") or [])

        prev = existing_by_code.get(code, {})
        submitted_date = prev.get("submitted_date")
        rec_day_str = prev.get("receipt_working_day")
        due_day_str = prev.get("statutory_due_date")
        if submitted_date and not due_day_str:
            rec_d, due_d = statutory_due_date(dt.date.fromisoformat(submitted_date), bank_holidays)
            rec_day_str = rec_d.isoformat()
            due_day_str = due_d.isoformat()

        rel_draft = draft_file.relative_to(REPO_ROOT).as_posix()
        requests.append(
            {
                "lpa_code": code,
                "lpa_name": name,
                "wave": wave,
                "wave_label": spec["label"],
                "priority": spec["priority"],
                "compliance_status": doc.get("compliance_status"),
                "reconciliation_flag_count": flags_count,
                "source_ifs_url": source_ifs_url,
                "draft_path": rel_draft,
                "subject": subject,
                "wdtk_id": auth["wdtk_id"],
                "wdtk_name": auth["wdtk_name"],
                "wdtk_slug": auth["wdtk_slug"],
                "wdtk_body_url": auth["wdtk_body_url"],
                "wdtk_new_request_url": auth["wdtk_new_request_url"],
                "wdtk_prefill_url": prefill_url,
                "wdtk_prefill_url_length": len(prefill_url),
                "wdtk_body_prefilled": body_prefilled,
                "wdtk_tags": tags,
                "wdtk_webform_pushback_warning": bool(auth.get("wdtk_webform_pushback_warning")),
                "direct_foi_email": auth.get("direct_foi_email"),
                "direct_foi_portal": auth.get("direct_foi_portal"),
                "disclosure_log_url": auth.get("disclosure_log_url"),
                "status": prev.get("status", "ready_to_send"),
                "submitted_date": submitted_date,
                "receipt_working_day": rec_day_str,
                "statutory_due_date": due_day_str,
                "wdtk_request_url": prev.get("wdtk_request_url"),
                "council_ref": prev.get("council_ref"),
                "response_date": prev.get("response_date"),
                "notes": prev.get("notes", ""),
            }
        )

    requests.sort(key=lambda r: (wave_order[r["wave"]], r["lpa_name"]))
    counts_by_wave: dict[str, int] = {}
    counts_by_status: dict[str, int] = {}
    for r in requests:
        counts_by_wave[r["wave"]] = counts_by_wave.get(r["wave"], 0) + 1
        counts_by_status[r["status"]] = counts_by_status.get(r["status"], 0) + 1

    return {
        "campaign_name": "London 2025/26 IFS Enforcement & Reconciliation FOI Campaign",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "statutory_basis": [
            "Freedom of Information Act 2000 (s.8, s.10, s.11, s.12)",
            "Environmental Information Regulations 2004 (reg. 5, reg. 6, reg. 12(4)(b))",
            "Community Infrastructure Levy Regulations 2010 (as amended 2019), Regulation 121A & Schedule 2",
        ],
        "england_and_wales_bank_holidays_2027": cfg.get("england_and_wales_bank_holidays_2027", []),
        "total_requests": len(requests),
        "counts_by_wave": counts_by_wave,
        "counts_by_status": counts_by_status,
        "requests": requests,
    }


def write_register_files(
    payload: dict[str, Any],
    register_json_path: Path = REGISTER_JSON,
    register_csv_path: Path = REGISTER_CSV,
    dispatch_md_path: Path = DISPATCH_PACK_MD,
) -> None:
    register_json_path.parent.mkdir(parents=True, exist_ok=True)
    register_json_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    csv_fields = [
        "priority",
        "wave",
        "lpa_code",
        "lpa_name",
        "status",
        "submitted_date",
        "receipt_working_day",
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
    ]
    with register_csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=csv_fields)
        writer.writeheader()
        for row in payload["requests"]:
            writer.writerow({k: row.get(k, "") for k in csv_fields})

    # Generate human-readable DISPATCH_PACK.md
    bank_holidays = {dt.date.fromisoformat(d) for d in payload["england_and_wales_bank_holidays_2027"]}
    sample_rec, sample_due = statutory_due_date(dt.date(2027, 1, 2), bank_holidays)

    md: list[str] = [
        "# London 2025/26 IFS FOI / EIR Campaign — Dispatch Pack",
        "",
        f"> **Total targets:** {payload['total_requests']} London LPAs "
        f"(**{payload['counts_by_wave'].get('wave_1_overdue', 0)} Wave 1 Overdue** + "
        f"**{payload['counts_by_wave'].get('wave_2a_full_quarantine', 0)} Wave 2A Full-Quarantine** + "
        f"**{payload['counts_by_wave'].get('wave_2b_headline_quarantine', 0)} Wave 2B Headline-Quarantine** + "
        f"**{payload['counts_by_wave'].get('wave_2c_schedule2_omissions', 0)} Wave 2C Schedule 2 Omissions**).  ",
        "> **Primary channel:** [WhatDoTheyKnow.com](https://www.whatdotheyknow.com/) (public, permanent citable URLs, auto-tracked 20-working-day statutory deadlines).  ",
        f"> **Statutory 20-working-day clock:** Filing over the 2–3 Jan 2027 weekend or on Monday {sample_rec.isoformat()} gives receipt working day **{sample_rec.strftime('%A %d %B %Y')}** and statutory response deadline **{sample_due.strftime('%A %d %B %Y')}** (using live-verified GOV.UK 2027 England & Wales bank holidays).",
        "",
        "## Pre-Flight Legal & Operational Checklist",
        "",
        "1. **Real name required (FOIA 2000 s.8(1)(b)):** Sign in to WhatDoTheyKnow using your real name (or a real coordinator's name). Every 1-click **Pre-filled WDTK** link below automatically strips the local `Dear ...` and `Yours faithfully, [...]` placeholder lines so WhatDoTheyKnow wraps your request cleanly with its built-in authority salutation and your verified display name.",
        "2. **Campaign tags:** Every pre-filled link attaches space-separated Alaveteli tags (`london_ifs_2025_26 lcc_foi <wave> lpa:<code>`) so all 31 public requests can be filtered together on WhatDoTheyKnow.",
        "3. **Web-form pushback notice (Bexley & Hillingdon):** Both `E09000004` (Bexley) and `E09000017` (Hillingdon) carry WhatDoTheyKnow's official warning that requests sent via WDTK email are legally valid under FOIA s.8 — do **not** re-submit via a council web-form if pushed back; cite ICO guidance and escalate if refused.",
        "4. **Rate pacing:** Submit Wave 1 (11 overdue LPAs) first, followed by Wave 2A (3 full-quarantine LPAs), then Wave 2B/2C in batches of 5–8 per day so WhatDoTheyKnow anti-spam rate limits are not triggered.",
        "5. **Log every sent request immediately** so the tracker calculates your exact statutory deadline:",
        "   ```bash",
        "   python scripts/foi_campaign.py log --lpa E09000009 --date 2027-01-04 --wdtk-url https://www.whatdotheyknow.com/request/<slug>",
        "   python scripts/foi_campaign.py status",
        "   python scripts/foi_campaign.py check-deadlines",
        "   ```",
        "",
    ]

    for wave_key, spec in WAVE_SPECS.items():
        wave_rows = [r for r in payload["requests"] if r["wave"] == wave_key]
        if not wave_rows:
            continue
        md.append(f"## {spec['label']} ({len(wave_rows)} LPAs — {spec['priority']})")
        md.append("")
        md.append("| Priority | LPA | Status | Statutory Due | 1-Click WhatDoTheyKnow Launch | Draft File | Fallback / Notes |")
        md.append("| --- | --- | --- | --- | --- | --- | --- |")
        for r in wave_rows:
            due = r["statutory_due_date"] or "—"
            launch = f"[Pre-filled WDTK]({r['wdtk_prefill_url']})"
            if not r["wdtk_body_prefilled"]:
                launch += " *(title only — copy body from draft)*"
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
            fallback = "; ".join(notes_parts) or f"[WDTK Body]({r['wdtk_body_url']})"
            md.append(
                f"| {r['priority']} | **{r['lpa_name']}** (`{r['lpa_code']}`) | `{r['status']}` | {due} | {launch} | {draft_link} | {fallback} |"
            )
        md.append("")

    md.extend(
        [
            "## Overdue Chaser & Internal Review Template (Day 21+)",
            "",
            "Use this template on WhatDoTheyKnow if an authority fails to respond by its `statutory_due_date` (20 working days under FOIA s.10(1) / EIR reg. 5(2)):",
            "",
            "```text",
            "Dear Freedom of Information Officer,",
            "",
            "Please pass this on to the person who conducts Freedom of Information / Environmental Information Regulations reviews.",
            "",
            "I am writing to request an internal review of [Authority Name]'s handling of my FOI/EIR request '[Subject]' (submitted on [Date]).",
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

    dispatch_md_path.write_text("\n".join(md), encoding="utf-8")


def cmd_build(_args: argparse.Namespace) -> int:
    payload = build_register()
    write_register_files(payload)
    print(
        f"Built FOI campaign register ({payload['total_requests']} LPAs): "
        f"{REGISTER_JSON.relative_to(REPO_ROOT)}, "
        f"{REGISTER_CSV.relative_to(REPO_ROOT)}, "
        f"{DISPATCH_PACK_MD.relative_to(REPO_ROOT)}"
    )
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    payload = build_register()
    bank_holidays = {dt.date.fromisoformat(d) for d in payload["england_and_wales_bank_holidays_2027"]}
    target = next((r for r in payload["requests"] if r["lpa_code"].upper() == args.lpa.upper()), None)
    if not target:
        raise SystemExit(f"Unknown campaign LPA code: {args.lpa}")

    target["status"] = args.status
    if args.date:
        sub = dt.date.fromisoformat(args.date)
        rec, due = statutory_due_date(sub, bank_holidays)
        target["submitted_date"] = sub.isoformat()
        target["receipt_working_day"] = rec.isoformat()
        target["statutory_due_date"] = due.isoformat()
    if args.wdtk_url:
        target["wdtk_request_url"] = args.wdtk_url
    if args.ref:
        target["council_ref"] = args.ref
    if args.response_date:
        target["response_date"] = dt.date.fromisoformat(args.response_date).isoformat()
    if args.notes is not None:
        target["notes"] = args.notes

    counts_by_status: dict[str, int] = {}
    for r in payload["requests"]:
        counts_by_status[r["status"]] = counts_by_status.get(r["status"], 0) + 1
    payload["counts_by_status"] = counts_by_status

    write_register_files(payload)
    print(
        f"Logged {target['lpa_code']} ({target['lpa_name']}): status={target['status']} "
        f"submitted={target['submitted_date']} due={target['statutory_due_date']}"
    )
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    if not REGISTER_JSON.is_file():
        payload = build_register()
        write_register_files(payload)
    else:
        payload = json.loads(REGISTER_JSON.read_text(encoding="utf-8"))
    print(f"{payload['campaign_name']} — {payload['total_requests']} total LPAs")
    print("By wave:")
    for wave, cnt in payload["counts_by_wave"].items():
        print(f"  {wave:<30} {cnt}")
    print("By status:")
    for st, cnt in payload["counts_by_status"].items():
        print(f"  {st:<30} {cnt}")
    return 0


def cmd_check_deadlines(args: argparse.Namespace) -> int:
    if not REGISTER_JSON.is_file():
        raise SystemExit("Register not built yet. Run `python scripts/foi_campaign.py build` first.")
    payload = json.loads(REGISTER_JSON.read_text(encoding="utf-8"))
    as_of = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
    overdue: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    for r in payload["requests"]:
        due_str = r.get("statutory_due_date")
        if not due_str or r["status"] in ("response_received", "closed_ingested"):
            continue
        due = dt.date.fromisoformat(due_str)
        delta = (due - as_of).days
        if delta < 0:
            overdue.append(r)
        elif delta <= 5:
            upcoming.append(r)

    print(f"Deadline check as of {as_of.isoformat()}: {len(overdue)} overdue, {len(upcoming)} due within 5 days")
    for r in overdue:
        print(f"  OVERDUE  | {r['lpa_code']} {r['lpa_name']} | due {r['statutory_due_date']} | {r.get('wdtk_request_url') or ''}")
    for r in upcoming:
        print(f"  UPCOMING | {r['lpa_code']} {r['lpa_name']} | due {r['statutory_due_date']} | {r.get('wdtk_request_url') or ''}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage the London 2025/26 IFS FOI/EIR Campaign.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("build", help="Build campaign_register.json, campaign_register.csv, and DISPATCH_PACK.md")

    p_log = sub.add_parser("log", help="Record a submitted or updated FOI request")
    p_log.add_argument("--lpa", required=True, help="LPA code (e.g. E09000009 or MDC-OPDC)")
    p_log.add_argument("--status", default="sent", choices=VALID_STATUSES)
    p_log.add_argument("--date", help="Submission date YYYY-MM-DD (computes 20-working-day statutory due date)")
    p_log.add_argument("--wdtk-url", help="Public WhatDoTheyKnow request URL")
    p_log.add_argument("--ref", help="Council FOI reference number")
    p_log.add_argument("--response-date", help="Response received date YYYY-MM-DD")
    p_log.add_argument("--notes", help="Free-text notes")

    sub.add_parser("status", help="Show campaign summary counts")

    p_chk = sub.add_parser("check-deadlines", help="Check overdue and upcoming 20-working-day deadlines")
    p_chk.add_argument("--as-of", help="Reference date YYYY-MM-DD (defaults to today)")

    args = parser.parse_args()
    if args.command == "build":
        return cmd_build(args)
    if args.command == "log":
        return cmd_log(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "check-deadlines":
        return cmd_check_deadlines(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
