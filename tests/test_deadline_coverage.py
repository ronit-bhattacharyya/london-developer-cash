"""Deadline coverage is measured before the window and top-result limit (#169)."""
from __future__ import annotations

import copy
import datetime as dt
import json
import sqlite3
from pathlib import Path

import pytest
from scripts import retrieval_engine

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_source_builder):
    source = json.loads((ROOT / "sample_data/parsed/E09000028.json").read_text(encoding="utf-8"))
    template = source["transport_and_active_travel_pots"][0]
    dates = ["2027-01-14", "2027-01-15", "2028-01-15", "2028-01-16", "2029-01-15", "2029-01-16", None]
    source["transport_and_active_travel_pots"] = []
    for index, date in enumerate(dates):
        pot = copy.deepcopy(template)
        pot.update(
            clawback_expiry_date=date,
            planning_ref=f"fixture-{index}",
            description=f"cycling fixture {index}",
        )
        pot["citation"]["verbatim_row_label"] = f"Fixture {index}"
        source["transport_and_active_travel_pots"].append(pot)
    verified_source_builder["attach"](source)
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "E09000028.json").write_text(json.dumps(source), encoding="utf-8")
    db = tmp_path / "test.db"
    retrieval_engine.build_index(
        parsed,
        ROOT / "config/london_lpas.csv",
        ROOT / "config/lcc_danger_hotspots_2026.json",
        db,
        raw_dir=verified_source_builder["raw_dir"],
    )
    real_date = dt.date

    class FixedDate(real_date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 15)

    monkeypatch.setattr(retrieval_engine.dt, "date", FixedDate)
    eng = retrieval_engine.LCCRetrievalEngine(db)
    try:
        yield eng
    finally:
        eng.close()


def test_window_counts_all_eligible_records_and_excludes_expired(engine):
    result = engine.search("", borough="Southwark", max_clawback_months=12, top_k=1)
    assert result["deadline_coverage"] == {
        "eligible_records": 7,
        "known_dates": 6,
        "unknown_dates": 1,
        "expired_dates": 1,
        "as_of": "2027-01-15",
    }
    assert len(result["results"]) == 1  # coverage does not depend on top_k
    assert result["results"][0]["clawback_state"] == "upcoming"

    all_twelve = engine.search("", borough="Southwark", max_clawback_months=12, top_k=20)
    assert {r["clawback_expiry_date"] for r in all_twelve["results"]} == {"2027-01-15", "2028-01-15"}

    all_twenty_four = engine.search("", borough="Southwark", max_clawback_months=24, top_k=20)
    assert {r["clawback_expiry_date"] for r in all_twenty_four["results"]} == {
        "2027-01-15",
        "2028-01-15",
        "2028-01-16",
        "2029-01-15",
    }

    unfiltered = engine.search("", borough="Southwark", top_k=20)
    assert {r["clawback_state"] for r in unfiltered["results"]} == {"unknown", "expired", "upcoming"}


def test_zero_and_complete_date_coverage(engine):
    db = engine.db_path
    engine.close()

    def coverage_after(date: str | None):
        conn = sqlite3.connect(db)
        try:
            conn.execute("UPDATE pots SET clawback_expiry_date = ?", (date,))
            conn.commit()
        finally:
            conn.close()
        current = retrieval_engine.LCCRetrievalEngine(db)
        try:
            return current.search("", borough="Southwark", max_clawback_months=12)
        finally:
            current.close()

    none = coverage_after(None)
    assert none["results"] == []
    assert (none["deadline_coverage"]["known_dates"], none["deadline_coverage"]["unknown_dates"]) == (0, 7)

    complete = coverage_after("2028-01-15")
    assert (complete["deadline_coverage"]["known_dates"], complete["deadline_coverage"]["unknown_dates"]) == (7, 0)
    assert len(complete["results"]) == 5


def test_non_iso_date_is_treated_as_unknown_and_negative_window_matches_nothing(engine):
    assert retrieval_engine._expiry_date("Q4 2027") is None
    assert retrieval_engine._deadline_state("tbc", dt.date(2027, 1, 15)) == "unknown"

    neg = engine.search("", borough="Southwark", max_clawback_months=-1)
    assert neg["results"] == []
    assert neg["deadline_coverage"]["eligible_records"] == 7
    assert neg["deadline_coverage"]["known_dates"] == 6
