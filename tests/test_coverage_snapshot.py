"""Unit tests for scripts/coverage_snapshot.py validation invariants."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from scripts.coverage_snapshot import summarize


def _init_db(db_path: Path, lpas: list[tuple[str, str, str, int]], pots: list[str]) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE lpas (lpa_code TEXT PRIMARY KEY, lpa_name TEXT, compliance_status TEXT, needs_human_review INTEGER)"
    )
    conn.execute("CREATE TABLE pots (pot_id TEXT PRIMARY KEY, lpa_code TEXT)")
    conn.execute("INSERT INTO meta VALUES ('built_at_utc', '2027-01-01T00:00:00Z')")
    conn.execute("INSERT INTO meta VALUES ('pot_count', ?)", (str(len(pots)),))
    conn.execute("INSERT INTO meta VALUES ('skipped_mcil', '0')")
    conn.executemany("INSERT INTO lpas VALUES (?, ?, ?, ?)", lpas)
    conn.executemany("INSERT INTO pots VALUES (?, ?)", [(f"P-{i}", code) for i, code in enumerate(pots)])
    conn.commit()
    conn.close()


def test_valid_snapshot_and_csv_reconciliation(tmp_path: Path) -> None:
    db = tmp_path / "ok.db"
    lpas_csv = tmp_path / "lpas.csv"
    lpas_csv.write_text(
        "lpa_code,lpa_name\nE09000028,Southwark\nE09000008,Croydon\nE09000009,Ealing\nMDC-LLDC,LLDC\n",
        encoding="utf-8",
    )
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("E09000008", "Croydon", "published_on_time", 1),
            ("E09000009", "Ealing", "missing_2025_26", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 0),
        ],
        ["E09000028", "E09000028"],
    )
    snap = summarize(db, lpas_csv=lpas_csv)
    assert snap["checks"]["all_pots_owned_by_eligible_published"] is True
    assert snap["checks"]["register_matches_lpas_csv"] is True
    assert snap["counts"]["published_but_quarantined"] == 1
    assert snap["counts"]["published_not_quarantined"] == 1
    assert snap["counts"]["indexed_transport_pots"] == 2


def test_rejects_pot_owned_by_legacy_lldc(tmp_path: Path) -> None:
    db = tmp_path / "legacy_pot.db"
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 0),
        ],
        ["MDC-LLDC"],
    )
    with pytest.raises(ValueError, match="all_pots_owned_by_eligible_published"):
        summarize(db)


def test_rejects_pot_owned_by_unknown_code(tmp_path: Path) -> None:
    db = tmp_path / "unknown_pot.db"
    _init_db(db, [("E09000028", "Southwark", "published_on_time", 0)], ["UNKNOWN-999"])
    with pytest.raises(ValueError, match="all_pots_owned_by_eligible_published"):
        summarize(db)


def test_rejects_review_flag_on_non_published_entry(tmp_path: Path) -> None:
    db = tmp_path / "bad_flag.db"
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 1),
        ],
        ["E09000028"],
    )
    with pytest.raises(ValueError, match="no_non_published_review_flags"):
        summarize(db)
