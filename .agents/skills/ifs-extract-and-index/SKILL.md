---
name: ifs-extract-and-index
description: Runs Stage 2 extraction, Reg 121A schema/arithmetic validation, builds the hybrid borough search index via scripts/retrieval_engine.py, and enforces blocking CI quality gates via eval/eval_retrieval.py --enforce-gates.
---

# Skill: ifs-extract-and-index (Stage 2)

## Goal
Convert raw London IFS documents into schema-valid JSON, build the borough-scoped hybrid search index (`scripts/retrieval_engine.py`), and block promotion unless `eval/eval_retrieval.py --enforce-gates` passes.

## Instructions
1. Parse each changed LPA in `raw/{lpa_code}/` into `parsed/{lpa_code}.json` conforming strictly to `config/ifs_schema.json`.
2. Run deterministic schema & reconciliation validation:
   ```bash
   python scripts/extract_and_validate.py --parsed-dir parsed --schema config/ifs_schema.json --strict
   ```
3. Build the staging hybrid search index (SQLite FTS5 BM25 + semantic cosine + RRF + Danger Hotspot proximity):
   ```bash
   python scripts/retrieval_engine.py build \
     --parsed-dir parsed \
     --lpas config/london_lpas.csv \
     --hotspots config/lcc_danger_hotspots_2026.json \
     --db data/lcc_search.staging.db
   ```
4. Execute the mandatory blocking CI retrieval quality gate:
   ```bash
   python eval/eval_retrieval.py \
     --db data/lcc_search.staging.db \
     --golden eval/golden_queries.json \
     --enforce-gates
   ```
5. Only if step 4 exits `0`, atomically move `data/lcc_search.staging.db` to `data/lcc_search.db`.

## Constraints
- NEVER bypass `--enforce-gates` or edit `eval/golden_queries.json` to hide failing metrics.
- Any LPA failing arithmetic reconciliation (`> £1,000` drift) must remain quarantined (`needs_human_review: true`).
