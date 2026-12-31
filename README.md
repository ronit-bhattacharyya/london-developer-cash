# LCC London Developer Cash Tracker & Borough Search Engine (Antigravity Package)

A daily-updated, audit-grade search engine and tracker built for local **London Cycling Campaign (LCC)** borough groups to uncover unspent **Borough CIL**, **Neighbourhood CIL (NCIL)**, and **Section 106** transport contributions across all **35 London LPAs** (2025/26), geospatially matched to **2026 LCC Danger Hotspots**.

## Quickstart (3 Commands, Offline Smoke Test)

```bash
pip install -r requirements.txt

# 1. Run Stage 2 validation -> hybrid index build -> blocking --enforce-gates CI check
python scripts/daily_sync.py --parsed-dir sample_data/parsed

# 2. Query any borough from CLI
python scripts/retrieval_engine.py query --db data/lcc_search.db --borough Southwark --q "unspent cycling S106 near Old Kent Road expiring before 2028"

# 3. Launch the FastAPI search & tracker backend
uvicorn api.main:app --reload --port 8000
```

Then start the Next.js UI in `/web`:
```bash
cd web && npm install && npm run dev
```

## Opening in Google Antigravity

Open this folder as your Antigravity workspace. Antigravity automatically discovers:
- `AGENTS.md` (always-on swarm contract with Stage 2 `retrieval_engine.py` + `eval_retrieval.py --enforce-gates` wiring)
- `.agents/rules/audit-guardrails.md` (always-on citation & Mayoral CIL rules)
- `.agents/skills/ifs-harvest`, `ifs-extract-and-index`, and `borough-search-api` (slash-invocable skills)

### First Antigravity Prompt
> Read `AGENTS.md`. Run the offline Stage 2 smoke test (`scripts/daily_sync.py --parsed-dir sample_data/parsed`) to verify `--enforce-gates` passes, then invoke `/ifs-harvest` on the 4 live pre-seeded 2025/26 LPAs (`E09000001`, `E09000006`, `E09000011`, `MDC-OPDC`) before scaling to all 35 London LPAs.
