---
name: ifs-harvest
description: Harvests 2025/26 Infrastructure Funding Statements (IFS), S106 appendices, and MHCLG developer contribution CSVs across the 35 London LPAs with SHA-256 change detection for daily refreshes.
---

# Skill: ifs-harvest (Stage 1)

## Goal
Discover, download, hash, and version-track official 2025/26 Infrastructure Funding Statements and companion S106/CIL tables for London LPAs listed in `config/london_lpas.csv`.

## Instructions
1. Read `config/london_lpas.csv`. Partition LPAs into parallel batches of 5.
2. For each LPA:
   - Check `seed_ifs_2025_26_url` first; if empty, search `site:{primary_domain}` plus `committees.{primary_domain}` and `data.gov.uk` for `"Infrastructure Funding Statement" "2025/26"` or `"2025-26"`.
   - Download all matching PDFs, DOCX files, XLSX tables, and MHCLG CSVs into `raw/{lpa_code}/`.
   - Compute SHA-256 hashes and update `raw/manifest.json` with `url`, `etag`, `last_modified`, `sha256`, and `fetched_at_utc`.
   - If unchanged from previous daily run, skip re-extraction.
   - If no 2025/26 IFS exists after 31 December 2026, record `compliance_status: "missing_2025_26"` and capture the prior year as fallback context only.

## Constraints
- Respect robots.txt and rate-limit council servers (max 1 req/sec per domain).
- Never download third-party news summaries as primary source documents; official `.gov.uk` or MDC domains only.
