# Barking and Dagenham raw evidence

Source: [Council AMR and IFS 2025/26](https://www.lbbd.gov.uk/sites/default/files/2026-10/260930_AMR_2025_26.pdf). The downloaded PDF has SHA-256 `b8fc0b1959558dc784fce53992254da4f85a3c7b05fa1738332b0f2c719bb9a0`. The source is not checked into this repository.

With `pypdfium2==5.16.1`, run:

```text
python -X utf8 audits/extract_barking_cited_pages.py raw/E09000002/ifs_2025_26.pdf
```

The script verifies the hash before opening the same in-memory bytes, then extracts physical PDF pages 23, 30 and 31. In the local run, page 23 reported CIL receipts of £1,771,608.71 including Mayoral CIL and £1,040,978.03 excluding it; CIL expenditure excluding administration of £1,413,489.04; administrative expenses of £81,274.14; and retained amounts of £832,782.42 and £7,507,018.15. The retained amounts were not split into strategic and neighbourhood balances.

Page 30 reported £5,528,068.59 allocated but not spent during 2025/26. The source's page 31 lists the allocation categories and values below. The script compares the extracted page 31 label–amount pairs with this table after checking the PDF's pinned hash. This is a local check; independent reviewer access is still required. The document describes the reporting period on page 29, but does not clearly establish the allocation cohort; the structured 3(e) amount and basis are withheld. This evidence does not prove why the administration figure exceeds the borough-only cap.

| Page 31 category | Amount (£) |
| --- | ---: |
| Air Quality Monitoring | 100,631.82 |
| Car clubs | 47,337.58 |
| Carbon Offset | 1,561,758.95 |
| CCTV | 5,000.00 |
| Education | 444,501.90 |
| Electric Vehicle Infrastructure | 14,738.00 |
| Employment and skills | 84,876.97 |
| Environmental Improvements | 424,690.80 |
| Food sector | 547,219.70 |
| Highways | 592,180.01 |
| Parking | 43,771.34 |
| Parks | 663,099.61 |
| Public transport | 703,608.25 |
| TfL Highways | 167,853.66 |
| Travel Plans | 126,800.00 |

For the record-level audit, with these three source PDFs provisioned under `raw/` and their paths and hashes matching `raw/manifest.json`, run from the repository root:

```bash
audit_dir=$(mktemp -d)
cp parsed/E09000001.json parsed/E09000002.json parsed/MDC-OPDC.json "$audit_dir/"
python -X utf8 scripts/extract_and_validate.py --parsed-dir "$audit_dir" --schema config/ifs_schema.json --raw-dir raw --audit-strict
```

The current head's local validator result is:

```text
[PASS] E09000001 (City of London) — 23 transport pots
   WARN: Flagged needs_human_review=true (quarantined from auto-promotion)
[PASS] E09000002 (Barking and Dagenham) — 5 transport pots
   WARN: Flagged needs_human_review=true (quarantined from auto-promotion)
[FAIL] MDC-OPDC (Old Oak and Park Royal Development Corporation) — MDC-OPDC.json
   ERROR: [H1.2] cil.para_1l_i_retained_in_year_strategic: non-derived amount_gbp (£49,202.78) not found verbatim on cited page 7
   WARN: Flagged needs_human_review=true (quarantined from auto-promotion)
Validated 3 LPA files: 2 passed, 1 failed.
```

The SHA-matched OPDC PDF page 7 states: “The remainder (£49,202.78) will be retained as strategic CIL.” The strict exact-amount validator currently rejects this parenthesized source form. The structured amount remains sourced from the PDF, and the local strict audit records this validator false negative. No validator code or threshold was changed.
