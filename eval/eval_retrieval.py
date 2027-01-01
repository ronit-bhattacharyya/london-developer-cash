#!/usr/bin/env python3
"""
Blocking CI Retrieval Evaluator for the LCC Developer Cash Search Engine.

Runs golden queries against a staging or production SQLite index built by
scripts/retrieval_engine.py and enforces hard quality gates when --enforce-gates is passed:
  - borough_isolation_precision == 1.00
  - citation_completeness       == 1.00
  - mayoral_cil_contamination   == 0.00
  - abstention_accuracy         == 1.00
  - no_results_accuracy         == 1.00
  - exclusion_accuracy          == 1.00
  - recall_at_5                 >= 0.90
  - mrr                         >= 0.85
  - p95_latency_ms              <= 150.0
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Allow running from repo root or eval/
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from retrieval_engine import MCIL_DENYLIST, LCCRetrievalEngine  # noqa: E402

GATES = {
    "borough_isolation_precision": ("==", 1.0),
    "citation_completeness": ("==", 1.0),
    "mayoral_cil_contamination": ("==", 0.0),
    "abstention_accuracy": ("==", 1.0),
    "no_results_accuracy": ("==", 1.0),
    "exclusion_accuracy": ("==", 1.0),
    "recall_at_5": (">=", 0.90),
    "mrr": (">=", 0.85),
    "p95_latency_ms": ("<=", 150.0),
}


def evaluate(db_path: Path, golden_path: Path, *, engine: LCCRetrievalEngine | None = None) -> dict:
    golden = json.loads(golden_path.read_text(encoding="utf-8"))
    cases = golden.get("cases")
    if not isinstance(cases, list):
        raise ValueError("Golden suite must contain a cases array")
    for case in cases:
        if case.get("expect_no_results") and case.get("expect_abstain"):
            raise ValueError(f"Golden case {case.get('id')} cannot expect both no results and abstention")
        if case.get("expect_no_results") and case.get("expected_pot_ids"):
            raise ValueError(f"Golden case {case.get('id')} cannot pair expect_no_results with expected_pot_ids")
    owns_engine = engine is None
    if engine is None:
        engine = LCCRetrievalEngine(db_path)

    isolation_total = 0
    isolation_pass = 0
    citation_total = 0
    citation_pass = 0
    mcil_hits = 0
    abstention_total = 0
    abstention_pass = 0
    no_results_total = 0
    no_results_pass = 0
    exclusion_total = 0
    exclusion_pass = 0
    recalls_per_query: list[float] = []
    mrrs_per_query: list[float] = []
    recalls_by_target: dict[tuple[str, ...], list[float]] = {}
    mrrs_by_target: dict[tuple[str, ...], list[float]] = {}
    latencies = []
    case_reports = []

    try:
        for case in cases:
            res = engine.search(
                query=case["query"],
                borough=case.get("borough"),
                funding_stream=case.get("funding_stream"),
                category=case.get("category"),
                status=case.get("status"),
                max_clawback_months=case.get("max_clawback_months"),
                max_hotspot_dist_m=case.get("max_hotspot_dist_m"),
                top_k=5,
            )
            latencies.append(res["latency_ms"])
            hits = res["results"]

            # Abstention cases (e.g., missing 2025/26 LPA)
            if case.get("expect_abstain"):
                abstention_total += 1
                ok = bool(res["abstained"] and res["foi_recommended"] and len(hits) == 0)
                expected_abstention_lpa = case.get("expected_lpa_code")
                if expected_abstention_lpa and res.get("lpa_code") != expected_abstention_lpa:
                    ok = False
                if ok:
                    abstention_pass += 1
                case_reports.append({"id": case["id"], "type": "abstention", "passed": ok})
                continue

            if case.get("expect_no_results"):
                no_results_total += 1
                ok = bool(not res["abstained"] and not res["foi_recommended"] and len(hits) == 0)
                expected_empty_lpa = case.get("expected_lpa_code")
                if expected_empty_lpa and res.get("lpa_code") != expected_empty_lpa:
                    ok = False
                if ok:
                    no_results_pass += 1
                case_reports.append({"id": case["id"], "type": "no_results", "passed": ok})
                continue

            # Borough isolation check
            exp_lpa = case.get("expected_lpa_code")
            if exp_lpa:
                isolation_total += 1
                if exp_lpa == "__UNRESOLVED__":
                    isolated = bool(res.get("borough_unresolved") and res.get("lpa_code") is None and not hits)
                else:
                    isolated = bool(res.get("lpa_code") == exp_lpa and all(h["lpa_code"] == exp_lpa for h in hits))
                if isolated:
                    isolation_pass += 1
                case_reports.append({"id": case["id"], "type": "borough_isolation", "passed": isolated})

            # Citation completeness & Mayoral CIL contamination check
            for h in hits:
                citation_total += 1
                cit = h.get("citation") or {}
                if cit.get("source_url") and cit.get("page_number") not in (None, "") and cit.get("verbatim_row_label"):
                    citation_pass += 1
                blob = f"{h.get('description', '')} {cit.get('verbatim_row_label', '')}".lower()
                if any(bad in blob for bad in MCIL_DENYLIST):
                    mcil_hits += 1

            # Recall@5 and MRR
            expected_ids = set(case.get("expected_pot_ids") or [])
            if expected_ids:
                returned_ids = [h["pot_id"] for h in hits]
                excluded_ids = set(case.get("excluded_pot_ids") or [])
                expected_retrievable = expected_ids - excluded_ids
                found = expected_retrievable.intersection(returned_ids)
                recall = None
                if expected_retrievable:
                    recall = len(found) / len(expected_retrievable)
                    recalls_per_query.append(recall)
                    target_key = tuple(sorted(expected_retrievable))
                    recalls_by_target.setdefault(target_key, []).append(recall)
                if excluded_ids:
                    exclusion_total += len(excluded_ids)
                    exclusion_pass += len(excluded_ids - set(returned_ids))

                rr = None
                if expected_retrievable:
                    rr = 0.0
                    for rank, pid in enumerate(returned_ids, start=1):
                        if pid in expected_retrievable:
                            rr = 1.0 / rank
                            break
                    mrrs_per_query.append(rr)
                    target_key = tuple(sorted(expected_retrievable))
                    mrrs_by_target.setdefault(target_key, []).append(rr)
                case_reports.append(
                    {
                        "id": case["id"],
                        "type": "retrieval",
                        "recall_at_5": round(recall, 4) if recall is not None else None,
                        "rr": round(rr, 4) if rr is not None else None,
                        "returned_ids": returned_ids,
                        "expected_ids": sorted(expected_ids),
                        "excluded_ids": sorted(excluded_ids),
                    }
                )
    finally:
        if owns_engine:
            engine.close()

    lat_sorted = sorted(latencies)
    p95_idx = max(0, int(0.95 * len(lat_sorted)) - 1) if lat_sorted else 0
    metrics = {
        "borough_isolation_precision": round(isolation_pass / isolation_total, 4) if isolation_total else 1.0,
        "citation_completeness": round(citation_pass / citation_total, 4) if citation_total else 1.0,
        "mayoral_cil_contamination": round(mcil_hits / citation_total, 4) if citation_total else 0.0,
        "abstention_accuracy": round(abstention_pass / abstention_total, 4) if abstention_total else 1.0,
        "no_results_accuracy": round(no_results_pass / no_results_total, 4) if no_results_total else 0.0,
        "exclusion_accuracy": round(exclusion_pass / exclusion_total, 4) if exclusion_total else 1.0,
        "recall_at_5": round(sum(recalls_per_query) / len(recalls_per_query), 4) if recalls_per_query else 0.0,
        "mrr": round(sum(mrrs_per_query) / len(mrrs_per_query), 4) if mrrs_per_query else 0.0,
        "target_weighted_recall_at_5": round(
            sum(sum(scores) / len(scores) for scores in recalls_by_target.values()) / len(recalls_by_target), 4
        ) if recalls_by_target else 0.0,
        "target_weighted_mrr": round(
            sum(sum(scores) / len(scores) for scores in mrrs_by_target.values()) / len(mrrs_by_target), 4
        ) if mrrs_by_target else 0.0,
        "p95_latency_ms": round(lat_sorted[p95_idx], 2) if lat_sorted else 0.0,
    }

    gate_results = {}
    all_passed = True
    for metric_name, (op, threshold) in GATES.items():
        val = metrics[metric_name]
        if op == "==":
            ok = val == threshold
        elif op == ">=":
            ok = val >= threshold
        elif op == "<=":
            ok = val <= threshold
        else:
            ok = False
        gate_results[metric_name] = {
            "value": val,
            "rule": f"{op} {threshold}",
            "passed": ok,
        }
        if not ok:
            all_passed = False

    return {
        "all_gates_passed": all_passed,
        "metrics": metrics,
        "gates": gate_results,
        "cases": case_reports,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate LCC retrieval quality & enforce CI gates")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--golden", required=True, type=Path)
    parser.add_argument("--enforce-gates", action="store_true", help="Exit non-zero if any CI gate fails")
    parser.add_argument("--report-out", type=Path, default=None)
    args = parser.parse_args()

    report = evaluate(args.db, args.golden)
    if args.report_out:
        args.report_out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("=== LCC Retrieval CI Evaluation Report ===")
    for name, g in report["gates"].items():
        tag = "PASS" if g["passed"] else "FAIL"
        print(f"  [{tag}] {name:30s}: {g['value']}  (gate: {g['rule']})")
    print(f"Overall: {'ALL GATES PASSED' if report['all_gates_passed'] else 'GATE FAILURE'}")

    if args.enforce_gates and not report["all_gates_passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
