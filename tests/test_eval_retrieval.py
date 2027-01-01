"""Regression tests for positive abstention and non-abstaining empty-result gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from eval import eval_retrieval


class _FakeEngine:
    def __init__(self, _db_path: Path) -> None:
        self.response: dict[str, Any] = {}

    def search(self, **_kwargs: Any) -> dict[str, Any]:
        return self.response

    def close(self) -> None:
        return None


def test_expect_no_results_rejects_abstention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _FakeEngine(tmp_path / "unused.db")
    engine.response = {"results": [], "abstained": True, "foi_recommended": True, "latency_ms": 1.0}
    monkeypatch.setattr(eval_retrieval, "LCCRetrievalEngine", lambda _path: engine)
    golden = tmp_path / "golden.json"
    golden.write_text(
        json.dumps({"cases": [{"id": "empty", "query": "unknown project", "expect_no_results": True}]}),
        encoding="utf-8",
    )

    report = eval_retrieval.evaluate(tmp_path / "unused.db", golden)

    assert report["metrics"]["no_results_accuracy"] == 0.0
    assert report["gates"]["no_results_accuracy"]["passed"] is False
    assert report["cases"] == [{"id": "empty", "type": "no_results", "passed": False}]


@pytest.mark.parametrize(
    "case",
    [
        {"id": "contradiction", "query": "x", "expect_no_results": True, "expect_abstain": True},
        {"id": "positive_ids", "query": "x", "expect_no_results": True, "expected_pot_ids": ["POT-1"]},
    ],
)
def test_expect_no_results_rejects_contradictory_expectations(tmp_path: Path, case: dict[str, Any]) -> None:
    golden = tmp_path / "golden.json"
    golden.write_text(json.dumps({"cases": [case]}), encoding="utf-8")

    with pytest.raises(ValueError, match="cannot"):
        eval_retrieval.evaluate(tmp_path / "unused.db", golden)
