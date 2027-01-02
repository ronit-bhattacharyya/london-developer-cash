# London 2025/26 IFS FOI / EIR Campaign — Wave 1 Dispatch Pack

> **Active Wave 1 targets:** 11 overdue 2025/26 LPAs (`missing_2025_26`). Registry covers all 34 active LPAs in `config/london_lpas.csv` (`MDC-LLDC` is `legacy_transition`).  
> **Worked clock example (FOIA s.10(1)/s.10(6), EIR reg. 5(2)):** UK-wide bank holidays (including Scotland's Mon 4 Jan 2027) are non-working days; Day 0 is authority receipt. Received **2–4 Jan 2027** → Day 1 **Tue 05 Jan 2027**, due **Mon 01 Feb 2027**; received **5 Jan 2027** → Day 1 **Wed 06 Jan 2027**, due **Tue 02 Feb 2027**. Verify live holidays at [gov.uk/bank-holidays](https://www.gov.uk/bank-holidays) and log `--received-date` on acknowledgement.

## Operational Checklist

1. **Real name & public permanence (FOIA s.8(1)(b)):** WhatDoTheyKnow publishes your name and correspondence permanently. Use `python scripts/foi_campaign.py prefill --lpa <CODE>` for the full `default_letter` URL or stripped body text.
2. **Compact launch links (< 400 chars):** Links carry Alaveteli tags (`london_ifs_2025_26 lcc_foi wave1 lpa:<code>`) and titles <= 180 chars.
3. **Web-form pushback (Bexley & Hillingdon):** Both are flagged in `config/wdtk_authorities.json` with verbatim WDTK excerpts; WDTK email requests remain valid under FOIA s.8.
4. **Pacing & privacy:** Send 5–8/day; never log personal emails/PII in `--notes` or `--ref` (`campaign_register.csv` is public).
   ```bash
   python scripts/foi_campaign.py log --lpa E09000009 --date 2027-01-04 --received-date 2027-01-04 --wdtk-url https://www.whatdotheyknow.com/request/<slug>
   python scripts/foi_campaign.py check-deadlines --as-of 2027-02-02
   ```

## Wave 1 — Overdue 2025/26 IFS (11 LPAs — P0)

| Priority | LPA | Status | Statutory Due | WhatDoTheyKnow Launch | Draft File | Fallback / Notes |
| --- | --- | --- | --- | --- | --- | --- |
| P0 | **Barnet** (`E09000003`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/barnet_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Barnet%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000003) | `data/foi_drafts/E09000003_foi_draft.txt` | `foi@barnet.gov.uk` |
| P0 | **Camden** (`E09000007`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/camden_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Camden%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000007) | `data/foi_drafts/E09000007_foi_draft.txt` | `foi@camden.gov.uk` |
| P0 | **Ealing** (`E09000009`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/ealing_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Ealing%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000009) | `data/foi_drafts/E09000009_foi_draft.txt` | `foirequests@ealing.gov.uk` |
| P0 | **Haringey** (`E09000014`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/haringey_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Haringey%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000014) | `data/foi_drafts/E09000014_foi_draft.txt` | [Portal](https://www.haringey.gov.uk/) |
| P0 | **Harrow** (`E09000015`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/harrow_borough_council?title=Overdue+2025%2F26+%28and+Missing+2022%2F23%E2%80%932024%2F25%29+Infrastructure+Funding+Statements+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Harrow%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000015) | `data/foi_drafts/E09000015_foi_draft.txt` | [Portal](https://www.harrow.gov.uk/council/freedom-information) |
| P0 | **Islington** (`E09000019`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/islington_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Islington%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000019) | `data/foi_drafts/E09000019_foi_draft.txt` | `foia@islington.gov.uk` |
| P0 | **Lambeth** (`E09000022`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/lambeth_borough_council?title=Overdue+2025%2F26+%28and+Missing+2024%2F25%29+Infrastructure+Funding+Statements+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Lambeth%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000022) | `data/foi_drafts/E09000022_foi_draft.txt` | `foi@lambeth.gov.uk` |
| P0 | **Lewisham** (`E09000023`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/lewisham_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Lewisham%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000023) | `data/foi_drafts/E09000023_foi_draft.txt` | `foi@lewisham.gov.uk` |
| P0 | **Merton** (`E09000024`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/merton_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Merton%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000024) | `data/foi_drafts/E09000024_foi_draft.txt` | [Portal](https://www.merton.gov.uk/council-and-local-democracy/freedom-of-information/make-a-freedom-of-information-request) |
| P0 | **Newham** (`E09000025`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/newham_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Newham%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000025) | `data/foi_drafts/E09000025_foi_draft.txt` | [Portal](https://my.newham.gov.uk/pages/Service.aspx?i=Freedom-of-Information-Request) |
| P0 | **Sutton** (`E09000029`) | `ready_to_send` | — | [Open on WDTK](https://www.whatdotheyknow.com/new/sutton_borough_council?title=Overdue+2025%2F26+Infrastructure+Funding+Statement+%26+Unspent+S106%2FCIL+Transport+Contributions+%28London+Borough+of+Sutton%29&tags=london_ifs_2025_26+lcc_foi+wave1+lpa%3Ae09000029) | `data/foi_drafts/E09000029_foi_draft.txt` | `foi@sutton.gov.uk` |

## Retired Wave 1 Overdue Drafts (2025/26 IFS Already Published)

The following 5 legacy overdue drafts were retired from `data/foi_drafts/` because each authority's 2025/26 IFS is already recorded in `parsed/*.json`:

| LPA | Compliance Status in `parsed/*.json` | Published 2025/26 Source URL |
| --- | --- | --- |
| **Enfield** (`E09000010`) | `published_date_unknown` | https://www.enfield.gov.uk/__data/assets/pdf_file/0024/147246/Infrastructure-funding-statement-2025-to-2026-Planning.pdf |
| **Hillingdon** (`E09000017`) | `published_on_time` | https://modgov.hillingdon.gov.uk/documents/s68662/Appendix%20-%20Infrastructure%20Funding%20Statement%202025-26.pdf |
| **Richmond upon Thames** (`E09000027`) | `published_date_unknown` | https://www.richmond.gov.uk/media/paikgwhq/richmond-council-infrastructure-funding-statement-2025-26.pdf |
| **Tower Hamlets** (`E09000030`) | `published_on_time` | https://www.towerhamlets.gov.uk/Documents/Planning-and-building-control/LLDC/2025-26-Infrastructure-Funding-Statement.docx |
| **Westminster** (`E09000033`) | `published_date_unknown` | https://www.westminster.gov.uk/sites/default/files/media/documents/infrastructure-funding-statement-2025-26.pdf |

## Overdue Chaser & Internal Review Template (Day 21+)

Use this template on WhatDoTheyKnow if an authority fails to respond by its confirmed `statutory_due_date` (20 working days from authority receipt under FOIA s.10(1) / EIR reg. 5(2)):

```text
Dear Freedom of Information Officer,

Please pass this on to the person who conducts Freedom of Information / Environmental Information Regulations reviews.

I am writing to request an internal review of [Authority Name]'s handling of my FOI/EIR request '[Subject]' (received on [Received Date]).

By law, under Section 10(1) of the Freedom of Information Act 2000 and Regulation 5(2) of the Environmental Information Regulations 2004, the authority should have responded promptly and in any event within 20 working days (by [Statutory Due Date]). As of today, no substantive response has been received.

Please provide the requested information without further delay and confirm when the overdue 2025/26 Infrastructure Funding Statement will be published. If a response is not received within 10 working days, I will refer the delay to the Information Commissioner's Office (ICO).

Yours faithfully,
[Applicant Name]
```
