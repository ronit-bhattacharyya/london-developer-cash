from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eval import eval_retrieval


def test_empty_golden_suite_coverage_fails_no_results_gate(tmp_path: Path, monkeypatch: Any) -> None:
    class EmptyEngine:
        def __init__(self, _db_path: Path) -> None:
            pass

        def search(self, **_: Any) -> dict[str, Any]:
            return {"latency_ms": 1.0, "results": [], "lpa_code": None, "abstained": False, "foi_recommended": False}

        def close(self) -> None:
            pass

    monkeypatch.setattr(eval_retrieval, "LCCRetrievalEngine", EmptyEngine)
    golden = tmp_path / "golden.json"
    golden.write_text(json.dumps({"cases": [{"id": "positive", "query": "cycling"}]}), encoding="utf-8")

    report = eval_retrieval.evaluate(tmp_path / "index.db", golden)

    assert report["metrics"]["no_results_accuracy"] == 0.0
    assert report["gates"]["no_results_accuracy"]["passed"] is False


def test_ranking_metrics_weight_distinct_targets_not_repeated_phrasings(tmp_path: Path, monkeypatch: Any) -> None:
    class RankingEngine:
        def __init__(self, _db_path: Path) -> None:
            pass

        def search(self, *, query: str, **_: Any) -> dict[str, Any]:
            pot_id = "pot-a" if query.startswith("A:") else None
            results = (
                [{"pot_id": pot_id, "lpa_code": "E01", "description": "cycling", "citation": {"source_url": "https://borough.gov.uk/ifs.pdf", "page_number": 1, "verbatim_row_label": "Cycleway"}}]
                if pot_id
                else []
            )
            return {"latency_ms": 1.0, "results": results, "lpa_code": "E01" if query.startswith("A:") else "E02", "abstained": False, "foi_recommended": False}

        def close(self) -> None:
            pass

    monkeypatch.setattr(eval_retrieval, "LCCRetrievalEngine", RankingEngine)
    golden = tmp_path / "golden.json"
    golden.write_text(
        json.dumps(
            {
                "cases": [
                    {"id": f"repeat-{index}", "query": f"A: wording {index}", "expected_lpa_code": "E01", "expected_pot_ids": ["pot-a"]}
                    for index in range(3)
                ]
                + [{"id": "distinct-target", "query": "B: unrelated", "expected_lpa_code": "E02", "expected_pot_ids": ["pot-b"]}]
            }
        ),
        encoding="utf-8",
    )

    report = eval_retrieval.evaluate(tmp_path / "index.db", golden)

    assert report["metrics"]["recall_at_5"] == 0.75
    assert report["metrics"]["mrr"] == 0.75
    assert report["metrics"]["target_weighted_recall_at_5"] == 0.5
    assert report["metrics"]["target_weighted_mrr"] == 0.5
