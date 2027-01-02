#!/usr/bin/env python3
"""
FOI / EIR Campaign Manager for London IFS Tracker (Wave 1 overdue 2025/26 LPAs).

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
REGISTER_CSV = CAMPAIGN_DIR / "campaign_register.csv"
DISPATCH_PACK_MD = CAMPAIGN_DIR / "DISPATCH_PACK.md"

WDTK_ORIGIN = "https://www.whatdotheyknow.com"
WDTK_HOST = "www.whatdotheyknow.com"
WDTK_SLUG_RE = re.compile(r"^[a-z0-9_]+$")
WDTK_TAG_RE = re.compile(r"^[a-z0-9:_-]+$")
EMAIL_RE = re.compile(
    r"(?:mailto:|[A-Za-z0-9._%+-]+\s*(?:@|\(at\)|\[at\])\s*[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
MAX_WDTK_TITLE_LEN = 180
MAX_WDTK_SHORT_URL_LEN = 400
WDTK_PREFILL_MAX_URL_LEN = 6000

PUBLISHED_STATUSES = ("published_on_time", "published_late", "published_date_unknown")
RETIRED_WAVE1_CODES = ("E09000010", "E09000017", "E09000027", "E09000030", "E09000033")

PRESERVED_ARCHIVE_STATUSES = ("ico_complaint", "internal_review", "response_received", "closed_ingested")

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
    "wdtk_launch_url",
    "wdtk_request_url",
    "council_ref",
    "direct_foi_email",
    "direct_foi_portal",
    "wdtk_webform_pushback_warning",
    "draft_path",
    "response_date",
    "notes",
)


def load_wdtk_config(path: Path = CONFIG_WDTK_PATH) -> dict[str, Any]:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("schema_version") != 1:
        raise ValueError(f"Unsupported wdtk_authorities schema_version: {cfg.get('schema_version')!r}")
    return cfg


def parse_bank_holidays(cfg: dict[str, Any]) -> tuple[set[dt.date], set[int]]:
    holidays = {_parse_iso_date("uk_bank_holidays", d) for d in cfg.get("uk_bank_holidays", [])}
    years = {int(y) for y in cfg.get("covered_bank_holiday_years", [])}
    if not years:
        raise ValueError("covered_bank_holiday_years must not be empty")
    return holidays, years


def _parse_iso_date(label: str, value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO date for {label}: {value!r} (expected YYYY-MM-DD)") from exc


def _validate_https_url(label: str, url: str, *, allowed_host: str | None = None) -> str:
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Invalid {label} URL (must be https://): {url!r}")
    if allowed_host and parsed.netloc != allowed_host:
        raise ValueError(f"Invalid {label} host (expected {allowed_host}): {url!r}")
    if any(ch in cleaned for ch in (" ", "\t", "\r", "\n", "(", ")", "[", "]")):
        raise ValueError(f"Unsafe characters in {label} URL: {url!r}")
    return cleaned


def _md_cell(value: str) -> str:
    """Escape characters that could break or inject links into a GFM Markdown table cell."""
    cleaned = value.replace("\r", " ").replace("\n", " ").strip()
    for ch in ("\\", "|", "`", "[", "]"):
        cleaned = cleaned.replace(ch, f"\\{ch}")
    return cleaned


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


def validate_wdtk_tags(tags: list[str]) -> list[str]:
    if not tags:
        raise ValueError("WDTK tags must not be empty")
    for tag in tags:
        if not isinstance(tag, str) or not WDTK_TAG_RE.fullmatch(tag):
            raise ValueError(f"Invalid WhatDoTheyKnow tag: {tag!r}")
    return tags


def build_wdtk_url(
    wdtk_slug: str,
    subject: str,
    tags: list[str],
    body: str | None = None,
) -> str:
    """Build a host-validated Alaveteli/WhatDoTheyKnow new-request URL."""
    slug = validate_wdtk_slug(wdtk_slug)
    valid_tags = validate_wdtk_tags(tags)
    base_url = _validate_https_url("wdtk_base", f"{WDTK_ORIGIN}/new/{slug}", allowed_host=WDTK_HOST)

    title = clean_wdtk_title(subject)
    params: dict[str, str] = {"title": title, "tags": " ".join(valid_tags)}
    if body is not None:
        params["default_letter"] = body
    url = f"{base_url}?{urlencode(params)}"
    if body is None and len(url) >= MAX_WDTK_SHORT_URL_LEN:
        raise ValueError(
            f"Short WDTK launch URL for {slug} must be < {MAX_WDTK_SHORT_URL_LEN} chars ({len(url)}); shorten title."
        )
    if body is not None and len(url) > WDTK_PREFILL_MAX_URL_LEN:
        raise ValueError(
            f"Prefill URL for {slug} exceeds {WDTK_PREFILL_MAX_URL_LEN} chars ({len(url)}); shorten draft."
        )
    return url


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
        return {row["lpa_code"].strip(): row for row in reader if (row.get("lpa_code") or "").strip()}


def _compute_deadline_fields(
    submitted_date: str,
    received_date: str,
    bank_holidays: set[dt.date],
    covered_years: set[int],
    *,
    context: str = "",
) -> tuple[str, str, str]:
    """Return (deadline_basis, first_working_day, statutory_due_date) preferring actual receipt date."""
    prefix = f"{context} " if context else ""
    sub_d = _parse_iso_date(f"{prefix}submitted_date", submitted_date) if submitted_date else None
    rec_d = _parse_iso_date(f"{prefix}received_date", received_date) if received_date else None
    if sub_d and rec_d and rec_d < sub_d:
        raise ValueError(
            f"{prefix}received_date ({received_date}) cannot be earlier than submitted_date ({submitted_date})"
        )
    if rec_d:
        first_d, due_d = statutory_due_date(rec_d, bank_holidays, covered_years)
        return "confirmed_from_receipt", first_d.isoformat(), due_d.isoformat()
    if sub_d:
        first_d, due_d = statutory_due_date(sub_d, bank_holidays, covered_years)
        return "indicative_from_submission", first_d.isoformat(), due_d.isoformat()
    return "", "", ""


def _build_row(
    code: str,
    name: str,
    auth: dict[str, Any],
    prev: dict[str, str],
    bank_holidays: set[dt.date],
    covered_years: set[int],
    *,
    archived: bool,
    status: str,
    draft_path: str = "",
    subject: str = "",
    wdtk_launch_url: str = "",
    wdtk_prefill_url: str = "",
    wdtk_body: str = "",
) -> dict[str, Any]:
    slug = validate_wdtk_slug(auth["wdtk_slug"])
    portal = auth.get("direct_foi_portal") or ""
    if portal:
        portal = _validate_https_url(f"{code} direct_foi_portal", portal)
    req_url = (prev.get("wdtk_request_url") or "").strip()
    if req_url:
        req_url = _validate_https_url(f"{code} wdtk_request_url", req_url, allowed_host=WDTK_HOST)
    submitted_date = (prev.get("submitted_date") or "").strip()
    received_date = (prev.get("received_date") or "").strip()
    response_date = (prev.get("response_date") or "").strip()
    if response_date:
        _parse_iso_date(f"{code} response_date", response_date)
    deadline_basis, first_day_str, due_day_str = _compute_deadline_fields(
        submitted_date, received_date, bank_holidays, covered_years, context=code
    )
    return {
        "priority": "P0",
        "wave": "wave_1_overdue",
        "lpa_code": code,
        "lpa_name": name,
        "status": status,
        "submitted_date": submitted_date,
        "received_date": received_date,
        "deadline_basis": deadline_basis,
        "first_working_day": first_day_str,
        "statutory_due_date": due_day_str,
        "wdtk_slug": slug,
        "wdtk_launch_url": wdtk_launch_url,
        "wdtk_prefill_url": wdtk_prefill_url,
        "wdtk_body": wdtk_body,
        "wdtk_request_url": req_url,
        "council_ref": (prev.get("council_ref") or "").strip(),
        "direct_foi_email": auth.get("direct_foi_email") or "",
        "direct_foi_portal": portal,
        "wdtk_webform_pushback_warning": bool(auth.get("wdtk_webform_pushback_warning")),
        "draft_path": draft_path,
        "response_date": response_date,
        "notes": (prev.get("notes") or "").strip(),
        "subject": subject,
        "archived": archived,
    }


def build_campaign_rows(
    parsed_dir: Path = PARSED_DIR,
    wave1_dir: Path = WAVE1_DIR,
    wdtk_config_path: Path = CONFIG_WDTK_PATH,
    register_csv_path: Path = REGISTER_CSV,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Build active Wave 1 campaign rows plus validated archived rows so FOI/ICO records are never lost."""
    cfg = load_wdtk_config(wdtk_config_path)
    authorities = cfg["authorities"]
    bank_holidays, covered_years = parse_bank_holidays(cfg)
    existing_by_code = _load_existing_csv(register_csv_path)

    parsed_by_code = {
        (doc := json.loads(p.read_text(encoding="utf-8")))["lpa_code"]: doc
        for p in sorted(parsed_dir.glob("*.json"))
    }

    active_codes: set[str] = set()
    rows: list[dict[str, Any]] = []
    for code, doc in sorted(parsed_by_code.items()):
        if doc.get("compliance_status") != "missing_2025_26":
            continue
        active_codes.add(code)
        draft_file = wave1_dir / f"{code}_foi_draft.txt"
        if not draft_file.is_file():
            raise FileNotFoundError(f"Missing Wave 1 FOI draft for {code} ({doc['lpa_name']}): {draft_file}")
        auth = authorities.get(code)
        if not auth:
            raise KeyError(f"Missing verified WDTK authority record for {code} in {wdtk_config_path}")

        subject, wdtk_body = extract_subject_and_wdtk_body(draft_file.read_text(encoding="utf-8"))
        tags = ["london_ifs_2025_26", "lcc_foi", "wave1", f"lpa:{code.lower()}"]
        prev = existing_by_code.get(code, {})
        rows.append(
            _build_row(
                code, doc["lpa_name"], auth, prev, bank_holidays, covered_years,
                archived=False,
                status=(prev.get("status") or "ready_to_send").strip(),
                draft_path=draft_file.relative_to(REPO_ROOT).as_posix(),
                subject=subject,
                wdtk_launch_url=build_wdtk_url(auth["wdtk_slug"], subject, tags, body=None),
                wdtk_prefill_url=build_wdtk_url(auth["wdtk_slug"], subject, tags, body=wdtk_body),
                wdtk_body=wdtk_body,
            )
        )

    for code, prev in sorted(existing_by_code.items()):
        if code in active_codes:
            continue
        if code not in parsed_by_code or code not in authorities:
            raise ValueError(f"Unknown LPA code {code!r} in {register_csv_path}; refusing to archive forged row.")
        prev_status = (prev.get("status") or "ready_to_send").strip()
        if prev_status not in VALID_STATUSES:
            raise ValueError(f"Invalid status {prev_status!r} for {code} in {register_csv_path}")
        has_history = prev_status != "ready_to_send" or any(
            (prev.get(k) or "").strip()
            for k in ("submitted_date", "received_date", "wdtk_request_url", "council_ref", "response_date", "notes")
        )
        if not has_history:
            continue
        archived_status = prev_status if prev_status in PRESERVED_ARCHIVE_STATUSES else "closed_ingested"
        rows.append(
            _build_row(
                code, parsed_by_code[code]["lpa_name"], authorities[code], prev,
                bank_holidays, covered_years, archived=True, status=archived_status,
            )
        )

    retired_published: list[dict[str, Any]] = []
    for code in RETIRED_WAVE1_CODES:
        doc = parsed_by_code.get(code)
        if not doc:
            raise ValueError(f"Retired LPA code {code} missing from {parsed_dir}")
        docs = doc.get("source_documents") or []
        src_url = docs[0].get("url") if docs else ""
        if not src_url:
            raise ValueError(f"Retired LPA {code} has no source_documents[0].url in {parsed_dir}")
        retired_published.append(
            {
                "lpa_code": code,
                "lpa_name": doc.get("lpa_name", code),
                "compliance_status": doc.get("compliance_status"),
                "source_url": _validate_https_url(f"{code} source_url", src_url),
            }
        )

    rows.sort(key=lambda r: (1 if r["archived"] else 0, r["lpa_name"]))
    return rows, retired_published, cfg


def write_campaign_files(
    rows: list[dict[str, Any]],
    retired_published: list[dict[str, Any]],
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
    active_rows = [r for r in rows if not r.get("archived")]
    archived_escalations = [
        r for r in rows if r.get("archived") and r["status"] in ("ico_complaint", "internal_review")
    ]

    md: list[str] = [
        "# London 2025/26 IFS FOI / EIR Campaign — Wave 1 Dispatch Pack",
        "",
        f"> **Active Wave 1 targets:** {len(active_rows)} overdue 2025/26 LPAs (`missing_2025_26`). Registry covers all 34 active LPAs in `config/london_lpas.csv` (`MDC-LLDC` is `legacy_transition`).  ",
        f"> **Worked clock example (FOIA s.10(1)/s.10(6), EIR reg. 5(2)):** UK-wide bank holidays (including Scotland's Mon 4 Jan 2027) are non-working days; Day 0 is authority receipt. Received **2–4 Jan 2027** → Day 1 **{sat_day1.strftime('%a %d %b %Y')}**, due **{sat_due.strftime('%a %d %b %Y')}**; received **5 Jan 2027** → Day 1 **{tue_day1.strftime('%a %d %b %Y')}**, due **{tue_due.strftime('%a %d %b %Y')}**. Verify live holidays at [gov.uk/bank-holidays](https://www.gov.uk/bank-holidays) and log `--received-date` on acknowledgement.",
        "",
        "## Operational Checklist",
        "",
        "1. **Real name & public permanence (FOIA s.8(1)(b)):** WhatDoTheyKnow publishes your name and correspondence permanently. Use `python scripts/foi_campaign.py prefill --lpa <CODE>` for the full `default_letter` URL or stripped body text.",
        "2. **Compact launch links (< 400 chars):** Links carry Alaveteli tags (`london_ifs_2025_26 lcc_foi wave1 lpa:<code>`) and titles <= 180 chars.",
        "3. **Web-form pushback (Bexley & Hillingdon):** Both are flagged in `config/wdtk_authorities.json` with verbatim WDTK excerpts; WDTK email requests remain valid under FOIA s.8.",
        "4. **Pacing & privacy:** Send 5–8/day; never log personal emails/PII in `--notes` or `--ref` (`campaign_register.csv` is public).",
        "   ```bash",
        "   python scripts/foi_campaign.py log --lpa E09000009 --date 2027-01-04 --received-date 2027-01-04 --wdtk-url https://www.whatdotheyknow.com/request/<slug>",
        "   python scripts/foi_campaign.py check-deadlines --as-of 2027-02-02",
        "   ```",
        "",
        f"## Wave 1 — Overdue 2025/26 IFS ({len(active_rows)} LPAs — P0)",
        "",
        "| Priority | LPA | Status | Statutory Due | WhatDoTheyKnow Launch | Draft File | Fallback / Notes |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]

    for r in active_rows:
        due = _md_cell(r["statutory_due_date"] or "—")
        launch = f"[Open on WDTK]({r['wdtk_launch_url']})"
        draft_link = f"`{_md_cell(r['draft_path'])}`"
        notes_parts: list[str] = []
        if r["wdtk_webform_pushback_warning"]:
            notes_parts.append("WDTK web-form pushback note")
        if r["direct_foi_email"]:
            notes_parts.append(f"`{_md_cell(r['direct_foi_email'])}`")
        elif r["direct_foi_portal"]:
            notes_parts.append(f"[Portal]({r['direct_foi_portal']})")
        if r["wdtk_request_url"]:
            notes_parts.append(f"[Live Request]({r['wdtk_request_url']})")
        fallback = "; ".join(notes_parts) or f"[WDTK Body]({WDTK_ORIGIN}/body/{r['wdtk_slug']})"
        md.append(
            f"| {_md_cell(r['priority'])} | **{_md_cell(r['lpa_name'])}** (`{_md_cell(r['lpa_code'])}`) | "
            f"`{_md_cell(r['status'])}` | {due} | {launch} | {draft_link} | {fallback} |"
        )

    if archived_escalations:
        md.extend(
            [
                "",
                "## Open Escalations (Archived Post-Publication)",
                "",
                "| LPA | Status | Statutory Due | Live WDTK Request |",
                "| --- | --- | --- | --- |",
            ]
        )
        for r in archived_escalations:
            req_link = f"[Live Request]({r['wdtk_request_url']})" if r["wdtk_request_url"] else "—"
            md.append(
                f"| **{_md_cell(r['lpa_name'])}** (`{_md_cell(r['lpa_code'])}`) | "
                f"`{_md_cell(r['status'])}` | {_md_cell(r['statutory_due_date'] or '—')} | {req_link} |"
            )

    if retired_published:
        md.extend(
            [
                "",
                "## Retired Wave 1 Overdue Drafts (2025/26 IFS Already Published)",
                "",
                f"The following {len(retired_published)} legacy overdue drafts were retired from `data/foi_drafts/` because each authority's 2025/26 IFS is already recorded in `parsed/*.json`:",
                "",
                "| LPA | Compliance Status in `parsed/*.json` | Published 2025/26 Source URL |",
                "| --- | --- | --- |",
            ]
        )
        for item in retired_published:
            md.append(
                f"| **{_md_cell(item['lpa_name'])}** (`{_md_cell(item['lpa_code'])}`) | "
                f"`{_md_cell(str(item['compliance_status']))}` | {item['source_url']} |"
            )

    md.extend(
        [
            "",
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
            "Please provide the requested information without further delay and confirm when the overdue 2025/26 Infrastructure Funding Statement will be published. If a response is not received within 10 working days, I will refer the delay to the Information Commissioner's Office (ICO).",
            "",
            "Yours faithfully,",
            "[Applicant Name]",
            "```",
            "",
        ]
    )

    _atomic_write_text(dispatch_md_path, "\n".join(md))


def cmd_build(_args: argparse.Namespace) -> int:
    rows, retired, cfg = build_campaign_rows()
    write_campaign_files(rows, retired, cfg)
    print(
        f"Built FOI campaign register ({len(rows)} LPAs): "
        f"{REGISTER_CSV.relative_to(REPO_ROOT)}, {DISPATCH_PACK_MD.relative_to(REPO_ROOT)}"
    )
    return 0


def cmd_prefill(args: argparse.Namespace) -> int:
    rows, _retired, _cfg = build_campaign_rows()
    target = next((r for r in rows if not r.get("archived") and r["lpa_code"].upper() == args.lpa.upper()), None)
    if not target:
        raise SystemExit(f"Unknown active campaign LPA code: {args.lpa}")
    print(f"LPA: {target['lpa_code']} ({target['lpa_name']}) [{target['wave']}]")
    print(f"Title: {clean_wdtk_title(target['subject'])}")
    print(f"Short Launch URL ({len(target['wdtk_launch_url'])} chars): {target['wdtk_launch_url']}")
    print(f"Full Prefill URL ({len(target['wdtk_prefill_url'])} chars): {target['wdtk_prefill_url']}")
    print("\n--- WDTK Body (stripped of salutation/sign-off) ---")
    print(target["wdtk_body"])
    return 0


def _reject_email_pii(field_name: str, value: str | None) -> None:
    if value and EMAIL_RE.search(value):
        raise SystemExit(
            f"Refusing to store an email address in public campaign field {field_name}; remove PII and retry."
        )


def cmd_log(args: argparse.Namespace) -> int:
    _reject_email_pii("--notes", args.notes)
    _reject_email_pii("--ref", args.ref)
    rows, retired, cfg = build_campaign_rows()
    bank_holidays, covered_years = parse_bank_holidays(cfg)
    target = next((r for r in rows if r["lpa_code"].upper() == args.lpa.upper()), None)
    if not target:
        raise SystemExit(f"Unknown campaign LPA code: {args.lpa}")

    today_utc = dt.datetime.now(dt.timezone.utc).date()
    try:
        if args.date:
            sub_date = _parse_iso_date("--date", args.date)
            if sub_date > today_utc:
                raise ValueError(
                    f"Refusing future --date {sub_date.isoformat()} (UTC today is {today_utc.isoformat()})."
                )
            target["submitted_date"] = sub_date.isoformat()
        if args.received_date:
            rec_date = _parse_iso_date("--received-date", args.received_date)
            if rec_date > today_utc:
                raise ValueError(
                    f"Refusing future --received-date {rec_date.isoformat()} (UTC today is {today_utc.isoformat()})."
                )
            target["received_date"] = rec_date.isoformat()
        if args.response_date:
            resp_date = _parse_iso_date("--response-date", args.response_date)
            target["response_date"] = resp_date.isoformat()
        if args.wdtk_url:
            target["wdtk_request_url"] = _validate_https_url(
                "--wdtk-url", args.wdtk_url, allowed_host=WDTK_HOST
            )

        basis, first_d, due_d = _compute_deadline_fields(
            target["submitted_date"], target["received_date"], bank_holidays, covered_years
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    target["status"] = args.status
    target["deadline_basis"] = basis
    target["first_working_day"] = first_d
    target["statutory_due_date"] = due_d
    if args.ref:
        target["council_ref"] = args.ref.strip()
    if args.notes is not None:
        target["notes"] = args.notes.strip()

    write_campaign_files(rows, retired, cfg)
    print(
        f"Logged {target['lpa_code']} ({target['lpa_name']}): status={target['status']} "
        f"submitted={target['submitted_date']} received={target['received_date']} "
        f"due={target['statutory_due_date']} ({target['deadline_basis']})"
    )
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    rows, _retired, _cfg = build_campaign_rows()
    print(f"London 2025/26 IFS FOI Campaign — {len(rows)} tracked LPAs")
    print("By status:")
    for st in sorted({r["status"] for r in rows}):
        cnt = sum(1 for r in rows if r["status"] == st)
        print(f"  {st:<30} {cnt}")
    return 0


def find_deadlines(
    rows: list[dict[str, Any]], as_of: dt.date
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    overdue: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    for r in rows:
        due_str = r.get("statutory_due_date")
        if not due_str or r["status"] in ("response_received", "closed_ingested"):
            continue
        due = _parse_iso_date(f"{r['lpa_code']} statutory_due_date", due_str)
        delta = (due - as_of).days
        if delta < 0:
            overdue.append(r)
        elif delta <= 5:
            upcoming.append(r)
    return overdue, upcoming


def cmd_check_deadlines(args: argparse.Namespace) -> int:
    rows, _retired, _cfg = build_campaign_rows()
    try:
        as_of = (
            _parse_iso_date("--as-of", args.as_of)
            if args.as_of
            else dt.datetime.now(dt.timezone.utc).date()
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    overdue, upcoming = find_deadlines(rows, as_of)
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
    p_pre.add_argument("--lpa", required=True, help="LPA code (e.g. E09000009)")

    p_log = sub.add_parser("log", help="Record a submitted or updated FOI request")
    p_log.add_argument("--lpa", required=True, help="LPA code (e.g. E09000009)")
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
