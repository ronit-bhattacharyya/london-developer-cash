# AGENTS.md — London Developer Cash Tracker & Search Engine (LCC Pro Bono)

## Mission
Operate an **audit-grade, daily-updated London developer cash tracker and intelligent borough search engine** for local **London Cycling Campaign (LCC)** borough groups across all **35 London Local Planning Authorities (LPAs)** (32 boroughs + City of London + OPDC + LLDC legacy check) for **2025/26** onward.

Local LCC coordinators must be able to search their borough in natural language (e.g. *"unspent cycling S106 near Old Kent Road expiring before 2028"* or *"open Neighbourhood CIL pots in Wandsworth"*) and receive **zero-hallucination, citation-backed results** joined to **LCC Danger Hotspots** and **Stats19 (2021–2025)** cycling collisions.

---

## Engineering Principle: Verify First, Don't Assume
1. **Check live sources, never stale priors or memory:** Never assume external facts from training data or recollection — including council IFS URLs, reporting periods, AI model IDs/capabilities/pricing, API flags, CLI syntax, package versions, or cloud quotas. Always verify against authoritative live sources (`raw/{lpa_code}/*`, `gcloud help <leaf>`, live API/HTTP responses, or live web search) *before* proposing or implementing.
2. **Compute and inspect — never eyeball:** Never hand-sum GBP figures or assume a config, deploy, or IAM change took effect. Compute aggregates programmatically from `parsed/*.json` / `data/lcc_search.db`, inspect raw PDF pages verbatim, and probe live endpoints (e.g., confirming `HTTP 403` after locking down a service or checking rendered tiles in the browser).
3. **Fail closed on uncertainty:** When a primary source is missing, ambiguous, or contradicts itself, record `null` / `"not_reported"`, flag `needs_human_review: true`, and surface the discrepancy rather than filling gaps with assumptions.

---

## Hard Audit Rules (Non-Negotiable)
1. **Zero unverified numbers:** Every GBP figure in `/parsed/{lpa_code}.json` and every search result returned by `scripts/retrieval_engine.py` MUST include `source_url`, `page_number`, and `verbatim_row_label`. Never estimate or interpolate missing figures—record `null` and `reporting_basis: "not_reported"`.
2. **Strip Mayoral CIL (MCIL1/MCIL2):** Mayoral CIL is collected for TfL/Elizabeth Line and is NOT spendable by boroughs. Record it only in `mayoral_cil_excluded_gbp` and exclude it from all searchable spendable pots.
3. **Separate `in_year` vs `cumulative`:** Tag `reporting_basis` on every monetary field; never sum mixed bases.
4. **Prevent MDC double-counting:**
   - **OPDC (`MDC-OPDC`)** overlaps Brent, Ealing, and Hammersmith & Fulham—tag overlapping pots explicitly.
   - **LLDC (`MDC-LLDC`)** returned town planning powers to Hackney, Newham, Tower Hamlets, and Waltham Forest in December 2024—inspect residual transfer annexes only.
5. **Fail-Closed CI Gate (No Broken Index Promotion):** Stage 2 MUST build the hybrid search index via `scripts/retrieval_engine.py` AND pass `python eval/eval_retrieval.py --enforce-gates` (exit code `0`) before any parsed update, daily tracker snapshot, or search index is promoted to `data/lcc_search.db` or deployed to `/web`.

---

## Antigravity Project Structure
```text
/
├── AGENTS.md                                      # Always-on swarm orchestrator contract
├── .agents/
│   ├── rules/audit-guardrails.md                  # Always-on citation & reconciliation rules
│   └── skills/
│       ├── ifs-harvest/SKILL.md                   # Stage 1 daily/parallel harvester skill
│       ├── ifs-extract-and-index/SKILL.md         # Stage 2 extract + retrieval_engine + CI gate
│       └── borough-search-api/SKILL.md            # Stage 3/4 geospatial join + FastAPI + Next.js
├── .github/workflows/daily_refresh.yml            # Daily 06:00 UTC tracker refresh & blocking CI gate
├── config/
│   ├── london_lpas.csv                            # 35-LPA manifest (4 live 2025/26 smoke-test URLs)
│   ├── ifs_schema.json                            # Strict JSON Schema (CIL Reg 121A Schedule 2)
│   └── lcc_danger_hotspots_2026.json              # Verified LCC Top 10 Danger Hotspots (2021-2025)
├── scripts/
│   ├── extract_and_validate.py                    # Schema + Reg 121A arithmetic reconciliation gate
│   ├── retrieval_engine.py                        # Hybrid SQLite FTS5 (BM25) + semantic cosine + RRF
│   └── daily_sync.py                              # Incremental daily crawler + atomic index swap
├── eval/
│   ├── golden_queries.json                        # Borough isolation, citation, MCIL & hotspot tests
│   └── eval_retrieval.py                          # --enforce-gates CI evaluator (blocking)
├── api/main.py                                    # FastAPI borough search, changelog & FOI generator
├── web/                                           # Next.js 15 + MapLibre GL JS search & tracker UI
├── sample_data/parsed/                            # Seed fixtures for immediate local & CI smoke test
├── raw/{lpa_code}/                                # Downloaded PDFs/DOCX/XLSX/CSVs + SHA-256 manifest
├── parsed/{lpa_code}.json                         # Validated structured extractions
└── data/                                          # Built SQLite hybrid index + daily changelog JSON
```

---

## Swarm Roles & Parallel Execution Plan

### Stage 1: Harvester Swarm (`7 parallel browser agents`, 5 LPAs per worker — Skill: `ifs-harvest`)
- **Input:** `config/london_lpas.csv`
- **Execution:**
  1. Download live **2025/26 Infrastructure Funding Statements (IFS)**, companion S106 drawdown appendices, and MHCLG CSVs (`developer-agreement*.csv`) into `/raw/{lpa_code}/`.
  2. On daily runs (`scripts/daily_sync.py`), compare HTTP `ETag`, `Last-Modified`, and file `SHA-256` against `raw/manifest.json`—only re-queue LPAs whose documents changed or newly appeared.
  3. If an LPA has not published its 2025/26 IFS past 31 December 2026, set `compliance_status: "missing_2025_26"` and trigger an FOI draft.

### Stage 2: Audit-Grade Extractor, Hybrid Index Build & CI Gate (`Python worker pool` — Skill: `ifs-extract-and-index`)
- **Input:** `/raw/{lpa_code}/*`, `config/ifs_schema.json`, `config/lcc_danger_hotspots_2026.json`
- **Execution (ALL 4 sub-steps are mandatory and sequential per batch):**
  1. **Deterministic Parse & Structured Extraction:** Extract tables via `pdfplumber`/`pypdf` (PDF), `python-docx` (DOCX), and `openpyxl`/`pandas` (XLSX/CSV) into `/parsed/{lpa_code}.json`, strictly isolating `cycling_active_travel`, `healthy_streets_public_realm`, `highways_junctions`, `cycle_parking_hangars`, and `ward_ncil_general` pots while stripping Mayoral CIL.
  2. **Schema & Arithmetic Reconciliation Gate:**
     ```bash
     python scripts/extract_and_validate.py --parsed-dir parsed --schema config/ifs_schema.json --strict
     ```
     Any LPA with arithmetic drift `> £1,000` or missing citations is flagged `needs_human_review: true` and quarantined from auto-promotion.
  3. **Wire `retrieval_engine.py` (Build Staging Hybrid Index):**
     Build the borough-partitioned **SQLite FTS5 (BM25) + TF-IDF/Gemini semantic vector + Reciprocal Rank Fusion (RRF)** index into a staging database (`data/lcc_search.staging.db`), computing Haversine proximity to `config/lcc_danger_hotspots_2026.json` and clawback urgency scores:
     ```bash
     python scripts/retrieval_engine.py build        --parsed-dir parsed        --lpas config/london_lpas.csv        --hotspots config/lcc_danger_hotspots_2026.json        --db data/lcc_search.staging.db
     ```
  4. **Wire `eval_retrieval.py --enforce-gates` (Blocking CI Quality Gate):**
     Run the golden retrieval evaluation suite against the staging index BEFORE atomic swap to production:
     ```bash
     python eval/eval_retrieval.py        --db data/lcc_search.staging.db        --golden eval/golden_queries.json        --enforce-gates
     ```
     **Enforced CI Thresholds (non-zero exit blocks promotion & PR merge):**
     - `borough_isolation_precision == 1.00` (zero cross-borough result leakage)
     - `citation_completeness == 1.00` (every hit has `source_url`, `page_number`, `verbatim_row_label`)
     - `mayoral_cil_contamination == 0.00` (zero MCIL rows surfaced as spendable borough cash)
     - `abstention_accuracy == 1.00` (missing 2025/26 LPAs trigger FOI alert, never fabricated figures)
     - `recall_at_5 >= 0.90` and `mrr >= 0.85`
     - `p95_latency_ms <= 150.0`
  5. **Atomic Promotion:** Only after `--enforce-gates` exits `0`, atomically promote `data/lcc_search.staging.db` -> `data/lcc_search.db` and append diffs to `data/daily_changelog.json`.

### Stage 3: Geospatial Enrichment & Search API (`1 backend agent` — Skill: `borough-search-api`)
- Geocode site postcodes (`postcodes.io`) and ward centroids; serve `api/main.py` (FastAPI) over `data/lcc_search.db` with endpoints for natural-language borough search (`POST /api/search`), borough scorecard (`GET /api/boroughs`), daily tracker diffs (`GET /api/changes`), and instant FOI letters (`GET /api/boroughs/{lpa_code}/foi`).

### Stage 4: Daily Tracker & Borough Search UI (`1 frontend agent` — Skill: `borough-search-api`)
- Run `/web` (Next.js 15 + TypeScript + Tailwind + MapLibre GL JS) connected to `api/main.py`.
- Local LCC teams pick their borough, ask plain-English funding questions, filter by stream/status/clawback window, inspect exact PDF citations in a slide-over drawer, and copy councillor questions or FOI drafts in one click.

---

## Quickstart Smoke Test (Run First)
1. **Verify Stage 2 Pipeline on Seed Fixtures (Immediate, Offline):**
   ```bash
   python scripts/extract_and_validate.py --parsed-dir sample_data/parsed --schema config/ifs_schema.json --raw-dir sample_data/raw
   python scripts/retrieval_engine.py build --parsed-dir sample_data/parsed --lpas config/london_lpas.csv --hotspots config/lcc_danger_hotspots_2026.json --raw-dir sample_data/raw --db data/lcc_search.staging.db
   python eval/eval_retrieval.py --db data/lcc_search.staging.db --golden eval/golden_queries_fixtures.json --enforce-gates
   ```
   The seed corpus pins its own source bytes under `sample_data/raw/`; `raw/*/` (live council documents) is gitignored and must be re-fetched. If you change a seed record's citations, run `python scripts/build_fixture_sources.py` to regenerate its pinned source and re-pin the checksum (CI runs the same script with `--check`).
2. **Verify Live 4-LPA Smoke Test (`E09000001`, `E09000006`, `E09000011`, `MDC-OPDC`):**
   Run Stage 1 + Stage 2 on the 4 pre-seeded live 2025/26 URLs in `config/london_lpas.csv`, pass `--enforce-gates`, then fan out to all 35 LPAs.
