#!/usr/bin/env python3
"""Check index coverage counts and write a revision-stamped JSON artifact."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_LPAS_CSV = Path(__file__).resolve().parent.parent / "config" / "london_lpas.csv"
PUBLISHED_STATUSES = {"published_on_time", "published_late"}
ALLOWED_STATUSES = PUBLISHED_STATUSES | {"missing_2025_26", "legacy_transition"}
LEGACY_ONLY_CODES = {"MDC-LLDC"}
PRODUCTION_REGISTER_COUNT = 35


def _load_manifest_codes(lpas_csv: Path) -> set[str]:
    if not lpas_csv.exists():
        raise FileNotFoundError(f"Required LPA manifest not found: {lpas_csv}")
    seen: set[str] = set()
    duplicates: list[str] = []
    blank_rows: list[int] = []
    with lpas_csv.open(encoding="utf-8", newline="") as fh:
        for row_num, row in enumerate(csv.DictReader(fh), start=2):
            code = (row.get("lpa_code") or "").strip()
            if not code:
                blank_rows.append(row_num)
                continue
            if code in seen:
                duplicates.append(code)
            seen.add(code)
    if blank_rows:
        raise ValueError(f"Manifest {lpas_csv} has blank lpa_code on row(s): {blank_rows}")
    if duplicates:
        raise ValueError(f"Manifest {lpas_csv} has duplicate lpa_code(s): {sorted(set(duplicates))}")
    if not seen:
        raise ValueError(f"Manifest {lpas_csv} is empty.")
    if lpas_csv.resolve() == DEFAULT_LPAS_CSV.resolve() and len(seen) != PRODUCTION_REGISTER_COUNT:
        raise ValueError(
            f"Production manifest {lpas_csv} expected {PRODUCTION_REGISTER_COUNT} entries, got {len(seen)}."
        )
    return seen


def _is_valid_iso_timestamp(value: str | None) -> bool:
    if not value:
        return False
    try:
        dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False



def _unaudited_reviewed_pots(conn: sqlite3.Connection, codes: set[str]) -> list[str]:
    """Fail closed if a reviewed row lacks an exact release and a valid stream scope."""
    rows = conn.execute("SELECT p.pot_id, p.lpa_code FROM pots p JOIN lpas l ON l.lpa_code = p.lpa_code "
                        "WHERE l.needs_human_review = 1").fetchall()
    if not rows:
        return []
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    columns = {row[1] for row in conn.execute("PRAGMA table_info(lpas)")}
    if "audited_pot_releases" not in tables or "quarantined_funding_streams_json" not in columns:
        return [row["pot_id"] for row in rows]
    required = {"lpa_code", "pot_id", "funding_stream", "status", "amount_gbp", "source_url", "page_number", "verbatim_row_label"}
    if not required.issubset({row[1] for row in conn.execute("PRAGMA table_info(audited_pot_releases)")}) or not required.issubset({row[1] for row in conn.execute("PRAGMA table_info(pots)")}):
        return [row["pot_id"] for row in rows]
    valid: set[str] = set()
    for code in codes:
        scope_row = conn.execute("SELECT quarantined_funding_streams_json FROM lpas WHERE lpa_code = ?", (code,)).fetchone()
        try:
            streams = json.loads(scope_row[0] or "[]")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(streams, list) or not streams or not all(isinstance(x, str) and x for x in streams) or "ALL_FUNDING_STREAMS" in streams:
            continue
        matching = conn.execute(
            "SELECT p.pot_id, p.funding_stream FROM pots p JOIN audited_pot_releases r "
            "ON p.pot_id = r.pot_id AND p.lpa_code = r.lpa_code AND p.funding_stream = r.funding_stream "
            "AND p.status = r.status AND p.amount_gbp = r.amount_gbp AND p.source_url = r.source_url "
            "AND p.page_number = r.page_number AND p.verbatim_row_label = r.verbatim_row_label WHERE p.lpa_code = ?", (code,)
        )
        valid.update(row["pot_id"] for row in matching if row["funding_stream"] not in streams)
    return [row["pot_id"] for row in rows if row["pot_id"] not in valid]

def summarize(db: Path, lpas_csv: Path = DEFAULT_LPAS_CSV) -> dict[str, Any]:
    csv_codes = _load_manifest_codes(lpas_csv)

    db_uri = f"{db.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM meta")}
        register = conn.execute(
            "SELECT lpa_code,lpa_name,compliance_status,needs_human_review FROM lpas"
        ).fetchall()
        register_by_code = {r["lpa_code"]: r for r in register}
        statuses = {
            r["compliance_status"]: r["n"]
            for r in conn.execute("SELECT compliance_status,COUNT(*) n FROM lpas GROUP BY compliance_status")
        }
        pots = dict(conn.execute("SELECT lpa_code,COUNT(*) FROM pots GROUP BY lpa_code").fetchall())
        total_pots = conn.execute("SELECT COUNT(*) FROM pots").fetchone()[0]

        published_rows = [r for r in register if r["compliance_status"] in PUBLISHED_STATUSES]
        published_codes = {r["lpa_code"] for r in published_rows}
        quarantined_published = [r for r in published_rows if r["needs_human_review"]]
        non_published_flagged = [
            r for r in register if r["compliance_status"] not in PUBLISHED_STATUSES and r["needs_human_review"]
        ]
        eligible_published_codes = published_codes - {r["lpa_code"] for r in quarantined_published}
        missing = [r for r in register if r["compliance_status"] == "missing_2025_26"]
        unknown_statuses = sorted(set(statuses.keys()) - ALLOWED_STATUSES)
        legacy_codes_in_db = {
            r["lpa_code"] for r in register if r["compliance_status"] == "legacy_transition"
        }
        invalid_pot_owners = {
            code: count for code, count in pots.items() if count and code not in published_codes
        }
        unaudited_reviewed_pots = _unaudited_reviewed_pots(conn, {r["lpa_code"] for r in quarantined_published})
        built_at_utc = meta.get("built_at_utc")

        checks: dict[str, bool] = {
            "register_matches_lpas_csv": set(register_by_code.keys()) == csv_codes,
            "all_statuses_allowed": not unknown_statuses,
            "legacy_codes_match_expected": legacy_codes_in_db == LEGACY_ONLY_CODES,
            "statuses_cover_register": sum(statuses.values()) == len(register),
            "valid_database_built_at_utc": _is_valid_iso_timestamp(built_at_utc),
            "pot_count_matches_metadata": total_pots == int(meta.get("pot_count", -1)),
            "all_pots_owned_by_eligible_published": not invalid_pot_owners,
            "no_non_published_review_flags": not non_published_flagged,
            "quarantined_pots_are_audited": not unaudited_reviewed_pots,
            "missing_absent_from_pots_table": all(not pots.get(r["lpa_code"], 0) for r in missing),
        }

        if not all(checks.values()):
            raise ValueError(
                f"Coverage snapshot checks failed: {checks} "
                f"(unknown_statuses={unknown_statuses}, "
                f"legacy_codes_in_db={sorted(legacy_codes_in_db)}, "
                f"invalid_pot_owners={invalid_pot_owners}, unaudited_reviewed_pots={unaudited_reviewed_pots}, "
                f"non_published_flagged={[r['lpa_code'] for r in non_published_flagged]}, "
                f"database_built_at_utc={built_at_utc!r})"
            )

        raw_skipped_mcil = meta.get("skipped_mcil")
        skipped_mcil = int(raw_skipped_mcil) if raw_skipped_mcil is not None else None

        event_path = os.environ.get("GITHUB_EVENT_PATH")
        event = json.loads(Path(event_path).read_text(encoding="utf-8")) if event_path else {}
        head_sha = ((event.get("pull_request") or {}).get("head") or {}).get("sha")
        return {
            "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "workflow_event_sha": os.environ.get("GITHUB_SHA"),
            "pull_request_head_sha": head_sha,
            "database_built_at_utc": built_at_utc,
            "counts": {
                "coverage_register_entries": len(register),
                "published_authorities": len(published_codes),
                "published_on_time_authorities": statuses.get("published_on_time", 0),
                "published_late_authorities": statuses.get("published_late", 0),
                "published_but_quarantined": len(quarantined_published),
                "published_not_quarantined": len(eligible_published_codes),
                "missing_current_authorities": len(missing),
                "legacy_transition_entries": len(legacy_codes_in_db),
                "authorities_with_indexed_pots": len([c for c, n in pots.items() if n > 0]),
                "indexed_pot_rows": total_pots,
                "builder_reported_skipped_mcil": skipped_mcil,
            },
            "quarantined_authorities": [
                {"lpa_code": r["lpa_code"], "lpa_name": r["lpa_name"]} for r in quarantined_published
            ],
            "checks": checks,
            "scope_note": (
                "Manifest integrity (no blanks/duplicates), allowed statuses (including published_late), "
                "LLDC legacy classification, valid build timestamp, published pot ownership, and exact audited "
                "release evidence for reviewed authorities are checked. Search-path retrieval "
                "exclusion, source classifications, and Mayoral CIL pass-through labels are not independently verified here."
            ),
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--lpas-csv",
        type=Path,
        default=DEFAULT_LPAS_CSV,
        help="Path to config/london_lpas.csv for required register reconciliation",
    )
    args = parser.parse_args()
    snapshot = summarize(args.db, lpas_csv=args.lpas_csv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(snapshot, indent=2))


if __name__ == "__main__":
    main()
