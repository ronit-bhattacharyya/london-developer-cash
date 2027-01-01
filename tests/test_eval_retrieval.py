"""Regression tests for mandatory Southwark eligible-index gates."""

from __future__ import annotations

import json
from pathlib import Path

from eval.eval_retrieval import evaluate, evaluate_eligible_index_cases
from scripts.retrieval_engine import build_index

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_eligible_index_gate_fails_when_required_fixtures_are_missing() -> None:
    accuracy, reports = evaluate_eligible_index_cases([])
    assert accuracy == 0.0
    assert reports and reports[0]["passed"] is False
    assert any("required eligible fixture case is missing" in error for error in reports[0]["errors"])


def test_eligible_index_gate_requires_original_filtered_exclusion_query() -> None:
    cases = json.loads((REPO_ROOT / "eval" / "golden_queries.json").read_text(encoding="utf-8"))[
        "eligible_index_cases"
    ]
    weak_case = next(
        case
        for case in cases
        if case["id"] == "E02_southwark_fourth_tranche_excluded_with_original_filters"
    )
    weak_case.pop("funding_stream")

    accuracy, reports = evaluate_eligible_index_cases(cases)
    assert accuracy == 0.0
    assert reports and reports[0]["passed"] is False
    assert any("has invalid funding_stream" in error for error in reports[0]["errors"])


def test_live_mode_requires_eligible_fixtures_independent_of_golden_path(tmp_path: Path) -> None:
    db_path = tmp_path / "sample_index.db"
    build_index(
        parsed_dir=REPO_ROOT / "sample_data" / "parsed",
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    copied_golden = tmp_path / "copied_live_suite.json"
    copied_golden.write_text(json.dumps({"cases": []}), encoding="utf-8")

    live_report = evaluate(db_path, copied_golden, suite_mode="live")
    assert live_report["metrics"]["eligible_fixture_accuracy"] == 0.0
    assert live_report["gates"]["eligible_fixture_accuracy"]["passed"] is False

    offline_report = evaluate(db_path, copied_golden, suite_mode="offline")
    assert "eligible_fixture_accuracy" not in offline_report["gates"]
