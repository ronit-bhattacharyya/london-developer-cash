# London 2025/26 IFS FOI / EIR Campaign — Wave 1 Dispatch Pack

> **Scope:** 11 London boroughs with `compliance_status: missing_2025_26` in `parsed/*.json` (Story #103).  
> **Primary channel:** [WhatDoTheyKnow.com](https://www.whatdotheyknow.com/) — publishes requests and responses under permanent public URLs and tracks the statutory 20-working-day FOIA s.10(1) / EIR reg. 5(2) clock automatically.

## Pre-Flight Checklist

1. **Real name & public permanence (FOIA 2000 s.8(1)(b)):** Sign in to WhatDoTheyKnow using a real applicant name. WhatDoTheyKnow automatically adds the authority salutation and your sign-off, so copy the body between `Dear ...` and `Yours faithfully,` from each draft file below (and replace the sign-off placeholder if emailing directly).
2. **Rate pacing & privacy:** Submit in small daily batches (5–8/day) to respect WhatDoTheyKnow anti-spam controls. Do not record personal emails or private caseworker details in `campaign_register.csv` (the file is public).
3. **Track submissions:** Update `status`, `submitted_date`, and `wdtk_request_url` in `data/foi_campaign/campaign_register.csv` as each request is filed.

## Wave 1 — 11 Overdue 2025/26 LPAs

| LPA | Code | WhatDoTheyKnow Request Page | Draft File | Direct Fallback Contact |
| --- | --- | --- | --- | --- |
| **Barnet** | `E09000003` | [Open on WDTK](https://www.whatdotheyknow.com/new/barnet_borough_council) | `data/foi_drafts/E09000003_foi_draft.txt` | `foi@barnet.gov.uk` |
| **Camden** | `E09000007` | [Open on WDTK](https://www.whatdotheyknow.com/new/camden_borough_council) | `data/foi_drafts/E09000007_foi_draft.txt` | `foi@camden.gov.uk` |
| **Ealing** | `E09000009` | [Open on WDTK](https://www.whatdotheyknow.com/new/ealing_borough_council) | `data/foi_drafts/E09000009_foi_draft.txt` | `foirequests@ealing.gov.uk` |
| **Haringey** | `E09000014` | [Open on WDTK](https://www.whatdotheyknow.com/new/haringey_borough_council) | `data/foi_drafts/E09000014_foi_draft.txt` | [Haringey Council](https://www.haringey.gov.uk/) |
| **Harrow** | `E09000015` | [Open on WDTK](https://www.whatdotheyknow.com/new/harrow_borough_council) | `data/foi_drafts/E09000015_foi_draft.txt` | [Harrow FOI](https://www.harrow.gov.uk/council/freedom-information) |
| **Islington** | `E09000019` | [Open on WDTK](https://www.whatdotheyknow.com/new/islington_borough_council) | `data/foi_drafts/E09000019_foi_draft.txt` | `foia@islington.gov.uk` |
| **Lambeth** | `E09000022` | [Open on WDTK](https://www.whatdotheyknow.com/new/lambeth_borough_council) | `data/foi_drafts/E09000022_foi_draft.txt` | `foi@lambeth.gov.uk` |
| **Lewisham** | `E09000023` | [Open on WDTK](https://www.whatdotheyknow.com/new/lewisham_borough_council) | `data/foi_drafts/E09000023_foi_draft.txt` | `foi@lewisham.gov.uk` |
| **Merton** | `E09000024` | [Open on WDTK](https://www.whatdotheyknow.com/new/merton_borough_council) | `data/foi_drafts/E09000024_foi_draft.txt` | [Merton FOI](https://www.merton.gov.uk/council-and-local-democracy/freedom-of-information/make-a-freedom-of-information-request) |
| **Newham** | `E09000025` | [Open on WDTK](https://www.whatdotheyknow.com/new/newham_council) | `data/foi_drafts/E09000025_foi_draft.txt` | [Newham FOI Portal](https://my.newham.gov.uk/pages/Service.aspx?i=Freedom-of-Information-Request) |
| **Sutton** | `E09000029` | [Open on WDTK](https://www.whatdotheyknow.com/new/sutton_borough_council) | `data/foi_drafts/E09000029_foi_draft.txt` | `foi@sutton.gov.uk` |

## Retired Wave 1 Overdue Drafts

Five previously queued overdue drafts (`E09000010` Enfield, `E09000017` Hillingdon, `E09000027` Richmond upon Thames, `E09000030` Tower Hamlets, `E09000033` Westminster) were removed from `data/foi_drafts/` because their `parsed/*.json` records already reflect published 2025/26 Infrastructure Funding Statements.

## Overdue Internal Review Template (Day 21+)

```text
Dear Freedom of Information Officer,

Please pass this on to the person who conducts Freedom of Information / Environmental Information Regulations reviews.

I am writing to request an internal review of [Authority Name]'s handling of my FOI/EIR request '[Subject]' (received on [Receipt Date]).

Under Section 10(1) of the Freedom of Information Act 2000 and Regulation 5(2) of the Environmental Information Regulations 2004, the authority should have responded promptly and within 20 working days. No substantive response has been received.

Please provide the requested information without further delay. If no response is received within 10 working days, I may refer the delay to the Information Commissioner's Office (ICO).

Yours faithfully,
[Applicant Name]
```
