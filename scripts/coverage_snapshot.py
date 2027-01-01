#!/usr/bin/env python3
"""Check index coverage counts and write a revision-stamped JSON artifact."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
from pathlib import Path
from typing import Any


def summarize(db: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM meta")}
        register = conn.execute("SELECT lpa_code,lpa_name,compliance_status,needs_human_review FROM lpas").fetchall()
        statuses = {r["compliance_status"]: r["n"] for r in conn.execute("SELECT compliance_status,COUNT(*) n FROM lpas GROUP BY compliance_status")}
        pots = dict(conn.execute("SELECT lpa_code,COUNT(*) FROM pots GROUP BY lpa_code").fetchall())
        total_pots = conn.execute("SELECT COUNT(*) FROM pots").fetchone()[0]
        quarantined = [r for r in register if r["needs_human_review"]]
        missing = [r for r in register if r["compliance_status"] == "missing_2025_26"]
        checks = {
            "statuses_cover_register": sum(statuses.values()) == len(register),
            "pot_count_matches_metadata": total_pots == int(meta.get("pot_count", -1)),
            "quarantined_absent_from_index": all(not pots.get(r["lpa_code"], 0) for r in quarantined),
            "missing_absent_from_index": all(not pots.get(r["lpa_code"], 0) for r in missing),
        }
        if not all(checks.values()):
            raise ValueError(f"Coverage snapshot checks failed: {checks}")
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
                "published_authorities": statuses.get("published_on_time", 0),
                "published_but_quarantined": len(quarantined),
                "published_not_quarantined": statuses.get("published_on_time", 0) - len(quarantined),
                "missing_current_authorities": len(missing),
                "legacy_transition_entries": statuses.get("legacy_transition", 0),
                "authorities_with_indexed_pots": len(pots),
                "indexed_transport_pots": total_pots,
                "matching_mcil_rows_skipped": int(meta.get("skipped_mcil", 0)),
            },
            "quarantined_authorities": [{"lpa_code": r["lpa_code"], "lpa_name": r["lpa_name"]} for r in quarantined],
            "checks": checks,
            "scope_note": "Counts and quarantine exclusion are checked; source classifications and every Mayoral CIL pass-through label are not independently verified.",
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    snapshot = summarize(args.db)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(snapshot, indent=2))


if __name__ == "__main__":
    main()
