"""Exercise the real promotion pipeline against synthetic, hash-pinned sources."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_real_gates_promote_a_synthetic_snapshot(tmp_path: Path) -> None:
    """Use all 35 authorities and the real canonical retrieval suite, never live sources."""
    for name in ("scripts", "config", "eval", "parsed", "data", "sample_data"):
        shutil.copytree(REPO_ROOT / name, tmp_path / name)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    manifest = {}
    for path in sorted((tmp_path / "parsed").glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        code = record["lpa_code"]
        if record.get("compliance_status") == "missing_2025_26":
            continue
        url = f"https://fixture.invalid/{code}/synthetic.html"
        rows = [f"Synthetic test source for {code}"]
        for section_name in ("cil_schedule_2_para_1", "s106_schedule_2_para_3"):
            section = record[section_name]
            for key, value in list(section.items()):
                if isinstance(value, dict) and "amount_gbp" in value:
                    value.update(amount_gbp=None, reporting_basis="not_reported", excludes_mayoral_cil=None)
                    value.pop("is_derived", None)
                    value.pop("derivation_note", None)
                    value["citation"] = {"source_url": "", "page_number": None,
                                         "table_ref": "Schedule 2 Summary", "verbatim_row_label": None}
                elif key in ("mayoral_cil_excluded_gbp", "total_unspent_borough_cil_gbp"):
                    section[key] = None
                elif key.endswith("_gbp_citation"):
                    del section[key]
        checks = record["reconciliation_checks"]
        checks["cil_retained_sum_diff_gbp"] = checks["s106_retained_sum_diff_gbp"] = None
        # Skip only the two source-hash-pinned City S106 rows when synthesizing fixture URLs/HTML.
        if code == "E09000001":
            from scripts.city_s106_exception import is_verified_city_s106_spend
            docs = record.get("source_documents") or []
            record["transport_and_active_travel_pots"] = [
                p for p in record.get("transport_and_active_travel_pots", [])
                if not is_verified_city_s106_spend(code, docs, p)
            ]
        for index, pot in enumerate(record.get("transport_and_active_travel_pots", [])):
            citation = pot["citation"]
            label = re.sub(r"\[[^]]*\]", "", str(citation.get("verbatim_row_label") or "")).strip()
            if not pot.get("lat") and not pot.get("lon"):
                label += f" fixture row {index + 1}"
            citation.update(source_url=url, page_number=1, table_ref="Synthetic fixture table", verbatim_row_label=label)
            pot["source_table_type"] = {
                "unallocated": "remaining_balance", "allocated_unspent": "remaining_balance",
                "spent_in_year": "in_year_spend", "secured_not_received": "secured_agreement",
                "unverified": "gross_allocation",
            }[pot["status"]]
            rows.append(f"{label} £{float(pot['amount_gbp']):,.2f} | synthetic row terminator")
        content = ("<html><body>" + "".join(f"<p>{html.escape(row)}</p>" for row in rows) + "</body></html>").encode()
        doc = raw_dir / code / "synthetic.html"
        doc.parent.mkdir()
        doc.write_bytes(content)
        sha = hashlib.sha256(content).hexdigest()
        local_path = f"raw/{code}/synthetic.html"
        record["source_documents"] = [{"url": url, "file_type": "html", "sha256": sha, "local_path": local_path}]
        manifest[code] = {"url": url, "sha256": sha, "local_path": local_path, "file_type": "html"}
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    db = tmp_path / "data/lcc_search.db"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    env = dict(os.environ, PYTHONUTF8="1")
    run = subprocess.run(
        [sys.executable, "-X", "utf8", "scripts/daily_sync.py"], cwd=tmp_path,
        env=env, text=True, capture_output=True, timeout=90,
    )
    assert run.returncode == 0, run.stdout + "\n" + run.stderr
    assert "Validated 35 LPA files: 35 passed, 0 failed" in run.stdout
    assert "Verified 100% geocode cache provenance" in run.stdout
    assert "Overall: ALL GATES PASSED" in run.stdout
    assert hashlib.sha256(db.read_bytes()).hexdigest() != before
    assert not any(Path(str(db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_quarantined_lpas_keep_positive_queries_in_isolated_fixtures(tmp_path: Path) -> None:
    """Keep positive regressions for live-quarantined records without unquarantining production."""
    from scripts.retrieval_engine import LCCRetrievalEngine, build_index

    fixture_parsed = tmp_path / "parsed"
    fixture_parsed.mkdir()
    for code in ("E09000001", "E09000005", "E09000032"):
        record = json.loads((REPO_ROOT / "parsed" / f"{code}.json").read_text(encoding="utf-8"))
        # The live golden suite separately asserts abstention. This isolated index exercises
        # retrieval on the same source-backed records before their production quarantine.
        record["reconciliation_checks"]["needs_human_review"] = False
        (fixture_parsed / f"{code}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    db_path = tmp_path / "isolated-retrieval.db"
    build_index(
        fixture_parsed,
        REPO_ROOT / "config" / "london_lpas.csv",
        REPO_ROOT / "config" / "lcc_danger_hotspots_2026.json",
        db_path,
    )
    engine = LCCRetrievalEngine(db_path)
    cases = (
        (
            "L03_wandsworth_bridge_cycleways",
            "Wandsworth Bridge Cycleways funding",
            "Wandsworth",
            None,
            "E09000032",
            "E09000032-POT-001",
            None,
        ),
        (
            "L04_wandsworth_tooting_hotspot_area",
            "Totterdown Street pedestrianisation Tooting Triangle",
            "Wandsworth",
            None,
            "E09000032",
            "E09000032-POT-005",
            None,
        ),
        (
            "L05_wandsworth_inferred_bike_hangars",
            "Show me Wandsworth WESS Bike Hangars CIL funding",
            None,
            None,
            "E09000032",
            "E09000032-POT-003",
            None,
        ),
        (
            "L06_city_new_bridge_hotspot_proximity",
            "New Bridge Street Fleet House cycling parking near hotspot",
            "City of London",
            150,
            "E09000001",
            "E09000001-POT-020",
            None,
        ),
        (
            "L07_brent_grand_union_canal_bridge",
            "Grand Union Canal Bridge Alperton SCIL",
            "Brent",
            None,
            "E09000005",
            "E09000005-POT-001",
            "unverified",
        ),
    )
    try:
        for case_id, query, borough, max_hotspot_dist_m, expected_lpa, expected_pot, status in cases:
            result = engine.search(
                query=query,
                borough=borough,
                max_hotspot_dist_m=max_hotspot_dist_m,
                status=status,
                top_k=5,
            )
            assert result["lpa_code"] == expected_lpa, case_id
            assert not result["abstained"], case_id
            assert expected_pot in {hit["pot_id"] for hit in result["results"]}, case_id
    finally:
        engine.close()
