"""Unit tests for scripts/coverage_snapshot.py validation invariants."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from scripts.coverage_snapshot import summarize


def _write_csv(path: Path, codes: list[str]) -> Path:
    rows = ["lpa_code,lpa_name", *[f"{c},{c}" for c in codes]]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _init_db(
    db_path: Path,
    lpas: list[tuple[str, str, str, int]],
    pots: list[str],
    skipped_mcil: str | None = "0",
    allow_duplicate_lpas: bool = False,
) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    lpa_code_column = "TEXT" if allow_duplicate_lpas else "TEXT PRIMARY KEY"
    conn.execute(
        f"CREATE TABLE lpas (lpa_code {lpa_code_column}, lpa_name TEXT, compliance_status TEXT, needs_human_review INTEGER)"
    )
    conn.execute("CREATE TABLE pots (pot_id TEXT PRIMARY KEY, lpa_code TEXT)")
    conn.execute("INSERT INTO meta VALUES ('built_at_utc', '2027-01-01T00:00:00Z')")
    conn.execute("INSERT INTO meta VALUES ('pot_count', ?)", (str(len(pots)),))
    if skipped_mcil is not None:
        conn.execute("INSERT INTO meta VALUES ('skipped_mcil', ?)", (skipped_mcil,))
    conn.executemany("INSERT INTO lpas VALUES (?, ?, ?, ?)", lpas)
    conn.executemany("INSERT INTO pots VALUES (?, ?)", [(f"P-{i}", code) for i, code in enumerate(pots)])
    conn.commit()
    conn.close()


def test_valid_snapshot_and_csv_reconciliation(tmp_path: Path) -> None:
    db = tmp_path / "ok.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "E09000008", "E09000009", "MDC-LLDC"])
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("E09000008", "Croydon", "published_on_time", 1),
            ("E09000009", "Ealing", "missing_2025_26", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 0),
        ],
        ["E09000028", "E09000028"],
        skipped_mcil=None,
    )
    snap = summarize(db, lpas_csv=lpas_csv)
    assert snap["checks"]["all_pots_owned_by_eligible_published"] is True
    assert snap["checks"]["register_matches_lpas_csv"] is True
    assert snap["checks"]["legacy_codes_match_expected"] is True
    assert snap["counts"]["published_but_quarantined"] == 1
    assert snap["counts"]["published_not_quarantined"] == 1
    assert snap["counts"]["indexed_pot_rows"] == 2
    assert snap["counts"]["builder_reported_skipped_mcil"] is None


def test_requires_lpas_manifest(tmp_path: Path) -> None:
    db = tmp_path / "ok.db"
    _init_db(db, [("E09000028", "Southwark", "published_on_time", 0)], [])
    with pytest.raises(FileNotFoundError, match="Required LPA manifest not found"):
        summarize(db, lpas_csv=tmp_path / "missing.csv")


def test_rejects_duplicate_manifest_authority_rows(tmp_path: Path) -> None:
    db = tmp_path / "duplicate_manifest.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "E09000028"])
    _init_db(db, [("E09000028", "Southwark", "published_on_time", 0)], [])
    with pytest.raises(ValueError, match="manifest_authority_codes_unique"):
        summarize(db, lpas_csv=lpas_csv)


def test_rejects_duplicate_index_authority_rows(tmp_path: Path) -> None:
    db = tmp_path / "duplicate_register.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028"])
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("E09000028", "Duplicate Southwark", "published_on_time", 0),
        ],
        [],
        allow_duplicate_lpas=True,
    )
    with pytest.raises(ValueError, match="register_authority_codes_unique"):
        summarize(db, lpas_csv=lpas_csv)


def test_rejects_misclassified_legacy_lldc(tmp_path: Path) -> None:
    db = tmp_path / "bad_lldc.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "MDC-LLDC"])
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("MDC-LLDC", "LLDC", "published_on_time", 0),
        ],
        ["MDC-LLDC"],
    )
    with pytest.raises(ValueError, match="legacy_codes_match_expected"):
        summarize(db, lpas_csv=lpas_csv)


def test_rejects_missing_or_extra_legacy_codes(tmp_path: Path) -> None:
    db_missing = tmp_path / "missing_lldc.db"
    csv_missing = _write_csv(tmp_path / "missing_lldc.csv", ["E09000028"])
    _init_db(db_missing, [("E09000028", "Southwark", "published_on_time", 0)], [])
    with pytest.raises(ValueError, match="legacy_codes_match_expected"):
        summarize(db_missing, lpas_csv=csv_missing)

    db_extra = tmp_path / "extra_legacy.db"
    csv_extra = _write_csv(tmp_path / "extra_legacy.csv", ["E09000028", "MDC-LLDC"])
    _init_db(
        db_extra,
        [
            ("E09000028", "Southwark", "legacy_transition", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 0),
        ],
        [],
    )
    with pytest.raises(ValueError, match="legacy_codes_match_expected"):
        summarize(db_extra, lpas_csv=csv_extra)


def test_rejects_unknown_status(tmp_path: Path) -> None:
    db = tmp_path / "bad_status.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028"])
    _init_db(db, [("E09000028", "Southwark", "mystery_status", 0)], [])
    with pytest.raises(ValueError, match="all_statuses_allowed"):
        summarize(db, lpas_csv=lpas_csv)


def test_rejects_pot_owned_by_legacy_lldc(tmp_path: Path) -> None:
    db = tmp_path / "legacy_pot.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "MDC-LLDC"])
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 0),
        ],
        ["MDC-LLDC"],
    )
    with pytest.raises(ValueError, match="all_pots_owned_by_eligible_published"):
        summarize(db, lpas_csv=lpas_csv)


def test_rejects_pot_owned_by_unknown_code(tmp_path: Path) -> None:
    db = tmp_path / "unknown_pot.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028"])
    _init_db(db, [("E09000028", "Southwark", "published_on_time", 0)], ["UNKNOWN-999"])
    with pytest.raises(ValueError, match="all_pots_owned_by_eligible_published"):
        summarize(db, lpas_csv=lpas_csv)


def test_rejects_review_flag_on_non_published_entry(tmp_path: Path) -> None:
    db = tmp_path / "bad_flag.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "MDC-LLDC"])
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 1),
        ],
        ["E09000028"],
    )
    with pytest.raises(ValueError, match="no_non_published_review_flags"):
        summarize(db, lpas_csv=lpas_csv)
