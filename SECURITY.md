# Security Policy

## Scope & Threat Model
`london-developer-cash` is a **read-only public open-data tracker and search engine** built over statutory UK 2025/26 Infrastructure Funding Statements (IFS).

- No user accounts, cookies, personal data (PII), or payment flows are stored or processed.
- The API exposes only read-only endpoints (`GET /`, `GET /api/health`, `GET /api/boroughs`, `GET /api/map`, `GET /api/changes`, `GET /api/boroughs/{lpa_code}/foi`, and read-only `POST /api/search`).
- All SQLite queries are parameterized, and the Docker runtime runs as a non-root user (`appuser`).
- Every indexed monetary figure carries a verified `source_url`, `page_number`, and `verbatim_row_label`, and CI gates block promotion of broken or Mayoral-CIL-contaminated indexes.

## Reporting a Vulnerability or Data Integrity Issue
- **Security vulnerabilities:** Please open a private security advisory via GitHub Security Advisories on this repository (`Security -> Advisories -> Report a vulnerability`) rather than posting exploit details in a public issue.
- **Data accuracy / citation errors:** Open a GitHub Issue citing the `lpa_code`, `pot_id`, council PDF URL, and page number so it can be audited and corrected via pull request.
