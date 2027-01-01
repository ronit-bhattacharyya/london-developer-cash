#!/usr/bin/env python3
"""Check index coverage counts and write a revision-stamped JSON artifact."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

DEFAULT_LPAS_CSV = Path(__file__).resolve().parent.parent / "config" / "london_lpas.csv"
ALLOWED_STATUSES = {"published_on_time", "missing_2025_26", "legacy_transition"}
LEGACY_ONLY_CODES = {"MDC-LLDC"}


def summarize(db: Path, lpas_csv: Path = DEFAULT_LPAS_CSV) -> dict[str, Any]:
    if not lpas_csv.exists():
        raise FileNotFoundError(f"Required LPA manifest not found: {lpas_csv}")

    with lpas_csv.open(encoding="utf-8", newline="") as fh:
        csv_code_rows = [row["lpa_code"].strip() for row in csv.DictReader(fh) if row.get("lpa_code", "").strip()]
    csv_codes = set(csv_code_rows)
    duplicate_manifest_codes = sorted(code for code, count in Counter(csv_code_rows).items() if count > 1)

    conn = sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM meta")}
        register = conn.execute(
            "SELECT lpa_code,lpa_name,compliance_status,needs_human_review FROM lpas"
        ).fetchall()
        register_codes = [r["lpa_code"] for r in register]
        duplicate_register_codes = sorted(code for code, count in Counter(register_codes).items() if count > 1)
        register_by_code = {r["lpa_code"]: r for r in register}
        statuses = {
            r["compliance_status"]: r["n"]
            for r in conn.execute("SELECT compliance_status,COUNT(*) n FROM lpas GROUP BY compliance_status")
        }
        pots = dict(conn.execute("SELECT lpa_code,COUNT(*) FROM pots GROUP BY lpa_code").fetchall())
        total_pots = conn.execute("SELECT COUNT(*) FROM pots").fetchone()[0]

        published_codes = {
            r["lpa_code"] for r in register if r["compliance_status"] == "published_on_time"
        }
        quarantined_published = [
            r for r in register if r["compliance_status"] == "published_on_time" and r["needs_human_review"]
        ]
        non_published_flagged = [
            r for r in register if r["compliance_status"] != "published_on_time" and r["needs_human_review"]
        ]
        eligible_published_codes = published_codes - {r["lpa_code"] for r in quarantined_published}
        missing = [r for r in register if r["compliance_status"] == "missing_2025_26"]
        unknown_statuses = sorted(set(statuses.keys()) - ALLOWED_STATUSES)
        misclassified_legacy = [
            code for code in LEGACY_ONLY_CODES
            if code in register_by_code and register_by_code[code]["compliance_status"] != "legacy_transition"
        ]
        invalid_pot_owners = {
            code: count for code, count in pots.items() if count and code not in eligible_published_codes
        }

        checks: dict[str, bool] = {
            "manifest_authority_codes_unique": not duplicate_manifest_codes,
            "register_authority_codes_unique": not duplicate_register_codes,
            "register_matches_lpas_csv": set(register_by_code.keys()) == csv_codes,
            "all_statuses_allowed": not unknown_statuses,
            "legacy_codes_classified_legacy": not misclassified_legacy,
            "statuses_cover_register": sum(statuses.values()) == len(register),
            "pot_count_matches_metadata": total_pots == int(meta.get("pot_count", -1)),
            "all_pots_owned_by_eligible_published": not invalid_pot_owners,
            "no_non_published_review_flags": not non_published_flagged,
            "quarantined_absent_from_index": all(not pots.get(r["lpa_code"], 0) for r in quarantined_published),
            "missing_absent_from_index": all(not pots.get(r["lpa_code"], 0) for r in missing),
        }

        if not all(checks.values()):
            raise ValueError(
                f"Coverage snapshot checks failed: {checks} "
                f"(unknown_statuses={unknown_statuses}, "
                f"duplicate_manifest_codes={duplicate_manifest_codes}, "
                f"duplicate_register_codes={duplicate_register_codes}, "
                f"misclassified_legacy={misclassified_legacy}, "
                f"invalid_pot_owners={invalid_pot_owners}, "
                f"non_published_flagged={[r['lpa_code'] for r in non_published_flagged]})"
            )

        raw_skipped_mcil = meta.get("skipped_mcil")
        skipped_mcil = int(raw_skipped_mcil) if raw_skipped_mcil is not None else None

        event_path = os.environ.get("GITHUB_EVENT_PATH")
        event = json.loads(Path(event_path).read_text(encoding="utf-8")) if event_path else {}
        head_sha = ((event.get("pull_request") or {}).get("head") or {}).get("sha")
        return {
            "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "checked_out_sha": os.environ.get("GITHUB_SHA"),
            "pull_request_head_sha": head_sha,
            "database_built_at_utc": meta.get("built_at_utc"),
            "counts": {
                "coverage_register_entries": len(register),
                "published_authorities": len(published_codes),
                "published_but_quarantined": len(quarantined_published),
                "published_not_quarantined": len(eligible_published_codes),
                "missing_current_authorities": len(missing),
                "legacy_transition_entries": statuses.get("legacy_transition", 0),
                "authorities_with_indexed_pots": len([c for c, n in pots.items() if n > 0]),
                "indexed_transport_pots": total_pots,
                "matching_mcil_rows_skipped": skipped_mcil,
            },
            "quarantined_authorities": [
                {"lpa_code": r["lpa_code"], "lpa_name": r["lpa_name"]} for r in quarantined_published
            ],
            "checks": checks,
            "scope_note": (
                "Manifest reconciliation, allowed statuses, LLDC legacy classification, "
                "pot ownership against eligible published non-quarantined entries, and "
                "quarantine exclusion are checked; source classifications and every "
                "Mayoral CIL pass-through label are not independently verified."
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
