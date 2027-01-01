"""Regression tests for mandatory Southwark eligible-index gates."""

from __future__ import annotations

import json
from pathlib import Path

from eval.eval_retrieval import evaluate_eligible_index_cases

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
