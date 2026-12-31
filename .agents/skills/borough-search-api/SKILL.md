---
name: borough-search-api
description: Launches, verifies, and deploys the FastAPI borough search backend (api/main.py) and Next.js daily tracker frontend (web/) for local London Cycling Campaign groups.
---

# Skill: borough-search-api (Stages 3 & 4)

## Goal
Serve live borough-scoped developer cash search, daily tracker diffs, Danger Hotspot matches, and instant FOI letters to local LCC campaign teams.

## Instructions
1. Verify `data/lcc_search.db` exists and passes `python eval/eval_retrieval.py --db data/lcc_search.db --golden eval/golden_queries.json --enforce-gates`.
2. Start the FastAPI server:
   ```bash
   uvicorn api.main:app --host 0.0.0.0 --port 8000 --reload
   ```
3. Smoke-test `/api/health`, `/api/boroughs`, and `POST /api/search` for Southwark and Wandsworth.
4. Start the Next.js app in `web/`:
   ```bash
   cd web && npm install && npm run dev
   ```

## Constraints
- Never expose write/admin endpoints without authentication.
- Every search response rendered in `/web` must display the exact source PDF URL, page number, and verbatim table label.
