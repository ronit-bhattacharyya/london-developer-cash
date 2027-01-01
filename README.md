# London Developer Cash Tracker & Borough Search Engine

An audit-grade, citation-backed search engine and daily tracker built for local **London Cycling Campaign (LCC)** borough groups to uncover unspent **Borough CIL**, **Neighbourhood CIL (NCIL)**, and **Section 106** transport contributions across all **35 London Local Planning Authorities (LPAs)** (2025/26), joined to **2026 LCC Danger Hotspots**.

## Live 2025/26 Coverage Snapshot

| Metric | Value |
| --- | --- |
| **London LPAs audited** | **35 / 35** (`0` unparseable) |
| **Published 2025/26 IFS** | **18** (`117` indexed transport pots; `7` quarantined pending human review: `E09000002`, `E09000004`, `E09000008`, `E09000013`, `E09000021`, `E09000028`, `MDC-OPDC`) |
| **Missing 2025/26 IFS** | **16** (zero fabricated figures; clean abstention + FOIA/EIR drafts in `data/foi_drafts/`) |
| **Legacy transition** | **1** (`MDC-LLDC`, planning powers returned Dec 2024) |
| **Mayoral CIL stripped** | **100%** (`0` MCIL rows in search index) |
| **Blocking CI gates** | Live mode runs **8 core gates**, **1 separate retrieval regression**, and **5 eligible-index Southwark gates**; offline mode runs the 8 core gates |

Indexed transport pots carry `source_url`, `page_number`, and `verbatim_row_label` citations; records with unresolved evidence remain quarantined. The raw audit can verify source bytes against the manifest when source files are mounted. Missing 2025/26 LPAs abstain automatically and surface an instant FOIA 2000 / EIR 2004 / CIL Reg 121A request draft.

## Quickstart (Local — No Node.js Required)

```bash
pip install -r requirements.txt

# 1. Run Stage 2 validation -> hybrid index build -> blocking --enforce-gates CI check
python scripts/daily_sync.py --parsed-dir parsed

# 2. Launch the FastAPI backend + standalone interactive web UI
python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

Open:
- **Web App UI:** http://127.0.0.1:8000/ (Borough Search, 35-LPA Scorecard, Daily Changelog)
- **Swagger API Docs:** http://127.0.0.1:8000/docs

For offline smoke tests against seed fixtures:
```bash
python scripts/daily_sync.py --parsed-dir sample_data/parsed
```

*(An optional Next.js scaffold is also present in `web/src/app/page.tsx` if you prefer hosting the frontend separately on Vercel.)*

## Deploying Public Beta (Single Container)

The runtime image uses `requirements-api.txt` only (Python stdlib powers the hybrid SQLite FTS5 + TF-IDF/RRF retrieval engine) and respects `${PORT:-8000}`.

### Docker
```bash
docker build -t london-developer-cash .
docker run --rm -p 8000:8000 london-developer-cash
```

### Render (Blueprint)
Connect this repository in Render and it auto-detects [`render.yaml`](render.yaml) (`runtime: docker`, `healthCheckPath: /api/health`, `plan: free`, `autoDeploy: true`).

### Google Cloud Run
```bash
gcloud run deploy london-developer-cash \
  --source . \
  --region europe-west2 \
  --allow-unauthenticated
```

### Environment Variables
| Variable | Default | Purpose |
| --- | --- | --- |
| `LCC_DB_PATH` | `data/lcc_search.db` | Path to the promoted SQLite hybrid search index |
| `LCC_CORS_ORIGINS` | `*` | Comma-separated allowed CORS origins (read-only methods `GET`, `POST`, `OPTIONS`) |
| `PORT` | `8000` | HTTP port bound by `uvicorn` inside the container |

## Repository Structure

```text
api/main.py                    FastAPI backend + standalone UI + security headers + favicon
web/standalone.html            Zero-dependency interactive tracker UI (served at /)
scripts/daily_sync.py          Incremental remote HEAD checks + atomic DB swap
scripts/extract_and_validate.py Schema + Reg 121A arithmetic reconciliation gate
scripts/retrieval_engine.py    Hybrid SQLite FTS5 (BM25) + cosine + RRF search engine
eval/eval_retrieval.py         Blocking live/offline evaluator (--suite-mode, --parsed-dir, --enforce-gates)
eval/golden_queries.json       Live 26-case suite, 1 separate query regression, and 2 eligible-index Southwark cases
config/london_lpas.csv         35-LPA manifest (all 18 live 2025/26 URLs seeded)
parsed/*.json                  Validated 2025/26 IFS extractions (35 LPAs)
raw/manifest.json              SHA-256 provenance for downloaded council documents
data/lcc_search.db             Promoted hybrid SQLite search index
data/foi_drafts/               16 ready-to-send FOIA 2000 / EIR 2004 request drafts
.github/workflows/daily_refresh.yml  Daily 06:00 UTC CI-gated refresh workflow
```
