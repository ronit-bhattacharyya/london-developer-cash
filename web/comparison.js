/* Comparison rows and CSV export (#179/#180). No cross-authority or cross-period totals are computed. */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root) root.LCCComparison = api;
})(typeof window === "undefined" ? null : window, function () {
  function coverageMatches(borough, coverage) {
    if (!coverage) return true;
    if (coverage === "quarantined") return !!borough.needs_human_review;
    return borough.compliance_status === coverage;
  }

  function selectedBorough(borough, scope) {
    return (!scope.borough || borough.lpa_code === scope.borough) && coverageMatches(borough, scope.coverage);
  }

  function headlineRows(borough) {
    const fields = [
      ["unspent_borough_cil", "Borough-wide unspent CIL"],
      ["retained_s106", "Borough-wide retained S106"],
    ];
    return fields.map(([key, label]) => {
      const withheld = !!borough[`${key}_withheld`];
      const raw = borough[`${key}_gbp`];
      const state = withheld ? "withheld" : borough[`${key}_not_reported`] || !Number.isFinite(raw) ? "unknown" : "reported";
      return {
        kind: "borough", authority_code: borough.lpa_code, authority: borough.lpa_name,
        measure: label, status: borough.compliance_status, coverage: borough.compliance_status,
        year: "", basis: "Not available in index", amount: state === "reported" ? Number(raw) : null,
        amount_state: state, stream: "", record_id: "", source_url: borough.source_url || "", page: "", row: "",
        caveat: `${withheld ? "Figure withheld pending review. " : state === "unknown" ? "Figure not reported in the index. " : ""}Borough-wide figure; not a cycling budget. May include commitments. Reporting basis is not available in the index.`,
      };
    });
  }

  function projectRow(record, borough) {
    const citation = record.citation || {};
    const unverified = record.status === "unverified";
    const hasAmount = !unverified && Number.isFinite(record.amount_gbp);
    const parts = [record.data_quality_caveat || "", "Check the source and restrictions; a recorded amount is not necessarily available for a new project."];
    if (borough && borough.needs_human_review) parts.push("Other funding streams may be withheld pending review.");
    return {
      kind: "project", authority_code: record.lpa_code, authority: record.lpa_name,
      measure: record.site_address || record.ward || citation.verbatim_row_label || record.pot_id,
      status: record.status, coverage: borough ? borough.compliance_status : "unknown",
      year: record.reporting_year || "", basis: "Not available in index", amount: hasAmount ? Number(record.amount_gbp) : null,
      amount_state: hasAmount ? "reported" : unverified ? "withheld" : "unknown",
      stream: record.funding_stream || "", record_id: record.pot_id, source_url: citation.source_url || "",
      page: citation.page_number ?? "", row: citation.verbatim_row_label || "", caveat: parts.filter(Boolean).join(" "),
    };
  }

  function rowsForScope(boroughs, records, scope) {
    const selected = boroughs.filter((b) => selectedBorough(b, scope));
    const byCode = new Map(selected.map((b) => [b.lpa_code, b]));
    let rows = [];
    if ((scope.view === "coverage" || scope.view === "gaps") && !scope.status && !scope.stream) {
      rows = selected.flatMap(headlineRows);
      if (scope.view === "gaps") rows = rows.filter((row) => row.amount_state !== "reported");
    }
    if (scope.view !== "coverage") {
      const statuses = scope.view === "opportunities" ? ["unallocated"] : scope.view === "funded" ? ["allocated_unspent", "spent_in_year"] : scope.view === "all" ? ["unallocated", "allocated_unspent", "spent_in_year", "secured_not_received", "allocation_reported", "unverified"] : ["unverified", "allocation_reported"];
      rows.push(...records.filter((record) => byCode.has(record.lpa_code) && statuses.includes(record.status)
        && (!scope.status || record.status === scope.status) && (!scope.stream || record.funding_stream === scope.stream))
        .map((record) => projectRow(record, byCode.get(record.lpa_code))));
    }
    rows.sort((a, b) => {
      if (scope.sort === "cil" || scope.sort === "s106" || (scope.sort === "amount" && scope.view !== "coverage")) {
        const field = scope.sort === "cil" ? "unspent_borough_cil" : "retained_s106";
        const value = (row) => {
          if (scope.sort === "amount") return row.amount_state === "reported" ? row.amount : -Infinity;
          const borough = byCode.get(row.authority_code);
          return borough && !borough[`${field}_withheld`] && !borough[`${field}_not_reported`] && Number.isFinite(borough[`${field}_gbp`]) ? borough[`${field}_gbp`] : -Infinity;
        };
        const aValue = value(a);
        const bValue = value(b);
        if (aValue !== bValue) return bValue - aValue;
      }
      return String(a.authority).localeCompare(String(b.authority)) || String(a.measure).localeCompare(String(b.measure));
    });
    return rows;
  }

  function csvCell(value) {
    let text = value == null ? "" : String(value);
    if (/^[\t\r\n]|^[\s\u0000-\u001f]*[=+\-@]/.test(text)) text = "'" + text;
    return `"${text.replace(/"/g, '""')}"`;
  }

  function toCsv(rows, scope, lastBuild, lastRun = {}) {
    const header = ["Authority", "Authority code", "Measure", "Record status", "Coverage", "Reporting period", "Reporting basis", "Amount GBP", "Amount state", "Funding stream", "Record ID", "Source URL", "Page", "Source row", "Coverage and funding caveat", "View", "Borough filter", "Coverage filter", "Status filter", "Stream filter", "Sort", "Data last built", "Last tracker run", "Last run outcome"];
    const body = rows.map((r) => [r.authority, r.authority_code, r.measure, r.status, r.coverage, r.year, r.basis, r.amount, r.amount_state, r.stream, r.record_id, r.source_url, r.page, r.row, r.caveat, scope.view, scope.borough, scope.coverage, scope.status, scope.stream, scope.sort, lastBuild || "Unknown", lastRun.time || "Unknown", lastRun.outcome || "Unknown"]);
    const meta = [["Scope", scope.view], ["Authority filter", scope.borough || "All"], ["Coverage filter", scope.coverage || "All"], ["Status filter", scope.status || "All"], ["Stream filter", scope.stream || "All"], ["Sort", scope.sort], ["Coverage period", "2025/26"], ["Data last built", lastBuild || "Unknown"], ["Last tracker run", lastRun.time || "Unknown"], ["Last run outcome", lastRun.outcome || "Unknown"], ["Matching measures", rows.length], []];
    return "\ufeff" + [...meta, header, ...body].map((line) => line.map(csvCell).join(",")).join("\r\n") + "\r\n";
  }

  return { rowsForScope, toCsv, csvCell };
});
