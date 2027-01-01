"""Regression tests for mandatory Southwark eligible-index gates."""

from __future__ import annotations

import json
from pathlib import Path

from eval.eval_retrieval import evaluate, evaluate_eligible_index_cases
from scripts.retrieval_engine import build_index, parsed_snapshot_sha256

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_eligible_index_gate_fails_when_required_fixtures_are_missing() -> None:
    parsed_dir = REPO_ROOT / "parsed"
    accuracy, reports = evaluate_eligible_index_cases([], parsed_dir, parsed_snapshot_sha256(parsed_dir))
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

    parsed_dir = REPO_ROOT / "parsed"
    accuracy, reports = evaluate_eligible_index_cases(cases, parsed_dir, parsed_snapshot_sha256(parsed_dir))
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

    live_report = evaluate(
        db_path,
        copied_golden,
        suite_mode="live",
        parsed_dir=REPO_ROOT / "sample_data" / "parsed",
    )
    assert live_report["metrics"]["eligible_fixture_accuracy"] == 0.0
    assert live_report["gates"]["eligible_fixture_accuracy"]["passed"] is False

    offline_report = evaluate(db_path, copied_golden, suite_mode="offline")
    assert "eligible_fixture_accuracy" not in offline_report["gates"]


def test_live_mode_rejects_a_parsed_snapshot_different_from_the_index(tmp_path: Path) -> None:
    source_dir = REPO_ROOT / "sample_data" / "parsed"
    db_path = tmp_path / "sample_index.db"
    build_index(
        parsed_dir=source_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    altered_dir = tmp_path / "altered_parsed"
    altered_dir.mkdir()
    for path in source_dir.glob("*.json"):
        (altered_dir / path.name).write_bytes(path.read_bytes())
    target = next(altered_dir.glob("*.json"))
    target.write_bytes(target.read_bytes() + b" ")
    copied_golden = tmp_path / "copied_live_suite.json"
    copied_golden.write_text(json.dumps({"cases": [], "regression_cases": [], "eligible_index_cases": []}), encoding="utf-8")

    report = evaluate(db_path, copied_golden, suite_mode="live", parsed_dir=altered_dir)
    assert report["metrics"]["eligible_fixture_accuracy"] == 0.0
    assert report["gates"]["eligible_fixture_accuracy"]["passed"] is False
    snapshot_case = next(case for case in report["cases"] if case["id"] == "eligible_fixture_snapshot_identity")
    assert any("does not match" in error for error in snapshot_case["errors"])


def test_live_secondary_query_variant_does_not_add_another_recall_vote(tmp_path: Path) -> None:
    parsed_dir = REPO_ROOT / "parsed"
    db_path = tmp_path / "live_index.db"
    build_index(
        parsed_dir=parsed_dir,
        lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
        hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path=db_path,
    )
    report = evaluate(
        db_path,
        REPO_ROOT / "eval" / "golden_queries.json",
        suite_mode="live",
        parsed_dir=parsed_dir,
    )
    retrieval_cases = [case for case in report["cases"] if case["type"] == "retrieval"]
    regression_cases = [case for case in report["cases"] if case["type"] == "retrieval_regression"]

    assert report["coverage"]["live_retrieval_case_count"] == len(retrieval_cases)
    assert report["coverage"]["regression_case_count"] == len(regression_cases) == 1
    assert report["metrics"]["retrieval_regression_accuracy"] == 1.0
    assert report["metrics"]["eligible_fixture_citation_completeness"] == 1.0
    assert report["metrics"]["eligible_fixture_mayoral_cil_contamination"] == 0.0
    assert report["coverage"]["candidate_parsed_snapshot_sha256"] == report["coverage"]["eligible_fixture_source_snapshot_sha256"]
    assert report["metrics"]["recall_at_5"] == round(
        sum(case["recall_at_5"] for case in retrieval_cases) / len(retrieval_cases), 4
    )
