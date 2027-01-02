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
    lpas: list[tuple[str, str, str, int | None]],
    pots: list[str],
    skipped_mcil: str | None = "0",
    allow_duplicate_lpas: bool = False,
    built_at_utc: str | None = "2027-01-01T00:00:00Z",
) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    lpa_code_column = "TEXT" if allow_duplicate_lpas else "TEXT PRIMARY KEY"
    conn.execute(
        f"CREATE TABLE lpas (lpa_code {lpa_code_column}, lpa_name TEXT, compliance_status TEXT, needs_human_review INTEGER)"
    )
    conn.execute("CREATE TABLE pots (pot_id TEXT PRIMARY KEY, lpa_code TEXT)")
    if built_at_utc is not None:
        conn.execute("INSERT INTO meta VALUES ('built_at_utc', ?)", (built_at_utc,))
    conn.execute("INSERT INTO meta VALUES ('pot_count', ?)", (str(len(pots)),))
    if skipped_mcil is not None:
        conn.execute("INSERT INTO meta VALUES ('skipped_mcil', ?)", (skipped_mcil,))
    conn.executemany("INSERT INTO lpas VALUES (?, ?, ?, ?)", lpas)
    conn.executemany("INSERT INTO pots VALUES (?, ?)", [(f"P-{i}", code) for i, code in enumerate(pots)])
    conn.commit()
    conn.close()


def test_valid_snapshot_with_late_publication_and_uri_chars(tmp_path: Path) -> None:
    db = tmp_path / "ok#1.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "E09000001", "E09000008", "E09000009", "E09000010", "MDC-LLDC"])
    _init_db(
        db,
        [
            ("E09000028", "Southwark", "published_on_time", 0),
            ("E09000001", "City", "published_date_unknown", 1),
            ("E09000010", "Enfield", "published_late", 0),
            ("E09000008", "Croydon", "published_on_time", 1),
            ("E09000009", "Ealing", "missing_2025_26", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 1),
        ],
        ["E09000028", "E09000010"],
        skipped_mcil=None,
    )
    snap = summarize(db, lpas_csv=lpas_csv)
    assert snap["checks"]["valid_database_built_at_utc"] is True
    assert snap["counts"]["published_authorities"] == 4
    assert snap["counts"]["published_on_time_authorities"] == 2
    assert snap["counts"]["published_late_authorities"] == 1
    assert snap["counts"]["published_date_unknown_authorities"] == 1
    assert snap["counts"]["published_but_quarantined"] == 2
    assert snap["counts"]["published_not_quarantined"] == 2
    assert snap["counts"]["indexed_pot_rows"] == 2
    assert snap["counts"]["builder_reported_skipped_mcil"] is None


def test_rejects_blank_or_duplicate_manifest_codes(tmp_path: Path) -> None:
    db = tmp_path / "ok.db"
    _init_db(db, [("E09000028", "Southwark", "published_on_time", 0)], [])
    blank_csv = _write_csv(tmp_path / "blank.csv", ["E09000028", ""])
    with pytest.raises(ValueError, match="blank lpa_code"):
        summarize(db, lpas_csv=blank_csv)
    dup_csv = _write_csv(tmp_path / "dup.csv", ["E09000028", "E09000028"])
    with pytest.raises(ValueError, match="duplicate lpa_code"):
        summarize(db, lpas_csv=dup_csv)


def test_requires_valid_built_at_utc(tmp_path: Path) -> None:
    db = tmp_path / "no_ts.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "MDC-LLDC"])
    _init_db(
        db,
        [("E09000028", "Southwark", "published_on_time", 0), ("MDC-LLDC", "LLDC", "legacy_transition", 0)],
        [],
        built_at_utc="not-a-timestamp",
    )
    with pytest.raises(ValueError, match="valid_database_built_at_utc"):
        summarize(db, lpas_csv=lpas_csv)

    for index, invalid_timestamp in enumerate(
        ("2027-01-01", "2027-01-01T00:00:00", "2027-01-01T00:00:00+01:00", "2027-01-01T00:00:00-00:00")
    ):
        invalid_db = tmp_path / f"invalid-{index}.db"
        _init_db(
            invalid_db,
            [("E09000028", "Southwark", "published_on_time", 0), ("MDC-LLDC", "LLDC", "legacy_transition", 0)],
            [],
            built_at_utc=invalid_timestamp,
        )
        with pytest.raises(ValueError, match="valid_database_built_at_utc"):
            summarize(invalid_db, lpas_csv=lpas_csv)


def test_rejects_quarantined_and_missing_pot_owners(tmp_path: Path) -> None:
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000008", "E09000009", "MDC-LLDC"])
    db_q = tmp_path / "q.db"
    _init_db(
        db_q,
        [
            ("E09000008", "Croydon", "published_on_time", 1),
            ("E09000009", "Ealing", "missing_2025_26", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 0),
        ],
        ["E09000008"],
    )
    with pytest.raises(ValueError, match="quarantined_absent_from_pots_table"):
        summarize(db_q, lpas_csv=lpas_csv)

    db_m = tmp_path / "m.db"
    _init_db(
        db_m,
        [
            ("E09000008", "Croydon", "published_on_time", 1),
            ("E09000009", "Ealing", "missing_2025_26", 0),
            ("MDC-LLDC", "LLDC", "legacy_transition", 0),
        ],
        ["E09000009"],
    )
    with pytest.raises(ValueError, match="missing_absent_from_pots_table"):
        summarize(db_m, lpas_csv=lpas_csv)


def test_requires_lpas_manifest(tmp_path: Path) -> None:
    db = tmp_path / "ok.db"
    _init_db(db, [("E09000028", "Southwark", "published_on_time", 0)], [])
    with pytest.raises(FileNotFoundError, match="Required LPA manifest not found"):
        summarize(db, lpas_csv=tmp_path / "missing.csv")


def test_rejects_duplicate_manifest_authority_rows(tmp_path: Path) -> None:
    db = tmp_path / "duplicate_manifest.db"
    lpas_csv = _write_csv(tmp_path / "lpas.csv", ["E09000028", "E09000028"])
    _init_db(db, [("E09000028", "Southwark", "published_on_time", 0)], [])
    with pytest.raises(ValueError, match="duplicate lpa_code"):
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


def test_rejects_misclassified_missing_or_extra_legacy_codes(tmp_path: Path) -> None:
    db = tmp_path / "bad_lldc.db"
    csv_both = _write_csv(tmp_path / "lpas.csv", ["E09000028", "MDC-LLDC"])
    _init_db(
        db,
        [("E09000028", "Southwark", "published_on_time", 0), ("MDC-LLDC", "LLDC", "published_on_time", 0)],
        ["MDC-LLDC"],
    )
    with pytest.raises(ValueError, match="legacy_codes_match_expected"):
        summarize(db, lpas_csv=csv_both)

    db_missing = tmp_path / "missing_lldc.db"
    csv_one = _write_csv(tmp_path / "one.csv", ["E09000028"])
    _init_db(db_missing, [("E09000028", "Southwark", "published_on_time", 0)], [])
    with pytest.raises(ValueError, match="legacy_codes_match_expected"):
        summarize(db_missing, lpas_csv=csv_one)


def test_rejects_unknown_status_and_non_published_review_flag(tmp_path: Path) -> None:
    db_status = tmp_path / "bad_status.db"
    csv_one = _write_csv(tmp_path / "one.csv", ["E09000028"])
    _init_db(db_status, [("E09000028", "Southwark", "mystery_status", 0)], [])
    with pytest.raises(ValueError, match="all_statuses_allowed"):
        summarize(db_status, lpas_csv=csv_one)

    db_flag = tmp_path / "bad_flag.db"
    csv_both = _write_csv(tmp_path / "lpas.csv", ["E09000028", "MDC-LLDC"])
    _init_db(
        db_flag,
        [("E09000028", "Southwark", "missing_2025_26", 1), ("MDC-LLDC", "LLDC", "legacy_transition", 0)],
        ["E09000028"],
    )
    with pytest.raises(ValueError, match="no_review_flags_outside_published_or_legacy"):
        summarize(db_flag, lpas_csv=csv_both)

    db_unknown_flag = tmp_path / "unknown_review_flag.db"
    _init_db(
        db_unknown_flag,
        [("E09000028", "Southwark", "published_on_time", None)],
        ["E09000028"],
    )
    with pytest.raises(ValueError, match="review_flags_are_boolean"):
        summarize(db_unknown_flag, lpas_csv=_write_csv(tmp_path / "unknown_flag.csv", ["E09000028"]))
