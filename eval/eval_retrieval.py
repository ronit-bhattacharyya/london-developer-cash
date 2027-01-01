#!/usr/bin/env python3
"""
Blocking CI Retrieval Evaluator for the LCC Developer Cash Search Engine.

Runs golden queries against a staging or production SQLite index built by
scripts/retrieval_engine.py and enforces hard quality gates when --enforce-gates is passed:
  - borough_isolation_precision == 1.00
  - citation_completeness       == 1.00
  - mayoral_cil_contamination   == 0.00
  - abstention_accuracy         == 1.00
  - exclusion_accuracy          == 1.00
  - recall_at_5                 >= 0.90
  - mrr                         >= 0.85
  - p95_latency_ms              <= 150.0
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

# Allow running from repo root or eval/
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from retrieval_engine import MCIL_DENYLIST, LCCRetrievalEngine, build_index, parsed_snapshot_sha256  # noqa: E402

GATES = {
    "borough_isolation_precision": ("==", 1.0),
    "citation_completeness": ("==", 1.0),
    "mayoral_cil_contamination": ("==", 0.0),
    "abstention_accuracy": ("==", 1.0),
    "exclusion_accuracy": ("==", 1.0),
    "recall_at_5": (">=", 0.90),
    "mrr": (">=", 0.85),
    "p95_latency_ms": ("<=", 150.0),
    "eligible_fixture_accuracy": ("==", 1.0),
    "eligible_fixture_recall_at_5": (">=", 0.90),
    "eligible_fixture_mrr": (">=", 0.85),
    "eligible_fixture_citation_completeness": ("==", 1.0),
    "eligible_fixture_mayoral_cil_contamination": ("==", 0.0),
    "retrieval_regression_accuracy": ("==", 1.0),
}
_REQUIRED_ELIGIBLE_CASES: dict[str, dict[str, object]] = {
    "E01_southwark_eligible_mandela_way_cycle": {
        "query": "Mandela Way cycle infrastructure Old Kent Road S106",
        "borough": "Southwark",
        "expected_lpa_code": "E09000028",
        "expected_pot_ids": ["E09000028-POT-001"],
    },
    "E02_southwark_fourth_tranche_excluded_with_original_filters": {
        "query": "Fourth Tranche Neighbourhood CIL allocations unspent",
        "borough": "Southwark",
        "funding_stream": "Neighbourhood_CIL",
        "status": "allocated_unspent",
        "expected_lpa_code": "E09000028",
        "excluded_source_labels": ["Fourth Tranche- Neighbourhood CIL – project allocations"],
        "excluded_source_amounts_gbp": [3485116.4],
        "allow_abstention": True,
    },
}
_REQUIRED_RETRIEVAL_REGRESSION_CASES: dict[str, dict[str, object]] = {
    "R01_hackney_positive_without_filters": {
        "query": "Hackney S106 Cycle Contributions",
        "borough": "Hackney",
        "expected_lpa_code": "E09000012",
        "expected_pot_ids": ["E09000012-POT-001"],
    }
}


def evaluate_eligible_index_cases(
    cases: list[dict], source_parsed_dir: Path, expected_snapshot_sha256: str
) -> tuple[float, list[dict]]:
    """Run Southwark positives and exclusions with only its quarantine lifted in a temporary index."""
    actual_snapshot_sha256 = parsed_snapshot_sha256(source_parsed_dir)
    if actual_snapshot_sha256 != expected_snapshot_sha256:
        return 0.0, [
            {
                "id": "eligible_fixture_snapshot_identity",
                "type": "eligible_index_fixture",
                "passed": False,
                "errors": ["eligible fixture parsed snapshot does not match the candidate index snapshot"],
            }
        ]
    cases_by_id: dict[str, dict] = {}
    preflight_errors = []
    for raw_case in cases:
        if not isinstance(raw_case, dict) or not isinstance(raw_case.get("id"), str):
            preflight_errors.append("every eligible fixture case must be an object with a string id")
            continue
        if not isinstance(raw_case.get("query"), str) or not raw_case["query"].strip():
            preflight_errors.append(f"eligible fixture case {raw_case['id']} must include a non-empty query")
            continue
        case = raw_case
        case_id = raw_case["id"]
        if case_id in cases_by_id:
            preflight_errors.append(f"duplicate eligible fixture case id: {case_id}")
        cases_by_id[case_id] = case

    for case_id, required_fields in _REQUIRED_ELIGIBLE_CASES.items():
        required_case = cases_by_id.get(case_id)
        if required_case is None:
            preflight_errors.append(f"required eligible fixture case is missing: {case_id}")
            continue
        for field, expected in required_fields.items():
            if required_case.get(field) != expected:
                preflight_errors.append(f"required eligible fixture case {case_id} has invalid {field}")

    if preflight_errors:
        return 0.0, [
            {
                "id": "eligible_fixture_configuration",
                "type": "eligible_index_fixture",
                "passed": False,
                "errors": preflight_errors,
            }
        ]

    case_reports = []
    with tempfile.TemporaryDirectory(prefix="lcc-eligible-eval-") as temp_dir:
        temp_root = Path(temp_dir)
        eligible_parsed_dir = temp_root / "parsed"
        eligible_parsed_dir.mkdir()
        for parsed_path in sorted(source_parsed_dir.glob("*.json")):
            record = json.loads(parsed_path.read_text(encoding="utf-8"))
            if record.get("lpa_code") == "E09000028":
                record.setdefault("reconciliation_checks", {})["needs_human_review"] = False
            (eligible_parsed_dir / parsed_path.name).write_text(
                json.dumps(record, ensure_ascii=False), encoding="utf-8"
            )

        db_path = temp_root / "eligible_fixture.db"
        build_index(
            parsed_dir=eligible_parsed_dir,
            lpas_csv=REPO_ROOT / "config" / "london_lpas.csv",
            hotspots_json=REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
            db_path=db_path,
        )
        engine = LCCRetrievalEngine(db_path)
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                indexed_rows = conn.execute(
                    "SELECT amount_gbp, verbatim_row_label FROM pots WHERE lpa_code = ?",
                    ("E09000028",),
                ).fetchall()
            finally:
                conn.close()

            for case in cases:
                result = engine.search(
                    query=case["query"],
                    borough=case.get("borough"),
                    funding_stream=case.get("funding_stream"),
                    category=case.get("category"),
                    status=case.get("status"),
                    max_clawback_months=case.get("max_clawback_months"),
                    max_hotspot_dist_m=case.get("max_hotspot_dist_m"),
                    top_k=5,
                )
                hits = result["results"]
                expected_lpa = case.get("expected_lpa_code")
                ok = case.get("allow_abstention", False) or not result["abstained"]
                if result["abstained"] and hits:
                    ok = False
                if expected_lpa:
                    ok = ok and result.get("lpa_code") == expected_lpa
                    ok = ok and all(hit["lpa_code"] == expected_lpa for hit in hits)

                expected_ids = set(case.get("expected_pot_ids") or [])
                returned_id_list = [hit["pot_id"] for hit in hits]
                returned_ids = set(returned_id_list)
                recall_at_5 = None
                reciprocal_rank = None
                if expected_ids:
                    ok = ok and expected_ids.issubset(returned_ids)
                    recall_at_5 = len(expected_ids & returned_ids) / len(expected_ids)
                    reciprocal_rank = next(
                        (1.0 / rank for rank, pot_id in enumerate(returned_id_list, start=1) if pot_id in expected_ids),
                        0.0,
                    )

                excluded_labels = set(case.get("excluded_source_labels") or [])
                excluded_amounts = set(case.get("excluded_source_amounts_gbp") or [])
                if excluded_labels:
                    ok = ok and excluded_labels.isdisjoint({row[1] for row in indexed_rows})
                    ok = ok and excluded_labels.isdisjoint(
                        {(hit.get("citation") or {}).get("verbatim_row_label") for hit in hits}
                    )
                if excluded_amounts:
                    ok = ok and all(
                        all(float(row[0]) != float(amount) for row in indexed_rows)
                        for amount in excluded_amounts
                    )
                    ok = ok and all(
                        all(float(hit["amount_gbp"]) != float(amount) for hit in hits)
                        for amount in excluded_amounts
                    )

                citation_complete_hit_count = 0
                mcil_hit_count = 0
                for hit in hits:
                    citation = hit.get("citation") or {}
                    citation_complete = bool(
                        citation.get("source_url")
                        and citation.get("page_number") not in (None, "")
                        and citation.get("verbatim_row_label")
                    )
                    if citation_complete:
                        citation_complete_hit_count += 1
                    else:
                        ok = False
                    contamination_blob = (
                        f"{hit.get('description', '')} {citation.get('verbatim_row_label', '')}"
                    ).lower()
                    if any(term in contamination_blob for term in MCIL_DENYLIST):
                        mcil_hit_count += 1
                        ok = False

                case_reports.append(
                    {
                        "id": case["id"],
                        "type": "eligible_index_fixture",
                        "passed": bool(ok),
                        "returned_ids": sorted(returned_ids),
                        "expected_ids": sorted(expected_ids),
                        "abstained": bool(result["abstained"]),
                        "recall_at_5": round(recall_at_5, 4) if recall_at_5 is not None else None,
                        "rr": round(reciprocal_rank, 4) if reciprocal_rank is not None else None,
                        "hit_count": len(hits),
                        "citation_complete_hit_count": citation_complete_hit_count,
                        "mcil_hit_count": mcil_hit_count,
                    }
                )
        finally:
            engine.close()

    accuracy = sum(case["passed"] for case in case_reports) / len(case_reports)
    return round(accuracy, 4), case_reports


def evaluate_retrieval_regression_cases(engine: LCCRetrievalEngine, cases: list[dict]) -> tuple[float, list[dict]]:
    """Check secondary query variants without giving their targets extra recall/MRR weight."""
    cases_by_id: dict[str, dict] = {}
    errors = []
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str):
            errors.append("every retrieval regression case must be an object with a string id")
            continue
        case_id = case["id"]
        if case_id in cases_by_id:
            errors.append(f"duplicate retrieval regression case id: {case_id}")
        cases_by_id[case_id] = case
    for case_id, expected_fields in _REQUIRED_RETRIEVAL_REGRESSION_CASES.items():
        required_case = cases_by_id.get(case_id)
        if required_case is None:
            errors.append(f"required retrieval regression case is missing: {case_id}")
            continue
        for field, expected in expected_fields.items():
            if required_case.get(field) != expected:
                errors.append(f"required retrieval regression case {case_id} has invalid {field}")
    if errors:
        return 0.0, [{"id": "retrieval_regression_configuration", "type": "retrieval_regression", "passed": False, "errors": errors}]

    reports = []
    for case in cases:
        result = engine.search(
            query=case["query"],
            borough=case.get("borough"),
            funding_stream=case.get("funding_stream"),
            category=case.get("category"),
            status=case.get("status"),
            max_clawback_months=case.get("max_clawback_months"),
            max_hotspot_dist_m=case.get("max_hotspot_dist_m"),
            top_k=5,
        )
        hits = result["results"]
        returned_ids = [hit["pot_id"] for hit in hits]
        expected_ids = set(case.get("expected_pot_ids") or [])
        expected_lpa = case.get("expected_lpa_code")
        passed = bool(
            not result["abstained"]
            and result.get("lpa_code") == expected_lpa
            and all(hit["lpa_code"] == expected_lpa for hit in hits)
            and expected_ids.issubset(returned_ids)
        )
        reports.append(
            {
                "id": case["id"],
                "type": "retrieval_regression",
                "passed": passed,
                "returned_ids": returned_ids,
                "expected_ids": sorted(expected_ids),
            }
        )
    accuracy = sum(case["passed"] for case in reports) / len(reports) if reports else 0.0
    return round(accuracy, 4), reports


def _database_parsed_snapshot_sha256(db_path: Path) -> str | None:
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'parsed_snapshot_sha256'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return str(row[0]) if row else None


def _sum_report_counts(reports: list[dict], key: str) -> int:
    total = 0
    for report in reports:
        value = report.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            total += value
    return total


def evaluate(db_path: Path, golden_path: Path, suite_mode: str, parsed_dir: Path | None = None) -> dict:
    if suite_mode not in {"live", "offline"}:
        raise ValueError("suite_mode must be 'live' or 'offline'")
    candidate_snapshot_sha256 = _database_parsed_snapshot_sha256(db_path)
    golden = json.loads(golden_path.read_text(encoding="utf-8"))
    engine = LCCRetrievalEngine(db_path)

    isolation_total = 0
    isolation_pass = 0
    citation_total = 0
    citation_pass = 0
    mcil_hits = 0
    abstention_total = 0
    abstention_pass = 0
    exclusion_total = 0
    exclusion_pass = 0
    recalls = []
    mrrs = []
    latencies = []
    case_reports = []
    regression_accuracy: float | None = None
    regression_case_reports: list[dict] = []

    try:
        for case in golden["cases"]:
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
                    recalls.append(recall)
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
                    mrrs.append(rr)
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
        if suite_mode == "live":
            regression_cases = golden.get("regression_cases")
            if not isinstance(regression_cases, list):
                regression_accuracy, regression_case_reports = 0.0, [
                    {
                        "id": "retrieval_regression_configuration",
                        "type": "retrieval_regression",
                        "passed": False,
                        "errors": ["live golden suite must include regression_cases as a list"],
                    }
                ]
            else:
                regression_accuracy, regression_case_reports = evaluate_retrieval_regression_cases(
                    engine, regression_cases
                )
            case_reports.extend(regression_case_reports)
    finally:
        engine.close()

    require_eligible_fixture = suite_mode == "live"
    if not require_eligible_fixture:
        # Offline fixture golden files test their own tiny indexes and do not include Southwark.
        eligible_accuracy, eligible_case_reports = None, []
    elif parsed_dir is None:
        eligible_accuracy, eligible_case_reports = 0.0, [
            {
                "id": "eligible_fixture_snapshot_identity",
                "type": "eligible_index_fixture",
                "passed": False,
                "errors": ["live evaluation requires --parsed-dir for the candidate index source snapshot"],
            }
        ]
    elif candidate_snapshot_sha256 is None:
        eligible_accuracy, eligible_case_reports = 0.0, [
            {
                "id": "eligible_fixture_snapshot_identity",
                "type": "eligible_index_fixture",
                "passed": False,
                "errors": ["candidate index is missing parsed_snapshot_sha256 metadata"],
            }
        ]
    elif parsed_snapshot_sha256(parsed_dir) != candidate_snapshot_sha256:
        eligible_accuracy, eligible_case_reports = 0.0, [
            {
                "id": "eligible_fixture_snapshot_identity",
                "type": "eligible_index_fixture",
                "passed": False,
                "errors": ["--parsed-dir snapshot does not match the parsed snapshot used to build the candidate index"],
            }
        ]
    else:
        eligible_cases = golden.get("eligible_index_cases")
        if not isinstance(eligible_cases, list):
            eligible_accuracy, eligible_case_reports = 0.0, [
                {
                    "id": "eligible_fixture_configuration",
                    "type": "eligible_index_fixture",
                    "passed": False,
                    "errors": ["live golden suite must include eligible_index_cases as a list"],
                }
            ]
        else:
            eligible_accuracy, eligible_case_reports = evaluate_eligible_index_cases(
                eligible_cases, parsed_dir, candidate_snapshot_sha256
            )

    eligible_recall_values: list[float] = []
    eligible_mrr_values: list[float] = []
    for case in eligible_case_reports:
        eligible_recall = case.get("recall_at_5")
        eligible_rr = case.get("rr")
        if isinstance(eligible_recall, (int, float)):
            eligible_recall_values.append(float(eligible_recall))
        if isinstance(eligible_rr, (int, float)):
            eligible_mrr_values.append(float(eligible_rr))
    case_reports.extend(eligible_case_reports)
    eligible_hit_count = _sum_report_counts(eligible_case_reports, "hit_count")
    eligible_citation_complete_hit_count = _sum_report_counts(
        eligible_case_reports, "citation_complete_hit_count"
    )
    eligible_mcil_hit_count = _sum_report_counts(eligible_case_reports, "mcil_hit_count")

    lat_sorted = sorted(latencies)
    p95_idx = max(0, int(0.95 * len(lat_sorted)) - 1) if lat_sorted else 0
    metrics: dict[str, float | None] = {
        "borough_isolation_precision": round(isolation_pass / isolation_total, 4) if isolation_total else 1.0,
        "citation_completeness": round(citation_pass / citation_total, 4) if citation_total else 1.0,
        "mayoral_cil_contamination": round(mcil_hits / citation_total, 4) if citation_total else 0.0,
        "abstention_accuracy": round(abstention_pass / abstention_total, 4) if abstention_total else 1.0,
        "exclusion_accuracy": round(exclusion_pass / exclusion_total, 4) if exclusion_total else 1.0,
        "recall_at_5": round(sum(recalls) / len(recalls), 4) if recalls else 0.0,
        "mrr": round(sum(mrrs) / len(mrrs), 4) if mrrs else 0.0,
        "p95_latency_ms": round(lat_sorted[p95_idx], 2) if lat_sorted else 0.0,
        "eligible_fixture_accuracy": eligible_accuracy,
        "eligible_fixture_recall_at_5": (
            round(sum(eligible_recall_values) / len(eligible_recall_values), 4)
            if eligible_recall_values
            else (0.0 if require_eligible_fixture else None)
        ),
        "eligible_fixture_mrr": (
            round(sum(eligible_mrr_values) / len(eligible_mrr_values), 4)
            if eligible_mrr_values
            else (0.0 if require_eligible_fixture else None)
        ),
        "eligible_fixture_citation_completeness": (
            round(eligible_citation_complete_hit_count / eligible_hit_count, 4)
            if eligible_hit_count
            else (0.0 if require_eligible_fixture else None)
        ),
        "eligible_fixture_mayoral_cil_contamination": (
            round(eligible_mcil_hit_count / eligible_hit_count, 4)
            if eligible_hit_count
            else (0.0 if require_eligible_fixture else None)
        ),
        "retrieval_regression_accuracy": regression_accuracy,
    }
    coverage = {
        "suite_mode": suite_mode,
        "live_golden_case_count": len(golden["cases"]) if require_eligible_fixture else None,
        "live_retrieval_case_count": len(recalls) if require_eligible_fixture else None,
        "live_abstention_case_count": abstention_total if require_eligible_fixture else None,
        "offline_golden_case_count": len(golden["cases"]) if not require_eligible_fixture else None,
        "offline_retrieval_case_count": len(recalls) if not require_eligible_fixture else None,
        "offline_abstention_case_count": abstention_total if not require_eligible_fixture else None,
        "eligible_fixture_case_count": len(eligible_case_reports),
        "eligible_fixture_positive_case_count": len(eligible_recall_values),
        "eligible_fixture_hit_count": eligible_hit_count,
        "candidate_parsed_snapshot_sha256": candidate_snapshot_sha256,
        "eligible_fixture_source_snapshot_sha256": (
            parsed_snapshot_sha256(parsed_dir)
            if require_eligible_fixture and parsed_dir is not None
            else None
        ),
        "regression_case_count": len(regression_case_reports) if require_eligible_fixture else None,
        "note": "Eligible-index fixture scores use a separate temporary index and are not combined with live-index recall or MRR.",
    }

    gate_results = {}
    all_passed = True
    for metric_name, (op, threshold) in GATES.items():
        if metric_name.startswith("eligible_fixture_") and not require_eligible_fixture:
            continue
        if metric_name == "retrieval_regression_accuracy" and not require_eligible_fixture:
            continue
        val = metrics[metric_name]
        if val is None:
            ok = False
        elif op == "==":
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
        "coverage": coverage,
        "gates": gate_results,
        "cases": case_reports,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate LCC retrieval quality & enforce CI gates")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--golden", required=True, type=Path)
    parser.add_argument("--suite-mode", choices=("live", "offline"), required=True)
    parser.add_argument("--parsed-dir", type=Path, help="Parsed source snapshot used to build a live candidate index")
    parser.add_argument("--enforce-gates", action="store_true", help="Exit non-zero if any CI gate fails")
    parser.add_argument("--report-out", type=Path, default=None)
    args = parser.parse_args()
    if args.suite_mode == "live" and args.parsed_dir is None:
        parser.error("--parsed-dir is required when --suite-mode=live")

    report = evaluate(args.db, args.golden, suite_mode=args.suite_mode, parsed_dir=args.parsed_dir)
    if args.report_out:
        args.report_out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("=== LCC Retrieval CI Evaluation Report ===")
    for name, g in report["gates"].items():
        tag = "PASS" if g["passed"] else "FAIL"
        print(f"  [{tag}] {name:30s}: {g['value']}  (gate: {g['rule']})")
    coverage = report["coverage"]
    if args.suite_mode == "live":
        print(
            "Coverage: "
            f"live={coverage['live_golden_case_count']} cases "
            f"({coverage['live_retrieval_case_count']} retrieval, {coverage['live_abstention_case_count']} abstention); "
            f"regression={coverage['regression_case_count']} cases; "
            f"eligible fixture={coverage['eligible_fixture_case_count']} cases "
            f"({coverage['eligible_fixture_positive_case_count']} positive). "
            f"candidate parsed SHA-256={coverage['candidate_parsed_snapshot_sha256']}; "
            f"eligible source SHA-256={coverage['eligible_fixture_source_snapshot_sha256']}. "
            "Separate-index metrics are reported independently."
        )
    else:
        print(
            "Coverage: "
            f"offline={coverage['offline_golden_case_count']} cases "
            f"({coverage['offline_retrieval_case_count']} retrieval, {coverage['offline_abstention_case_count']} abstention)."
        )
    print(f"Overall: {'ALL GATES PASSED' if report['all_gates_passed'] else 'GATE FAILURE'}")

    if args.enforce_gates and not report["all_gates_passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
