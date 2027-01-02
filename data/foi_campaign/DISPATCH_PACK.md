# London 2025/26 IFS FOI / EIR Campaign — Wave 1 Dispatch Pack

> **Scope:** London boroughs with `compliance_status: missing_2025_26` in `parsed/*.json` (Story #103), covering the statutory 2025/26 Infrastructure Funding Statement under Regulation 121A and Schedule 2 of the CIL Regulations 2010 (as amended by SI 2019/1103).  
> **Channel:** [WhatDoTheyKnow.com](https://www.whatdotheyknow.com/) — publishes requests under public URLs and sends 20-working-day response reminders (requesters remain responsible for monitoring FOIA s.10(1) / EIR reg. 5(2) deadlines and filing internal reviews).

## Pre-Flight Checklist

1. **Real name & public permanence (FOIA 2000 s.8(1)(b)):** Sign in to WhatDoTheyKnow using a real applicant name, paste the request text from each draft file into the WhatDoTheyKnow web form (replacing the `[Local LCC Borough Group Coordinator — ...]` placeholder with your real name inside the browser form only—never commit personal names into tracked `data/foi_drafts/*.txt` files), and verify your full name appears in the WhatDoTheyKnow preview before submitting.
2. **Pacing & privacy:** Submit in small daily batches to avoid WhatDoTheyKnow anti-spam throttling. Do not record personal emails or private caseworker details in `campaign_register.csv` (the file is public).
3. **Track submissions:** Update `status`, `submitted_date`, and `wdtk_request_url` in `data/foi_campaign/campaign_register.csv` as each request is filed. Once a borough publishes its 2025/26 IFS, update `parsed/<code>.json` and remove the resolved row from `campaign_register.csv` and this table in the same PR.

## Wave 1 — 11 Overdue 2025/26 LPAs

| LPA | Code | WhatDoTheyKnow Request Page | Draft File |
| --- | --- | --- | --- |
| **Barnet** | `E09000003` | [Open on WDTK](https://www.whatdotheyknow.com/new/barnet_borough_council) | `data/foi_drafts/E09000003_foi_draft.txt` |
| **Camden** | `E09000007` | [Open on WDTK](https://www.whatdotheyknow.com/new/camden_borough_council) | `data/foi_drafts/E09000007_foi_draft.txt` |
| **Ealing** | `E09000009` | [Open on WDTK](https://www.whatdotheyknow.com/new/ealing_borough_council) | `data/foi_drafts/E09000009_foi_draft.txt` |
| **Haringey** | `E09000014` | [Open on WDTK](https://www.whatdotheyknow.com/new/haringey_borough_council) | `data/foi_drafts/E09000014_foi_draft.txt` |
| **Harrow** | `E09000015` | [Open on WDTK](https://www.whatdotheyknow.com/new/harrow_borough_council) | `data/foi_drafts/E09000015_foi_draft.txt` |
| **Islington** | `E09000019` | [Open on WDTK](https://www.whatdotheyknow.com/new/islington_borough_council) | `data/foi_drafts/E09000019_foi_draft.txt` |
| **Lambeth** | `E09000022` | [Open on WDTK](https://www.whatdotheyknow.com/new/lambeth_borough_council) | `data/foi_drafts/E09000022_foi_draft.txt` |
| **Lewisham** | `E09000023` | [Open on WDTK](https://www.whatdotheyknow.com/new/lewisham_borough_council) | `data/foi_drafts/E09000023_foi_draft.txt` |
| **Merton** | `E09000024` | [Open on WDTK](https://www.whatdotheyknow.com/new/merton_borough_council) | `data/foi_drafts/E09000024_foi_draft.txt` |
| **Newham** | `E09000025` | [Open on WDTK](https://www.whatdotheyknow.com/new/newham_council) | `data/foi_drafts/E09000025_foi_draft.txt` |
| **Sutton** | `E09000029` | [Open on WDTK](https://www.whatdotheyknow.com/new/sutton_borough_council) | `data/foi_drafts/E09000029_foi_draft.txt` |

*Before submitting each request, confirm the authority name displayed at the top of the WhatDoTheyKnow request form matches the target borough.*

**Scope & MDC guardrails:** The 11 rows above are enforced against `parsed/*.json` (`compliance_status == "missing_2025_26"`) by `tests/test_foi_campaign.py` in CI. Every Wave 1 draft excludes Mayoral CIL (MCIL1/MCIL2) across all items; Ealing and Newham include OPDC and post-December-2024 LLDC separation clauses respectively. Any future waves covering other OPDC-overlap (Brent, Hammersmith & Fulham) or former-LLDC (Hackney, Tower Hamlets, Waltham Forest) boroughs must include the same MDC separation carve-outs.

## Overdue Internal Review Template (Day 21+)

```text
Dear Freedom of Information Officer,

Please pass this on to the person who conducts Freedom of Information / Environmental Information Regulations reviews.

I am writing to request an internal review of [Authority Name]'s handling of my FOI/EIR request '[Subject]' (Reference: [Request Reference], received on [Receipt Date]).

Under Section 10(1) of the Freedom of Information Act 2000 and Regulation 5(2) of the Environmental Information Regulations 2004, the authority should have responded promptly and within 20 working days. No substantive response has been received.

Please complete the internal review and provide the requested information within 20 working days (per non-statutory ICO Section 45 Code of Practice guidance), after which I may refer the matter to the Information Commissioner's Office (ICO).

Yours faithfully,
[Applicant Name]
```
