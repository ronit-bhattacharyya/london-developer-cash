---
name: ifs-extract-and-index
description: Runs Stage 2 extraction, Reg 121A schema/arithmetic validation, builds the hybrid borough search index via scripts/retrieval_engine.py, and enforces blocking CI quality gates via eval/eval_retrieval.py --enforce-gates.
---

# Skill: ifs-extract-and-index (Stage 2)

## Goal
Convert raw London IFS documents (`raw/{lpa_code}/*`) into audit-grade JSON (`parsed/{lpa_code}.json`), verify raw-document and geocode-cache provenance, build the borough-scoped hybrid search index (`scripts/retrieval_engine.py`), and block promotion unless `eval/eval_retrieval.py --enforce-gates` exits `0`.

## Mandatory Audit Extraction Rules (Preventing All 8 RCA Defect Classes)
1. **Programmatic Raw-Table Row Summation (RCA-1):**
   - Never eyeball totals or rely solely on JSON self-consistency. Programmatically sum every extracted source table's rows and compare against the printed table Total and Schedule 2 headline figures.
   - Verify statutory Reg 121A bounds: `para_1g_iii <= 5% * para_1b` (with at most £1 rounding tolerance, and never `5% BCIL + 4% MCIL`, RCA-5), `para_1g_iii <= para_1e`, and `(1l_i + 1l_iii) <= para_1b + £1,000`.
   - Any arithmetic drift `> £1,000` or internal council contradiction (e.g., `£0.00` retained S106 alongside `£13m` unallocated) MUST set `reconciliation_checks.needs_human_review: true` with an explicit explanation in `reconciliation_checks.flags`.
2. **`in_year` vs `cumulative` Basis Discipline (RCA-2):**
   - Inspect the exact Schedule 2 row/table wording for `para_1f_allocated_not_spent` and `para_3e_allocated_not_spent`.
   - If the council reports *"allocated during the reported year / in 2025/26 and not spent"* or *"Of this amount £X was not spent during the reported year"*, tag `reporting_basis: "in_year"` (only use `"cumulative"` when the source covers all collection years, e.g., *"whenever collected"* or year-end balance across all prior years).
   - Never sum an `in_year` figure with a `cumulative` figure.
3. **Fail-Closed `null` Rule — Zero Proxy Substitution (RCA-3):**
   - When a Schedule 2 slot is omitted, unsplit, or printed `"N/A"` / `"None"` where not applicable (e.g., parish Reg 59E recoveries in non-parished London boroughs), record `amount_gbp: null` and `reporting_basis: "not_reported"`.
   - NEVER copy `para_3e -> para_3i`, `para_1f -> total_unspent_borough_cil_gbp`, gross `80%` annual CIL income into `para_1l_i`, or SCIL-only spend into total `para_1e`.
4. **Pot Lifecycle Separation & `source_table_type` Tagging (RCA-4):**
   - Populate `source_table_type` (`remaining_balance`, `gross_allocation`, `in_year_receipts`, `in_year_spend`, `secured_agreement`, `narrative_example`) on every entry in `transport_and_active_travel_pots[]`.
   - Only genuine year-end unspent balances (`remaining_balance`) belong in `unallocated` / `allocated_unspent` without caveat. Do not mix narrative case-study callouts with borough-wide aggregate covenant tables, and cross-check allocations vs expenditure tables so spent projects are never listed as unspent.
5. **100% Verbatim Citations & DOCX `<w:tbl>` Page Breaks (RCA-7):**
   - Keep `citation.verbatim_row_label` 100% verbatim from the primary document—never embed `[NOTE: ...]`, formulas, or editorial commentary inside `verbatim_row_label`.
   - Whenever `amount_gbp` is derived by summing/subtracting printed figures, set `is_derived: true` and document the exact formula and printed components in `derivation_note`.
   - **DOCX Pagination Rule:** When citing page numbers in `.docx` files, traverse OOXML `word/document.xml` in document order and count `<w:lastRenderedPageBreak/>` and `<w:br w:type="page"/>` inside `<w:tbl>` (tables/rows/cells) as well as `<w:p>`, deduplicating adjacent explicit + rendered breaks on the same page boundary.
6. **Constrained Geocoding & 100% Cache Provenance (RCA-6):**
   - Geocode only via `scripts/geocode_pots.py` (Tier 1 `postcodes.io`; Tier 2 Nominatim `limit=5` with civic/street OSM `class`/`type` allowlist, rejecting commercial `shop`/`office`/`amenity`/`tourism` POIs, `"A / B"` multi-neighbourhood slash queries, and `>500m` intra-borough street collisions).

## Sequential Stage 2 Execution & Second-Pass Verification
1. Parse each changed LPA in `raw/{lpa_code}/` into `parsed/{lpa_code}.json` conforming strictly to `config/ifs_schema.json`.
2. **Second-Pass Adversarial Raw-Document & Schema Gate:**
   ```bash
   python scripts/extract_and_validate.py \
     --parsed-dir parsed \
     --schema config/ifs_schema.json \
     --raw-dir raw \
     --audit-strict
   ```
3. **Verify 100% Geocode Cache Provenance:**
   ```bash
   python scripts/geocode_pots.py --parsed-dir parsed --cache data/geocode_cache.json --verify-cache
   ```
4. **Build Staging Hybrid Search Index:**
   ```bash
   python scripts/retrieval_engine.py build \
     --parsed-dir parsed \
     --lpas config/london_lpas.csv \
     --hotspots config/lcc_danger_hotspots_2026.json \
     --db data/lcc_search.staging.db
   ```
5. **Execute Blocking CI Retrieval Quality Gate:**
   ```bash
   python eval/eval_retrieval.py \
     --db data/lcc_search.staging.db \
     --golden eval/golden_queries.json \
     --enforce-gates
   ```
6. Only if steps 2–5 exit `0`, atomically promote `data/lcc_search.staging.db` to `data/lcc_search.db`.

## Constraints
- NEVER bypass `--enforce-gates` or edit `eval/golden_queries.json` to hide failing metrics.
- Any LPA failing arithmetic reconciliation (`> £1,000` drift) must remain quarantined (`needs_human_review: true`).
