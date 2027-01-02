"""Tests for per-borough open-data quarantine guard and strict audit isolation."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import scripts.daily_sync as daily_sync
from scripts.extract_and_validate import (
    _all_monetary_fields_withheld,
    quarantine_record_for_verification,
    validate_record,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "config" / "ifs_schema.json"


def _clean_html_lpa(raw_dir: Path, lpa_code: str, lpa_name: str, amount: float = 50000.0) -> dict:
    url = f"https://fixture.invalid/{lpa_code}/ifs.html"
    label = f"{lpa_name} Cycle Lane Contribution"
    content = f"<html><body><p>{label} £{amount:,.2f}</p></body></html>".encode("utf-8")
    doc_path = raw_dir / lpa_code / "ifs.html"
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    doc_path.write_bytes(content)
    sha = hashlib.sha256(content).hexdigest()
    local_path = f"raw/{lpa_code}/ifs.html"
    base = json.loads((REPO_ROOT / "sample_data" / "parsed" / "E09000028.json").read_text(encoding="utf-8"))
    rec = copy.deepcopy(base)
    rec["lpa_code"] = lpa_code
    rec["lpa_name"] = lpa_name
    rec["compliance_status"] = "published_on_time"
    rec["source_documents"] = [{"url": url, "file_type": "html", "sha256": sha, "local_path": local_path}]
    for section_name in ("cil_schedule_2_para_1", "s106_schedule_2_para_3"):
        sec = rec[section_name]
        for key, value in list(sec.items()):
            if isinstance(value, dict) and "amount_gbp" in value:
                value.update(amount_gbp=None, reporting_basis="not_reported", excludes_mayoral_cil=None)
                value.pop("is_derived", None)
                value.pop("derivation_note", None)
                value["citation"] = {
                    "source_url": "",
                    "page_number": None,
                    "table_ref": "Schedule 2 Summary",
                    "verbatim_row_label": None,
                }
            elif key in ("mayoral_cil_excluded_gbp", "total_unspent_borough_cil_gbp", "ncil_open_bidding_window"):
                sec[key] = None
            elif key.endswith("_gbp_citation"):
                del sec[key]
    pot = copy.deepcopy(rec["transport_and_active_travel_pots"][0])
    pot.update(
        amount_gbp=amount,
        status="unallocated",
        source_table_type="remaining_balance",
        description=f"{lpa_name} cycle lane funding",
        citation={
            "source_url": url,
            "page_number": 1,
            "table_ref": "Unspent Balance Table",
            "verbatim_row_label": label,
        },
    )
    rec["transport_and_active_travel_pots"] = [pot]
    rec["reconciliation_checks"] = {
        "arithmetic_passed": True,
        "cil_retained_sum_diff_gbp": None,
        "s106_retained_sum_diff_gbp": None,
        "needs_human_review": False,
        "flags": [],
    }
    return rec, {"url": url, "sha256": sha, "local_path": local_path, "file_type": "html"}


def test_isolate_discrepant_lpas_withholds_headlines_and_preserves_clean_lpa(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    raw_dir = tmp_path / "raw"
    parsed_dir.mkdir()
    clean_rec, clean_m = _clean_html_lpa(raw_dir, "E09000028", "Southwark")
    bad_rec, bad_m = _clean_html_lpa(raw_dir, "E09000032", "Wandsworth", amount=75000.0)
    # Inject a strict [H1.2] discrepancy (missing amount on raw page) and populated headlines.
    bad_rec["transport_and_active_travel_pots"][0]["amount_gbp"] = 99999.0
    bad_rec["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] = 123456.0
    bad_rec["cil_schedule_2_para_1"]["mayoral_cil_excluded_gbp"] = 45678.0
    bad_rec["cil_schedule_2_para_1"]["ncil_open_bidding_window"] = "Spring 2027"
    bad_rec["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"] = {
        "amount_gbp": 789000.0,
        "reporting_basis": "cumulative",
        "excludes_mayoral_cil": True,
        "citation": {
            "source_url": bad_m["url"],
            "page_number": 1,
            "table_ref": "Schedule 2",
            "verbatim_row_label": "Wandsworth Cycle Lane Contribution",
        },
    }
    (raw_dir / "manifest.json").write_text(json.dumps({"E09000028": clean_m, "E09000032": bad_m}), encoding="utf-8")
    (parsed_dir / "E09000028.json").write_text(json.dumps(clean_rec), encoding="utf-8")
    (parsed_dir / "E09000032.json").write_text(json.dumps(bad_rec), encoding="utf-8")

    isolated = daily_sync.isolate_discrepant_lpas(parsed_dir, SCHEMA_PATH, raw_dir)
    assert isolated == 1

    out_clean = json.loads((parsed_dir / "E09000028.json").read_text(encoding="utf-8"))
    out_bad = json.loads((parsed_dir / "E09000032.json").read_text(encoding="utf-8"))
    assert out_clean["reconciliation_checks"]["needs_human_review"] is False
    assert out_bad["reconciliation_checks"]["needs_human_review"] is True
    assert out_bad["reconciliation_checks"]["arithmetic_passed"] is False
    assert any(f.startswith("AUTO_QUARANTINED_FOR_VERIFICATION:") for f in out_bad["reconciliation_checks"]["flags"])
    assert out_bad["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp"] is None
    assert out_bad["cil_schedule_2_para_1"]["mayoral_cil_excluded_gbp"] is None
    assert out_bad["cil_schedule_2_para_1"]["ncil_open_bidding_window"] is None
    assert out_bad["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"]["amount_gbp"] is None
    assert out_bad["transport_and_active_travel_pots"] == []
    assert out_bad["reconciliation_checks"]["cil_retained_sum_diff_gbp"] is None
    assert out_bad["reconciliation_checks"]["s106_retained_sum_diff_gbp"] is None
    assert "total_unspent_borough_cil_gbp_citation" not in out_bad["cil_schedule_2_para_1"]
    assert "mayoral_cil_excluded_gbp_citation" not in out_bad["cil_schedule_2_para_1"]

    # CLI with --audit-strict --allow-quarantined-audit passes (0) while --strict still fails (1).
    proc_allow = subprocess.run(
        [
            sys.executable,
            "scripts/extract_and_validate.py",
            "--parsed-dir", str(parsed_dir),
            "--schema", str(SCHEMA_PATH),
            "--raw-dir", str(raw_dir),
            "--audit-strict",
            "--allow-quarantined-audit",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
    )
    assert proc_allow.returncode == 0, proc_allow.stdout + proc_allow.stderr
    assert "Flagged needs_human_review=true" in proc_allow.stdout

    proc_strict = subprocess.run(
        [
            sys.executable,
            "scripts/extract_and_validate.py",
            "--parsed-dir", str(parsed_dir),
            "--schema", str(SCHEMA_PATH),
            "--raw-dir", str(raw_dir),
            "--audit-strict",
            "--allow-quarantined-audit",
            "--strict",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
    )
    assert proc_strict.returncode == 1


@pytest.mark.parametrize("non_null_field", ["total_unspent_borough_cil_gbp", "mayoral_cil_excluded_gbp", "ncil_open_bidding_window", "s106_3i", "para_1b", "cil_diff", "s106_diff", "pots"])
def test_allow_quarantined_audit_rejects_non_null_headline_fields(
    tmp_path: Path, non_null_field: str
) -> None:
    parsed_dir = tmp_path / "parsed"
    raw_dir = tmp_path / "raw"
    parsed_dir.mkdir()
    rec, entry = _clean_html_lpa(raw_dir, "E09000032", "Wandsworth")
    orig_pots = copy.deepcopy(rec["transport_and_active_travel_pots"])
    quarantine_record_for_verification(rec, ["[H1.2] discrepancy"])
    if non_null_field == "pots":
        rec["transport_and_active_travel_pots"] = orig_pots
    elif non_null_field == "cil_diff":
        rec["reconciliation_checks"]["cil_retained_sum_diff_gbp"] = 123.0
    elif non_null_field == "s106_diff":
        rec["reconciliation_checks"]["s106_retained_sum_diff_gbp"] = 456.0
    elif non_null_field == "para_1b":
        rec["cil_schedule_2_para_1"]["para_1b_receipts_in_year"].update(
            amount_gbp=100.0,
            reporting_basis="in_year",
            excludes_mayoral_cil=True,
            citation={"source_url": entry["url"], "page_number": 1, "table_ref": "T", "verbatim_row_label": "Row"},
        )
    elif non_null_field == "s106_3i":
        rec["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"].update(
            amount_gbp=100.0,
            reporting_basis="cumulative",
            citation={"source_url": entry["url"], "page_number": 1, "table_ref": "T", "verbatim_row_label": "Row"},
        )
    elif non_null_field == "ncil_open_bidding_window":
        rec["cil_schedule_2_para_1"][non_null_field] = "Open"
    else:
        rec["cil_schedule_2_para_1"][non_null_field] = 100.0
    (raw_dir / "manifest.json").write_text(json.dumps({"E09000032": entry}), encoding="utf-8")
    (parsed_dir / "E09000032.json").write_text(json.dumps(rec), encoding="utf-8")
    assert _all_monetary_fields_withheld(rec) is False

    if non_null_field in ("total_unspent_borough_cil_gbp", "mayoral_cil_excluded_gbp", "s106_3i", "para_1b"):
        proc = subprocess.run(
            [
                sys.executable,
                "scripts/extract_and_validate.py",
                "--parsed-dir", str(parsed_dir),
                "--schema", str(SCHEMA_PATH),
                "--raw-dir", str(raw_dir),
                "--audit-strict",
                "--allow-quarantined-audit",
            ],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
        )
        assert proc.returncode == 1


def test_isolate_discrepant_lpas_fails_closed_on_hard_errors_and_wholesale_quarantine(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    raw_dir = tmp_path / "raw"
    parsed_dir.mkdir()
    clean_rec, clean_m = _clean_html_lpa(raw_dir, "E09000028", "Southwark")
    mcil_rec, mcil_m = _clean_html_lpa(raw_dir, "E09000032", "Wandsworth")
    mcil_rec["transport_and_active_travel_pots"][0]["description"] = "Mayoral CIL Crossrail payment"
    (raw_dir / "manifest.json").write_text(json.dumps({"E09000028": clean_m, "E09000032": mcil_m}), encoding="utf-8")
    (parsed_dir / "E09000028.json").write_text(json.dumps(clean_rec), encoding="utf-8")
    (parsed_dir / "E09000032.json").write_text(json.dumps(mcil_rec), encoding="utf-8")

    with pytest.raises(RuntimeError, match="base schema/MCIL/citation validation"):
        daily_sync.isolate_discrepant_lpas(parsed_dir, SCHEMA_PATH, raw_dir)

    # missing_2025_26 fabricated figure must also fail closed.
    mcil_rec["transport_and_active_travel_pots"][0]["description"] = "clean"
    missing_bad = copy.deepcopy(mcil_rec)
    missing_bad["lpa_code"] = "E09000009"
    missing_bad["compliance_status"] = "missing_2025_26"
    (parsed_dir / "E09000032.json").unlink()
    (parsed_dir / "E09000009.json").write_text(json.dumps(missing_bad), encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing_2025_26"):
        daily_sync.isolate_discrepant_lpas(parsed_dir, SCHEMA_PATH, raw_dir)

    # Zero clean unquarantined published LPAs must refuse wholesale quarantine even with valid missing/quarantined records.
    (parsed_dir / "E09000009.json").unlink()
    valid_missing = json.loads((REPO_ROOT / "parsed" / "E09000009.json").read_text(encoding="utf-8"))
    (parsed_dir / "E09000009.json").write_text(json.dumps(valid_missing), encoding="utf-8")
    prev_q, prev_q_m = _clean_html_lpa(raw_dir, "E09000033", "Westminster")
    prev_q["reconciliation_checks"]["needs_human_review"] = True
    (parsed_dir / "E09000033.json").write_text(json.dumps(prev_q), encoding="utf-8")
    (raw_dir / "manifest.json").write_text(json.dumps({"E09000028": clean_m, "E09000033": prev_q_m}), encoding="utf-8")
    clean_rec["transport_and_active_travel_pots"][0]["amount_gbp"] = 99999.0
    (parsed_dir / "E09000028.json").write_text(json.dumps(clean_rec), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Zero LPAs passed strict audit"):
        daily_sync.isolate_discrepant_lpas(parsed_dir, SCHEMA_PATH, raw_dir)
    (parsed_dir / "E09000033.json").unlink()

    # Original record base-validation failure in a headline must fail closed before quarantine clears it.
    (parsed_dir / "E09000009.json").unlink()
    bad_hl_rec, bad_hl_m = _clean_html_lpa(raw_dir, "E09000032", "Wandsworth")
    bad_hl_rec["s106_schedule_2_para_3"]["para_3i_total_retained_end_of_year"] = {
        "amount_gbp": 12345.0,
        "reporting_basis": "cumulative",
        "excludes_mayoral_cil": True,
        "citation": {"source_url": "", "page_number": None, "table_ref": "T", "verbatim_row_label": None},
    }
    (raw_dir / "manifest.json").write_text(json.dumps({"E09000032": bad_hl_m}), encoding="utf-8")
    (parsed_dir / "E09000028.json").unlink()
    (parsed_dir / "E09000032.json").write_text(json.dumps(bad_hl_rec), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Original record .* failed base schema/MCIL/citation validation"):
        daily_sync.isolate_discrepant_lpas(parsed_dir, SCHEMA_PATH, raw_dir)


def test_allow_quarantined_audit_requires_auto_tag_and_wires_only_when_strict(tmp_path: Path) -> None:
    parsed_dir = tmp_path / "parsed"
    raw_dir = tmp_path / "raw"
    parsed_dir.mkdir()
    rec, entry = _clean_html_lpa(raw_dir, "E09000032", "Wandsworth")
    quarantine_record_for_verification(rec, ["[H1.2] discrepancy"])
    # Even with AUTO_QUARANTINED_FOR_VERIFICATION and all money cleared, source-integrity errors MUST fail closed.
    rec["source_documents"][0]["sha256"] = "0" * 64
    (raw_dir / "manifest.json").write_text(json.dumps({"E09000032": entry}), encoding="utf-8")
    (parsed_dir / "E09000032.json").write_text(json.dumps(rec), encoding="utf-8")

    proc_sha = subprocess.run(
        [
            sys.executable,
            "scripts/extract_and_validate.py",
            "--parsed-dir", str(parsed_dir),
            "--schema", str(SCHEMA_PATH),
            "--raw-dir", str(raw_dir),
            "--audit-strict",
            "--allow-quarantined-audit",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
    )
    assert proc_sha.returncode == 1

    # Restore matching SHA-256 and confirm a quarantined record with valid source metadata passes --allow-quarantined-audit.
    rec["source_documents"][0]["sha256"] = entry["sha256"]
    (parsed_dir / "E09000032.json").write_text(json.dumps(rec), encoding="utf-8")
    proc_clean = subprocess.run(
        [
            sys.executable,
            "scripts/extract_and_validate.py",
            "--parsed-dir", str(parsed_dir),
            "--schema", str(SCHEMA_PATH),
            "--raw-dir", str(raw_dir),
            "--audit-strict",
            "--allow-quarantined-audit",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
    )
    assert proc_clean.returncode == 0, proc_clean.stdout + proc_clean.stderr

    cache = tmp_path / "cache.json"
    cache.write_text("{}", encoding="utf-8")
    strict_cmds = daily_sync.build_stage2_validation_commands(
        parsed_dir, raw_dir, cache, require_raw_audit=True, allow_quarantined_audit=True
    )
    assert "--audit-strict" in strict_cmds[0][0]
    assert "--allow-quarantined-audit" in strict_cmds[0][0]
    non_strict_cmds = daily_sync.build_stage2_validation_commands(
        parsed_dir, raw_dir, cache, require_raw_audit=False, allow_quarantined_audit=True
    )
    assert "--allow-quarantined-audit" not in non_strict_cmds[0][0]
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert validate_record(rec, schema, audit_strict=False)[0] is True
