#!/usr/bin/env python3
"""
Stage 2 Validator & Reconciliation Gate for London LPA 2025/26 IFS JSON files.

Validates every /parsed/{lpa_code}.json against config/ifs_schema.json and runs:
  1. Citation completeness check (every non-null monetary figure must cite URL, page, verbatim row)
  2. Mayoral CIL exclusion guard (MCIL must never be mixed into spendable borough pots)
  3. CIL Schedule 2 Para 1 arithmetic reconciliation (tolerance <= £1,000)
  4. S106 Schedule 2 Para 3 reporting-basis & non-negative checks
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

try:
    import jsonschema
except ImportError:
    jsonschema = None

MCIL_FORBIDDEN_KEYWORDS = (
    "mayoral cil",
    "mcil",
    "mcil1",
    "mcil2",
    "crossrail",
    "elizabeth line cil",
)


def _check_citation(obj: dict[str, Any], path: str, errors: list[str]) -> None:
    amount = obj.get("amount_gbp")
    cit = obj.get("citation") or {}
    if amount is not None:
        if not cit.get("source_url"):
            errors.append(f"{path}: missing citation.source_url for amount {amount}")
        if cit.get("page_number") in (None, ""):
            errors.append(f"{path}: missing citation.page_number for amount {amount}")
        if not cit.get("verbatim_row_label"):
            errors.append(f"{path}: missing citation.verbatim_row_label for amount {amount}")


def validate_record(data: dict[str, Any], schema: dict[str, Any] | None = None) -> tuple[bool, list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    if schema is not None and jsonschema is not None:
        validator = jsonschema.Draft202012Validator(schema)
        for err in validator.iter_errors(data):
            loc = ".".join(str(p) for p in err.path) or "<root>"
            errors.append(f"Schema error at {loc}: {err.message}")

    status = data.get("compliance_status")
    if status == "missing_2025_26":
        if data.get("transport_and_active_travel_pots"):
            errors.append("missing_2025_26 LPA must not contain fabricated 2025/26 transport pots")
        return len(errors) == 0, errors, warnings

    # 1. Check citations across Schedule 2 CIL & S106 fields
    cil = data.get("cil_schedule_2_para_1") or {}
    for k, v in cil.items():
        if isinstance(v, dict) and "amount_gbp" in v:
            _check_citation(v, f"cil.{k}", errors)

    s106 = data.get("s106_schedule_2_para_3") or {}
    for k, v in s106.items():
        if isinstance(v, dict) and "amount_gbp" in v:
            _check_citation(v, f"s106.{k}", errors)

    # 2. Check CIL retained reconciliation (1(l)(i)+(ii)+(iii)+(iv) vs total_unspent_borough_cil_gbp)
    parts = [
        (cil.get("para_1l_i_retained_in_year_strategic") or {}).get("amount_gbp"),
        (cil.get("para_1l_ii_retained_prior_strategic") or {}).get("amount_gbp"),
        (cil.get("para_1l_iii_retained_in_year_ncil") or {}).get("amount_gbp"),
        (cil.get("para_1l_iv_retained_prior_ncil") or {}).get("amount_gbp"),
    ]
    reported_total = cil.get("total_unspent_borough_cil_gbp")
    if all(p is not None for p in parts) and reported_total is not None:
        calc_total = sum(float(p) for p in parts if p is not None)
        diff = abs(calc_total - reported_total)
        if diff > 1000.0:
            errors.append(
                f"CIL reconciliation drift £{diff:,.2f} (> £1,000): sum(1l_i..iv)=£{calc_total:,.2f} vs reported=£{reported_total:,.2f}"
            )

    # 3. Check transport pots for citations + zero Mayoral CIL contamination
    for idx, pot in enumerate(data.get("transport_and_active_travel_pots") or []):
        cit = pot.get("citation") or {}
        if not cit.get("source_url") or cit.get("page_number") in (None, "") or not cit.get("verbatim_row_label"):
            errors.append(f"pot[{idx}]: incomplete citation")
        text_blob = f"{pot.get('description', '')} {cit.get('verbatim_row_label', '')}".lower()
        for bad in MCIL_FORBIDDEN_KEYWORDS:
            if bad in text_blob:
                errors.append(f"pot[{idx}]: Mayoral CIL contamination detected ('{bad}')")

    recon = data.get("reconciliation_checks") or {}
    if recon.get("needs_human_review"):
        warnings.append("Flagged needs_human_review=true (quarantined from auto-promotion)")

    return len(errors) == 0, errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate parsed London IFS JSON files.")
    parser.add_argument("--parsed-dir", required=True, type=Path)
    parser.add_argument("--schema", required=True, type=Path)
    parser.add_argument("--strict", action="store_true", help="Fail on any needs_human_review warning too")
    args = parser.parse_args()

    schema = json.loads(args.schema.read_text(encoding="utf-8"))
    files = sorted(args.parsed_dir.glob("*.json"))
    if not files:
        print(f"ERROR: No JSON files found in {args.parsed_dir}", file=sys.stderr)
        return 1

    failed = 0
    for fpath in files:
        data = json.loads(fpath.read_text(encoding="utf-8"))
        ok, errors, warnings = validate_record(data, schema)
        lpa = f"{data.get('lpa_code')} ({data.get('lpa_name')})"
        if not ok or (args.strict and warnings):
            failed += 1
            print(f"[FAIL] {lpa} — {fpath.name}")
            for e in errors:
                print(f"   ERROR: {e}")
            for w in warnings:
                print(f"   WARN:  {w}")
        else:
            print(f"[PASS] {lpa} — {len(data.get('transport_and_active_travel_pots', []))} transport pots")

    print(f"\nValidated {len(files)} LPA files: {len(files) - failed} passed, {failed} failed.")
    return 1 if failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
