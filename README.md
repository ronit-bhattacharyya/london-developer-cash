# London IFS Tracker (`londonifs.org.uk`)

An independent, citation-backed tracker and search engine for London's statutory **Infrastructure Funding Statements (IFS)**. Its coverage register has **34 current London Local Planning Authorities (LPAs)** and **1 legacy transition entry** (LLDC, whose planning powers returned to boroughs in December 2024); this is a register count, not a claim that every authority has a published or indexed statement. The snapshot below separates the authority counts from searchable pot counts and identifies quarantined authorities as a subset of published statements. **Cycling & transport pots are indexed today** (joined to **2026 LCC Danger Hotspots**); wider categories (housing, parks, walking, schools, air quality) and a versioned public API are planned roadmap work (see [#153](https://github.com/ronit-bhattacharyya/london-ifs-tracker/issues/153) and [#154](https://github.com/ronit-bhattacharyya/london-ifs-tracker/issues/154)).

> **Not an incident-reporting tool:** London IFS Tracker tracks developer funding only — it does not accept road collision or near-miss reports. To report a road traffic incident or upload camera footage, visit the [Metropolitan Police website](https://www.met.police.uk/) (or City of London Police / British Transport Police where relevant), or call **101** for non-emergencies. In an emergency, always call **999**.

## Repository-Reported 2025/26 Coverage Snapshot

Snapshot figures below are an illustrative point-in-time summary from the repository index built on **2026-12-31** (not automatically reconciled against this Markdown table by CI). For authoritative counts on any commit, inspect the `coverage_snapshot.json` artifact produced by `stage2-validate-index-and-eval` — CI validates register consistency against `config/london_lpas.csv`, pot ownership against eligible published non-quarantined entries, metadata pot count, and quarantine exclusion; it does not independently verify every source classification or Mayoral CIL pass-through label.

| Metric | Value |
| --- | --- |
| **Coverage register** | **34 current LPAs + 1 legacy LLDC entry** |
| **Published 2025/26 IFS** | **18 authorities**, including the 2 quarantined below |
| **Quarantined from search** | **2 published authorities** (`E09000008` Croydon, `MDC-OPDC`); both stay visible in coverage and have zero indexed pots |
| **Published authorities represented in search** | **16**, with **151 indexed transport pots** across the register |
| **Missing 2025/26 IFS** | **16 current authorities** (no figures are estimated; search abstains and provides FOIA/EIR request drafts in `data/foi_drafts/`) |
| **Legacy transition** | **1** (`MDC-LLDC`, planning powers returned Dec 2024; not a current LPA) |
| **Mayoral CIL handling** | Rows matched by the current MCIL filter are excluded from search; this snapshot does not verify all pass-through classifications or every borough total |
| **Blocking CI gates** | See the current PR checks; this snapshot is not a live check result |

Project data convention: each non-null monetary figure in `parsed/*.json` is required to carry a `source_url`, `page_number`, and `verbatim_row_label`. Search results display the source citation, but this convention is not an independent audit of every classification. Quarantined authorities remain visible in the coverage register and are excluded from search; missing statements are not indexed. Missing 2025/26 LPAs abstain automatically and surface a FOIA 2000 / EIR 2004 / CIL Reg 121A request draft.

## Quickstart (Local — No Node.js Required)

```bash
pip install -r requirements.txt

# 1. Run Stage 2 validation -> hybrid index build -> blocking --enforce-gates CI check
python scripts/daily_sync.py --parsed-dir parsed

# 2. Launch the FastAPI backend + standalone interactive web UI
python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

Open:
- **Web App UI:** http://127.0.0.1:8000/ (Borough Search, Coverage Scorecard, Daily Changelog)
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
docker build -t london-ifs-tracker .
docker run --rm -p 8000:8000 london-ifs-tracker
```

### Render (Blueprint)
Connect this repository in Render and it auto-detects [`render.yaml`](render.yaml) (`runtime: docker`, `healthCheckPath: /api/health`, `plan: free`, `autoDeploy: true`). The service name in `render.yaml` is intentionally kept as `london-developer-cash` to avoid provisioning a duplicate service on existing deployments.

### Google Cloud Run
To update an existing service, keep its current service name (`london-developer-cash`); use `london-ifs-tracker` only when provisioning a brand-new deployment:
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
eval/eval_retrieval.py         Blocking 7-gate retrieval CI evaluator (--enforce-gates)
eval/golden_queries.json       Live 20-case golden evaluation suite
config/london_lpas.csv         35-entry coverage manifest (34 current LPAs + legacy LLDC)
parsed/*.json                  2025/26 IFS extractions for published authorities
raw/manifest.json              SHA-256 provenance for downloaded council documents
data/lcc_search.db             Promoted hybrid SQLite search index
data/foi_drafts/               16 ready-to-send FOIA 2000 / EIR 2004 request drafts
.github/workflows/daily_refresh.yml  Daily 06:00 UTC CI-gated refresh workflow
```
