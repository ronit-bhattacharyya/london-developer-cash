---
trigger: always_on
description: Enforces zero-hallucination citations, Mayoral CIL exclusion, and Stage 2 CI retrieval gates across the LCC Developer Cash workspace.
---

# Audit Guardrails for London IFS Data

1. Never report or index a GBP figure without `source_url`, `page_number`, and `verbatim_row_label`.
2. Always exclude Mayoral CIL (MCIL1/MCIL2) from borough spendable totals and search index records.
3. Never promote `data/lcc_search.staging.db` to `data/lcc_search.db` unless `python eval/eval_retrieval.py --db data/lcc_search.staging.db --golden eval/golden_queries.json --enforce-gates` exits with code `0`.
4. Never fabricate funding figures for LPAs with `compliance_status == "missing_2025_26"`; surface their statutory non-compliance and FOI draft instead.
5. Verify first, don't assume: check live primary sources, CLI/API docs, and runtime outputs before proposing models, flags, URLs, or numbers.
