# London Developer Cash Tracker & Borough Search Engine
**Business Case, Functional Blueprint, Ealing + OPDC POC & Implementation Playbook**
*Companion Human-Side Document to the Antigravity Workspace | Pro Bono Initiative for London Cycling Campaign (LCC) | 30 December 2026*

## 1. Executive Business Case

### The Problem: The "No Budget" Impasse
When local cycling groups ask London councils to fix dangerous junctions or install cycle hangars, the routine pushback is that Transport for London's borough allocations are too tight to fund new schemes. Yet London's **35 Local Planning Authorities (LPAs)**—32 boroughs, the City of London, and the two Mayoral Development Corporations (**OPDC** and **LLDC**)—hold hundreds of millions of pounds in unspent statutory developer contributions across **Borough CIL**, **Neighbourhood CIL (NCIL)**, and **Section 106 (S106)** planning obligations.

This money stays invisible to volunteers because it is buried inside inconsistent 30-to-80-page annual PDFs, Word files, and spreadsheets published separately by each LPA. With 18 staff and £1.37m in annual income, LCC HQ lacks the bandwidth to audit 35 councils every winter, and volunteer coordinators rarely have the time or public-finance background to strip out ring-fenced Mayoral CIL or spot S106 pots nearing developer clawback deadlines.

### Why Q1 2027 Is the Peak Launch Window
* **Statutory deadline (31 December 2026):** Under Regulation 121A of the CIL Regulations 2010 (as amended), all 35 London LPAs must publish their 2025/26 Infrastructure Funding Statements (IFS) by 31 December 2026.
* **Council budgets lock in February–March 2027:** Delivering page-cited funding totals in January equips local coordinators ahead of March capital budget votes and Q1 Neighbourhood CIL bidding windows.
* **Live campaign alignment:** LCC enters 2027 with fresh November 2026 *Danger Hotspots* data (2021–2025 Stats19 collisions) and 50+ councillors across 28 boroughs signed up to *Streets for Cycling* pledges.
* **Non-compliance becomes leverage:** Any London LPA missing its 2025/26 statement triggers an instant, pre-drafted FOIA 2000 / EIR 2004 / CIL Reg 121A request rather than stalling the rollout.

### Pro Bono Economics & Mission ROI
* **Cash cost to LCC:** £0 build and software cost; £0–£30/month hosting (GitHub Actions + Vercel Hobby + portable SQLite index).
* **Founder volunteer time:** ~25–30 hours in January 2027 for Ealing/OPDC verification, 35-LPA sweep, and HQ demo; dropping to under 2 hours/month for exception review once the 06:00 UTC daily sync runs.
* **Impact leverage:** Redirecting a single expiring £500k–£1.5m transport S106 pot toward an LTN 1/20 junction fix unlocks capital value comparable to LCC's entire annual operating budget.

---

## 2. Functional Product Description

Rather than a static PDF report, the system operates as a **daily-updated funding tracker and intelligent borough search engine**.

### Target Users & Jobs-to-be-Done
* **Local LCC Borough Coordinators:** Pick their borough, query in plain English (e.g., *"expiring S106 near dangerous junctions"* or *"ward NCIL for cycle hangars"*), inspect the exact council PDF page, and copy a ready-to-send councillor question.
* **LCC HQ Campaigns & Policy Team:** Monitor the 35-LPA compliance scorecard, track daily document updates via the changelog, and pull London-wide figures for press and lobbying.
* **Sympathetic Ward Councillors:** Identify legally spendable ward NCIL and expiring S106 funds to deliver *Streets for Cycling* commitments without fighting the general fund.
* **Local & Transport Journalists:** Click directly from any funding card to the official council PDF at the cited page and verbatim row.

### Core Capabilities & Hard Audit Guardrails
* **Strict Borough Isolation:** Natural-language queries run through a hybrid BM25 + semantic cosine engine with a hard SQL borough pre-filter, enforcing 100% borough isolation.
* **Danger Hotspot Proximity Matching:** Geocoded funding pots are matched by Haversine distance (up to 2.5 km) against LCC's 2026 Top 10 Danger Hotspots.
* **Clawback Expiry Radar:** Filterable 12-month and 24-month expiry badges highlight S106 contributions at risk of returning to developers unless allocated.
* **Zero-Hallucination Citation Trail:** Every figure must carry `source_url`, `page_number`, and `verbatim_row_label`; Mayoral CIL (MCIL1/MCIL2) is stripped at ingestion, and `in_year` vs. `cumulative` figures are never summed.
* **Fail-Closed Daily Updates:** Every 06:00 UTC sync validates schema compliance, checks Schedule 2 arithmetic (<= £1,000 tolerance), and runs blocking retrieval CI gates (`eval/eval_retrieval.py --enforce-gates`) before atomically swapping the live search database.
* **Safe Abstention + One-Click FOI:** Missing 2025/26 boroughs return zero fabricated figures and surface a one-click FOIA 2000 / EIR 2004 / CIL Reg 121A request letter.

---

## 3. Tier 1 Pilot Blueprint: Ealing + OPDC Proof of Concept

**Why Ealing anchors the pilot:**
1. **Two-authority blind spot:** Ealing is split across **Ealing Council (`E09000009`)** and the **Old Oak and Park Royal Development Corporation (`MDC-OPDC`)**, which collects CIL and S106 across North Acton, East Acton, and Park Royal (plus parts of Brent and Hammersmith & Fulham).
2. **Immediate live data:** `MDC-OPDC` is pre-seeded with a live 2025/26 IFS URL in `config/london_lpas.csv`, guaranteeing live Park Royal/North Acton figures on Day 1 even if Ealing Council misses the 31 December deadline.
3. **Cross-border hotspot relevance:** Two of LCC's 2026 Top 10 Danger Hotspots—**Westway / Wood Lane (A40)** and **King Street / Weltje Road**—sit just across the Hammersmith & Fulham border, within the engine's 2.5 km proximity radius for East Ealing/Acton corridor pots.
4. **Built-in Phase 2 coalition bridge:** The Grand Union Canal cuts through OPDC, Southall, and Hanwell, so surfacing towpath and step-free access S106 pots for Ealing Cycling Campaign doubles as an immediate proof of concept for the **Canal & River Trust**.

### Ealing-Specific Audit Guardrails
* Never sum `E09000009` and `MDC-OPDC` totals into one figure; display them in separate rows and tag Ealing wards explicitly.
* Strip Elizabeth Line Mayoral CIL (`excludes_mayoral_cil: true`) across Acton Main Line, Ealing Broadway, West Ealing, Hanwell, and Southall.
* If Ealing Council is late publishing its 2025/26 IFS, lead with verified live OPDC pots and attach the auto-generated `/api/boroughs/E09000009/foi` statutory request.

### Week 2 Outreach Email Template (Ealing Cycling Campaign)
> **Subject:** Found unspent Ealing + OPDC developer cash (2025/26 IFS) ahead of March budgets
>
> Hi Ealing Cycling Campaign team — I'm an LCC member with a background in UK public sector finance/consulting. With the 31 December statutory deadline for 2025/26 Infrastructure Funding Statements just passed, I built a free, daily-updated search tool pulling every London borough's unspent Borough CIL, Neighbourhood CIL, and transport S106 pots—linked straight to exact PDF page numbers and stripped of Mayoral CIL. I ran **Ealing Council** and **OPDC** first so North Acton and Park Royal pots don't slip through the cracks. Attached is a 1-page brief highlighting unspent transport/active-travel funding in Ealing and Park Royal. I'm doing this strictly pro bono ahead of the March council budget votes—would one of your coordinators have 10 minutes next week to sanity-check whether these match what officers are telling you and flag which junctions or wards to spotlight?

---

## 4. Stakeholder Engagement Strategy

* **Tier 1 — Anchor Pilot (Weeks 2–3):** Ealing Cycling Campaign (ECC), followed by 2–4 hotspot borough groups (Wandsworth, Southwark, Hackney, Haringey). Arrive with verified local cash already uncovered.
* **Tier 2 — Institutional Home (Weeks 4–5):** LCC HQ (Campaigns Lead, Policy/Infrastructure Manager, CEO Tom Fyans, Comms) — approach after ECC and 1–2 other coordinators vouch for accuracy.
* **Tier 3 — Persuasion Targets (Weeks 6–10):** Sympathetic ward councillors (50+ *Streets for Cycling* pledge signatories) and borough officers, equipped through local coordinators.
* **Tier 4 — Coalition & Media (Weeks 8–12+):** Canal & River Trust (London Partnerships), Walk Wheel Cycle Trust, Living Streets, and London transport journalists (routed via LCC HQ Comms).

---

## 5. 12-Week Implementation Schedule (30 Dec 2026 – 31 Mar 2027)

* **Phase 1 (Weeks 1–2, 30 Dec – 12 Jan):** Run Ealing + OPDC smoke test and 35-LPA sweep; pass `--enforce-gates`; manually spot-check top figures against source PDFs.
* **Phase 2 (Weeks 3–4, 13 Jan – 26 Jan):** Deploy private beta; share 1-page brief with Ealing Cycling Campaign; onboard 2–3 hotspot groups; submit Wave 1 FOIA/EIR requests to non-compliant LPAs.
* **Phase 3 (Weeks 5–8, 27 Jan – 23 Feb):** Demo live tracker + ECC endorsement to LCC HQ; run 30-min coordinator webinar; submit pre-budget councillor questions and Q1 NCIL bids.
* **Phase 4 (Weeks 9–12, 24 Feb – 31 Mar):** Ingest statutory 20-day FOIA/EIR CSV responses; track March council budget votes; publish Q1 impact scorecard; kick off Phase 2 coalition with CRT & WWCT.

---

## 6. Governance, Risk Register & 90-Day Success Criteria

* **Accuracy Risk:** Hard CI gates (`--enforce-gates`), verbatim PDF citations, and mandatory human spot-checks before any cabinet question or press release.
* **Officer Pushback Risk:** Mayoral CIL stripped at ingestion; explicit separation of `unallocated`, `allocated_unspent`, and `secured_not_received`; Ealing and OPDC isolated to prevent double-counting.
* **Maintenance Risk:** Zero-ops SQLite + GitHub Actions stack (< 2 hrs/month founder stewardship for Year 1).
* **90-Day Targets (31 Mar 2027):** 100% of 35 LPAs accounted for (indexed or served FOIA/EIR), Ealing pilot active, 15+ LCC borough groups onboarded, 10+ formal questions/NCIL bids filed, and £500k–£2m in stalled developer funds publicly committed to cycle safety.

---

## 7. Phase 2 Expansion: Active Travel & Waterway Coalition (Q2–Q3 2027)

* **Canal & River Trust:** Overlay Grand Union Canal (starting in Ealing/OPDC), Regent's Canal, and Lea Navigation GIS geometries to surface towpath and step-free access S106 pots within 1 km.
* **Walk Wheel Cycle Trust:** Overlay National Cycle Network segments to surface S106 match funding for missing links and barrier removal.
* **National Trust & Corporate Social Value:** Add outer-London green-access filters plus a weekly *Find a Tender* agent matching Tier 1 contractors' 10%–20% Social Value commitments to pre-costed charity delivery packages.
