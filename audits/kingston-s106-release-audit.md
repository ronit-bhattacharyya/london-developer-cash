# Kingston S106 release audit

Source: [Kingston 2025/26 Infrastructure Funding Statement](https://www.kingston.gov.uk/sites/default/files/2026-12/IFS_Report_Kingston%20CIL%20FINAL%20.docx.pdf), SHA-256 `900ac030fdaa0f1a752df6d6d473be4c30c4fb19fad066cb1d3f4fe579865aaf`.

I checked each amount-bearing Kingston S106 schedule field and each S106 transport pot against its cited page. The report places pages 20, 28, 29, and 31 in Schedule 2, Section 3 (S106 matters). The released row labels below identify planning obligations/S106 and contain no Mayoral CIL, MCIL, Crossrail, Elizabeth line, or TfL reference.

| Field or pot | Source page and row label | Reporting basis | Finding |
| --- | --- | --- | --- |
| `para_3a_secured_in_year` — £483,554.32 | p.20, “a) The total amount of money to be provided under any planning obligations which were entered during the reported year” | In year | Amount and label match. |
| `para_3b_received_in_year` — £1,296,351.36 | p.20, “b) The total amount of money received from planning obligations during the reported year” | In year | Amount and label match. |
| `para_3c_prior_received_unallocated` — £4,788,823.03 | p.20, “c) The total amount of money received prior to the reported year that has not been allocated” | Cumulative / prior years | Amount and label match. |
| `para_3e_allocated_not_spent` — £2,355,598.12 | p.28, “e) The total amount of money from planning obligations allocated towards infrastructure during the reported year … Of this amount £2,355,598.12 was not spent during the reported year” | In year | Amount and label match. The parsed basis is corrected to `in_year`. |
| `para_3f_spent_in_year` — source reports £536,818.94 | p.28, “f) The total amount of money from planning obligations spent during the reported year” | In year | Withheld from structured S106 data because p.28 does not tie the £339,110.35 of third-party Borough CIL spending to the reported S106 expenditure total. |
| `para_3i_total_retained_end_of_year` — £10,565,146.42 | p.31, “i) The total amount of money retained at the end of the reported year is £10,565,146.42” | Cumulative, end of year | The source reports this amount directly, but does not provide a component-level tie-out from the p.28 expenditure paragraph to the p.31 balance. It is withheld from the scorecard pending reconciliation of the third-party Borough CIL spending noted in the S106 schedule. |
| `E09000021-POT-001` — £41,000 | p.28, “Canbury Park Road - Contraflow Cycle Path” | Allocation made in year, unspent at year end | Listed under S106 report g), unspent allocations. Amount and row match. |
| `E09000021-POT-002` — £32,113 | p.28, “Kingston Town Centre Highways Renegeration (Part 1) - Hostile Vehicle Mitigation” | Allocation made in year, unspent at year end | Listed under S106 report g), unspent allocations. Amount and row match. |
| `E09000021-POT-003` — £20,000 | p.28, “Seething Wells: Highway Works (s106)” | Allocation made in year, unspent at year end | Listed under S106 report g), unspent allocations. Amount and row match. |
| `E09000021-POT-005` — £53,075.52 | p.29, “NW 5 Cambridge Road Gocycle (S106)” | In-year spend, classification unverified | Not eligible in standard retrieval; see the conflicting Borough CIL section/third-party-spending note below. |

The £53,075.52 NW 5 Cambridge Road GoCycle row is labelled “(S106)” on p.29 but appears under h(i), introduced as money spent by Borough CIL, and its row says “Third Party spending.” The line is withheld from structured results because the report does not resolve its funding stream or status. Its source-page evidence remains documented here for audit review; it is not published in the API reconciliation flags.

The original PDF matched the parsed source SHA-256. Amount strings and row labels for all six cited S106 schedule fields and all four S106 pot rows were checked against their cited pages.
