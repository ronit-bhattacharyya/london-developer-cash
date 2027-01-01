"use client";

import React, { useEffect, useRef, useState } from "react";

const API_BASE = process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8000";

interface HotspotRef {
  id: string;
  name: string;
  distance_m: number;
}

interface SearchHit {
  pot_id: string;
  score: number;
  lpa_code: string;
  lpa_name: string;
  funding_stream: string;
  category: string;
  status: string;
  amount_gbp: number | null;
  reporting_year?: string | null;
  clawback_state?: "unknown" | "upcoming" | "expired";
  planning_ref?: string | null;
  site_address?: string | null;
  ward?: string | null;
  clawback_expiry_date?: string | null;
  clawback_months_left?: number | null;
  nearest_hotspot?: HotspotRef | null;
  description: string;
  data_quality_caveat?: string;
  councillor_question_draft?: string;
  citation: {
    source_url: string;
    page_number: string;
    table_ref?: string | null;
    verbatim_row_label: string;
  };
}

interface BoroughRow {
  lpa_code: string;
  lpa_name: string;
  compliance_status: string;
  needs_human_review?: number | boolean;
  quarantined?: boolean;
  reconciliation_flags?: string[];
  quarantined_funding_streams?: string[];
  unspent_borough_cil_withheld?: boolean;
  unspent_borough_cil_not_reported?: boolean;
  unspent_borough_cil_gbp?: number | null;
  retained_s106_withheld?: boolean;
  retained_s106_not_reported?: boolean;
  retained_s106_gbp?: number | null;
  indexed_unspent_transport_withheld?: boolean;
  indexed_unspent_transport_not_reported?: boolean;
  indexed_unspent_transport_gbp?: number | null;
  indexed_transport_pots: number;
  ncil_open_bidding_window?: string | null;
}

const gbp = (v?: number | null) =>
  v == null ? "Unknown" : `£${Math.round(v).toLocaleString("en-GB")}`;

export default function LCCBoroughSearchPage() {
  const [boroughs, setBoroughs] = useState<BoroughRow[]>([]);
  const [health, setHealth] = useState<any>(null);
  const [selectedBorough, setSelectedBorough] = useState<string>("");
  const [query, setQuery] = useState<string>("");
  const [stream, setStream] = useState<string>("");
  const [status, setStatus] = useState<string>("");
  const [applyInferredStatus, setApplyInferredStatus] = useState(true);
  const [maxClawback, setMaxClawback] = useState<string>("");
  const [loading, setLoading] = useState<boolean>(false);
  const [response, setResponse] = useState<any>(null);
  const [foiText, setFoiText] = useState<string | null>(null);
  const [foiError, setFoiError] = useState<string | null>(null);
  const [foiCopyFeedback, setFoiCopyFeedback] = useState("");
  const [copyFeedback, setCopyFeedback] = useState<{ potId: string; message: string } | null>(null);
  const [searchState, setSearchState] = useState("Choose a borough and search.");
  const searchVersion = useRef(0);

  useEffect(() => {
    fetch(`${API_BASE}/api/health`).then((r) => r.json()).then(setHealth).catch(() => {});
    fetch(`${API_BASE}/api/boroughs`)
      .then((r) => r.json())
      .then((d) => setBoroughs(d.boroughs || []))
      .catch(() => {});
  }, []);

  function invalidateSearch(message = "Search changed. Press Search to apply your changes.") {
    searchVersion.current += 1;
    setResponse(null);
    setFoiText(null);
    setFoiError(null);
    setFoiCopyFeedback("");
    setCopyFeedback(null);
    setLoading(false);
    setSearchState(message);
  }

  async function runSearch(e?: React.FormEvent) {
    if (e) e.preventDefault();
    invalidateSearch();
    const version = searchVersion.current;
    const trimmedQuery = query.trim();
    const borough = selectedBorough === "__all__" ? null : selectedBorough || null;
    if (!trimmedQuery && !borough) {
      setSearchState("Choose a borough or enter a search term, then select Find funding.");
      return;
    }
    const filters = [stream, status, maxClawback ? `within ${maxClawback} months` : ""].filter(Boolean);
    const summary = `${borough || "All coverage entries"}${trimmedQuery ? ` — “${trimmedQuery}”` : " — browsing indexed records"}${filters.length ? ` (${filters.join(", ")})` : ""}`;
    setLoading(true);
    setSearchState(`Searching: ${summary}`);
    try {
      const res = await fetch(`${API_BASE}/api/search`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: trimmedQuery,
          borough,
          funding_stream: stream || null,
          status: status || null,
          apply_inferred_status: applyInferredStatus,
          max_clawback_months: maxClawback ? Number(maxClawback) : null,
          top_k: 10,
        }),
      });
      if (!res.ok) throw new Error(`Search failed (${res.status}).`);
      const data = await res.json();
      if (version !== searchVersion.current) return;
      setResponse(data);
      setSearchState(`Applied search: ${summary}`);
    } catch {
      if (version === searchVersion.current) setSearchState("Search failed. Please try again.");
    } finally {
      if (version === searchVersion.current) setLoading(false);
    }
  }

  async function loadFoi(code: string) {
    const version = searchVersion.current;
    setFoiText(null);
    setFoiError(null);
    setFoiCopyFeedback("");
    try {
      const res = await fetch(`${API_BASE}/api/boroughs/${code}/foi`);
      if (!res.ok) throw new Error("Unable to load request draft.");
      const data = await res.json();
      if (version === searchVersion.current) setFoiText(data.foi_draft);
    } catch {
      if (version === searchVersion.current) setFoiError("Unable to load the request. Please try again.");
    }
  }

  async function copyFoi() {
    if (!foiText) return;
    const version = searchVersion.current;
    try {
      await navigator.clipboard.writeText(foiText);
      if (version === searchVersion.current) setFoiCopyFeedback("Request copied.");
    } catch {
      if (version === searchVersion.current) setFoiCopyFeedback("Copy failed. Select the request above and copy it manually.");
    }
  }

  async function copyQuestion(hit: SearchHit) {
    if (!hit.councillor_question_draft) return;
    const version = searchVersion.current;
    try {
      await navigator.clipboard.writeText(hit.councillor_question_draft);
      if (version === searchVersion.current) setCopyFeedback({ potId: hit.pot_id, message: "Question copied." });
    } catch {
      if (version === searchVersion.current) setCopyFeedback({ potId: hit.pot_id, message: "Copy failed. Select the question above and copy it manually." });
    }
  }

  const activeBoroughMeta = boroughs.find((b) => b.lpa_name === selectedBorough);
  const coverageName = response?.borough_filter || response?.lpa_name || response?.lpa_code || "This authority";
  const coverageYear = response?.reporting_year || "2025/26";
  const legacyCoverage = response?.compliance_status === "legacy_transition";
  const coverageGap = legacyCoverage || response?.quarantined || response?.compliance_status === "missing_2025_26" || response?.foi_recommended;
  const scopedStreams: string[] = Array.isArray(response?.withheld_funding_streams) ? response.withheld_funding_streams : [];

  return (
    <main className="min-h-screen bg-slate-50 text-slate-900 p-6 md:p-10 max-w-6xl mx-auto">
      <header className="flex flex-col md:flex-row md:items-center md:justify-between gap-4 border-b border-slate-200 pb-6">
        <div>
          <span className="inline-block text-xs font-semibold uppercase tracking-wider bg-emerald-100 text-emerald-800 px-2.5 py-1 rounded-full">
            London IFS Tracker • Independent civic data
          </span>
          <h1 className="text-3xl font-bold mt-2">Find funding for safer streets in your borough</h1>
          <p className="text-slate-600 mt-1">
            Explore cycling and transport funding in councils’ 2025/26 Infrastructure Funding Statements, with links to the original sources. A recorded balance is not necessarily available to spend.
          </p>
          <a href="#incident-help" className="text-sm text-blue-700 underline">Need to report a road incident?</a>
        </div>
        {health && (
          <details className="bg-white border border-slate-200 rounded-xl p-3 text-xs text-slate-600 shadow-sm"><summary>Data update</summary>
            <div><strong>Data last built:</strong> {new Date(health.built_at_utc).toLocaleString("en-GB")}</div>
            <div>
              <strong>Transport records indexed:</strong> {health.pots_indexed} (identified Mayoral CIL rows excluded: {health.skipped_mcil}
              {health.quarantined_lpas != null ? ` • Authorities under review: ${health.quarantined_lpas}` : ""})
            </div>
          </details>
        )}
      </header>

      {/* Search Form */}
      <form onSubmit={runSearch} className="mt-6 bg-white p-5 rounded-2xl border border-slate-200 shadow-sm space-y-4">
        <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
          <div>
            <label htmlFor="react-borough" className="block text-xs font-semibold text-slate-600 mb-1">Choose your borough</label>
            <select
              id="react-borough"
              value={selectedBorough}
              onChange={(e) => { setSelectedBorough(e.target.value); invalidateSearch(); }}
              className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm bg-white"
            >
              <option value="">Choose a borough</option>
              <option value="__all__">All coverage entries</option>
              {boroughs.map((b) => {
                const suffix =
                  b.compliance_status === "missing_2025_26"
                    ? " (2025/26 not verified)"
                    : b.needs_human_review || b.quarantined
                    ? " (Quarantined)"
                    : b.compliance_status === "legacy_transition"
                    ? " (Legacy)"
                    : "";
                return (
                  <option key={b.lpa_code} value={b.lpa_name}>
                    {b.lpa_name}
                    {suffix}
                  </option>
                );
              })}

            </select>
          </div>
          <div className="md:col-span-3">
            <label htmlFor="react-query" className="block text-xs font-semibold text-slate-600 mb-1">What are you looking for? (optional)</label>
            <div className="flex gap-2">
              <input
                id="react-query"
                value={query}
                onChange={(e) => { setQuery(e.target.value); invalidateSearch(); }}
                placeholder="For example, cycle parking or a street name"
                className="flex-1 min-w-0 border border-slate-300 rounded-lg px-3 py-2 text-sm"
              />
              <button
                type="submit"
                disabled={loading}
                className="bg-blue-700 hover:bg-blue-800 text-white font-semibold px-5 py-2 rounded-lg text-sm"
              >
                {loading ? "Searching..." : "Find funding"}
              </button>
            </div>
          </div>
        </div>

        <details><summary className="cursor-pointer text-sm font-semibold text-blue-700">Advanced filters</summary>
        <div className="flex flex-wrap gap-3 items-center text-xs mt-3">
          <select
            aria-label="Funding stream"
            value={stream}
            onChange={(e) => { setStream(e.target.value); invalidateSearch(); }}
            className="border border-slate-300 rounded-lg px-2.5 py-1.5 bg-white"
          >
            <option value="">All Funding Streams</option>
            <option value="S106">Section 106 (S106)</option>
            <option value="Borough_CIL">Strategic Borough CIL</option>
            <option value="Neighbourhood_CIL">Neighbourhood CIL (NCIL)</option>
          </select>
          <select aria-label="Funding status" value={status} onChange={(e) => { setStatus(e.target.value); invalidateSearch(); }} className="border border-slate-300 rounded-lg px-2.5 py-1.5 bg-white">
            <option value="">All statuses</option>
            <option value="unallocated">Unallocated</option>
            <option value="allocated_unspent">Allocated but unspent</option>
            <option value="secured_not_received">Secured, not received</option>
            <option value="spent_in_year">Spent</option>
            <option value="allocation_reported">Allocation reported; balance unknown</option>
            <option value="unverified">Under review</option>
          </select>
          <label className="flex items-center gap-2"><input type="checkbox" checked={applyInferredStatus} onChange={(e) => { setApplyInferredStatus(e.target.checked); invalidateSearch(); }} /> Apply unspent filter inferred from search</label>
          <button type="button" className="border border-slate-300 rounded-lg px-2.5 py-1.5" onClick={() => { setStream(""); setStatus(""); setMaxClawback(""); setApplyInferredStatus(true); invalidateSearch("Filters reset. Press Search to apply your changes."); }}>Reset filters</button>
          <select
            aria-label="Funding deadline"
            value={maxClawback}
            onChange={(e) => { setMaxClawback(e.target.value); invalidateSearch(); }}
            className="border border-slate-300 rounded-lg px-2.5 py-1.5 bg-white"
          >
            <option value="">Any funding deadline</option>
            <option value="12">Expiring within 12 months</option>
            <option value="24">Expiring within 24 months</option>
          </select>
          {activeBoroughMeta && (
            <div className="ml-auto text-slate-600">
              Unspent Borough CIL: <strong>
                {activeBoroughMeta.unspent_borough_cil_withheld
                  ? "Withheld"
                  : activeBoroughMeta.unspent_borough_cil_not_reported
                  ? "Not reported"
                  : gbp(activeBoroughMeta.unspent_borough_cil_gbp)}
              </strong> • Retained S106:{" "}
              <strong>
                {activeBoroughMeta.retained_s106_withheld
                  ? "Withheld"
                  : activeBoroughMeta.retained_s106_not_reported
                  ? "Not reported"
                  : gbp(activeBoroughMeta.retained_s106_gbp)}
              </strong>
              {Boolean(activeBoroughMeta.needs_human_review || activeBoroughMeta.quarantined) && (
                <span
                  title={(activeBoroughMeta.reconciliation_flags || []).join(" | ")}
                  className="ml-2 inline-block bg-red-100 text-red-800 font-semibold px-2 py-0.5 rounded"
                >
                  (Some figures under review)
                </span>
              )}
            </div>
          )}
        </div>
        </details>
      </form>

      <p role="status" aria-live="polite" className="mt-4 text-sm text-slate-600">{searchState}</p>
      {response?.status_filter?.inferred_unspent && <p className="mt-3 text-sm text-amber-900" role="status">
        {response.status_filter.conflict ? "The selected status conflicts with the inferred search filter. Change a filter and search again."
          : !response.status_filter.inferred_unspent_active ? "The inferred unspent filter is off; results can include spent or unreceived funding."
          : response.status_filter.inferred_kind === "unallocated" ? "The search is limited to supported unallocated balances."
          : "The search is limited to supported unallocated and allocated-but-unspent balances. Allocated funding may already be committed."}
      </p>}
      {response?.deadline_coverage && maxClawback && <div className="mt-3 text-sm text-amber-900" role="status">
        {response.deadline_coverage.eligible_records === 0 ? "No records match the other filters before the deadline window."
          : response.deadline_coverage.known_dates === 0 ? `None of the ${response.deadline_coverage.eligible_records} records has a recorded deadline. Deadlines cannot be assessed.`
          : `${response.deadline_coverage.known_dates} of ${response.deadline_coverage.eligible_records} records have recorded deadlines; ${response.deadline_coverage.unknown_dates} are unknown and ${response.deadline_coverage.expired_dates} have passed.`}
        {response.deadline_coverage.unknown_dates > 0 && response.lpa_code && <button type="button" className="ml-2 underline" onClick={() => loadFoi(response.lpa_code)}>Ask the council for this information</button>}
      </div>}
      {response && !response.abstained && !response.borough_unresolved && !response.results?.length && (
        <p className="mt-4 text-sm text-slate-600">No matching funding records found. Try clearing a filter or broadening your search.</p>
      )}

      {/* Unresolved Borough Filter Banner */}
      {response?.borough_unresolved && (
        <div className="mt-6 bg-amber-50 border border-amber-300 rounded-2xl p-5">
          <h2 className="font-bold text-amber-900">Unrecognised Borough / LPA Filter — Fail-Closed</h2>
          <p className="text-sm text-amber-800 mt-1">{response.message}</p>
        </div>
      )}

      {/* Coverage gaps and request preview */}
      {response?.abstained && (
        <div className="mt-6 bg-amber-50 border border-amber-300 rounded-2xl p-5">
          <h2 className="font-bold text-amber-900">
            {legacyCoverage ? `${coverageName}: legacy authority (${coverageYear})`
              : response.quarantined ? `${coverageName}: ${coverageYear} figures under review`
              : coverageGap ? `${coverageName}: ${coverageYear} report not verified by this tracker`
              : "More information needed"}
          </h2>
          <p className="text-sm text-amber-800 mt-1">
            {legacyCoverage ? `The tracker has no verified ${coverageYear} line-item data for this legacy authority. Check which current authority holds the records; figures are unknown.`
              : response.quarantined ? (scopedStreams.length
                ? `${scopedStreams.join(", ")} figures are withheld while under review. Independently verified streams remain searchable; clear the stream filter to see them.`
                : `The tracker has withheld ${coverageYear} figures for ${coverageName} while they are reviewed. Their values are unknown.`)
              : coverageGap ? `The tracker has not verified ${coverageName}'s ${coverageYear} Infrastructure Funding Statement. This does not establish whether it was published. Funding figures are unknown.`
              : response.message}
          </p>
          {Array.isArray(response.reconciliation_flags) && response.reconciliation_flags.length > 0 && (
            <ul className="mt-2 list-disc pl-5 text-xs text-amber-900 space-y-0.5">
              {response.reconciliation_flags.map((flag: string, i: number) => (
                <li key={i}>{flag}</li>
              ))}
            </ul>
          )}
          {coverageGap && response.lpa_code && <button
            onClick={() => loadFoi(response.lpa_code)}
            className="mt-3 bg-amber-700 text-white text-xs font-semibold px-4 py-2 rounded-lg"
          >
            {legacyCoverage ? "Ask the responsible authority for this information" : "Ask the council for this information"}
          </button>}
        </div>
      )}

      {Array.isArray(response?.withheld_funding_streams) && response.withheld_funding_streams.length > 0 && !response?.abstained && (
        <div className="mt-4 bg-amber-50 border border-amber-300 rounded-xl p-4 text-sm text-amber-900">
          <strong>{coverageName}: {coverageYear} partial coverage.</strong>{" "}
          {response.withheld_funding_streams.join(", ")} figures are under review and withheld. Independently verified streams remain searchable.
          {response.lpa_code && <button onClick={() => loadFoi(response.lpa_code)} className="ml-2 bg-amber-700 text-white text-xs font-semibold px-3 py-2 rounded-lg">Ask the council for this information</button>}
        </div>
      )}
      {response?.withheld_funding_streams_by_lpa && !response?.abstained && (
        <div className="mt-4 bg-amber-50 border border-amber-300 rounded-xl p-4 text-sm text-amber-900">
          <strong>2025/26 figures under review:</strong>{" "}
          {Object.entries(response.withheld_funding_streams_by_lpa as Record<string, string[]>)
            .map(([code, streams]) => `${boroughs.find((b) => b.lpa_code === code)?.lpa_name || code}: ${streams.includes("ALL_FUNDING_STREAMS") ? "all funding streams" : streams.join(", ")}`)
            .join(" • ")}
          <span> Other independently verified streams remain searchable. Select an authority to request its information.</span>
        </div>
      )}

      {foiError && <p role="status" className="mt-3 text-sm text-red-800">{foiError}</p>}
      {foiText && (
        <div className="mt-3 bg-amber-50 border border-amber-200 rounded-xl p-4 text-sm">
          <p><strong>Request preview — {coverageName}</strong></p>
          <p>Review the request and replace the sender placeholders. It will not be sent automatically.</p>
          <textarea aria-label="Editable information request" value={foiText} onChange={(event) => { setFoiText(event.target.value); setFoiCopyFeedback(""); }} className="mt-2 w-full min-h-72 bg-white border border-amber-200 rounded-lg p-3 text-xs" />
          <button type="button" onClick={copyFoi} className="mt-2 bg-amber-700 text-white text-xs font-semibold px-3 py-2 rounded-lg">Copy request</button>
          <span role="status" className="ml-2">{foiCopyFeedback}</span>
        </div>
      )}

      {/* Results List */}
      <section className="mt-6 space-y-4">
        {(response?.results || []).map((hit: SearchHit) => (
          <article key={hit.pot_id} className="bg-white border border-slate-200 rounded-2xl p-5 shadow-sm">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-xs font-bold bg-slate-100 text-slate-800 px-2 py-0.5 rounded">
                    {hit.lpa_name}
                  </span>
                  <span className="text-xs font-semibold bg-indigo-100 text-indigo-800 px-2 py-0.5 rounded">
                    {hit.funding_stream.replace("_", " ")}
                  </span>
                  <span className={`text-xs font-semibold px-2 py-0.5 rounded ${hit.status === "unallocated" ? "bg-emerald-100 text-emerald-800" : hit.status === "allocated_unspent" || hit.status === "allocation_reported" ? "bg-amber-100 text-amber-900" : "bg-slate-100 text-slate-800"}`}>
                    {({unallocated:"Unallocated", allocated_unspent:"Allocated but unspent", spent_in_year:"Spent", secured_not_received:"Secured, not received", allocation_reported:"Allocation reported; balance unknown", unverified:"Under review"} as Record<string, string>)[hit.status] || "Status unknown"}
                  </span>
                  <span className="text-xs bg-slate-100 text-slate-800 px-2 py-0.5 rounded">
                    {hit.clawback_state === "upcoming" ? `Funding deadline: ${hit.clawback_expiry_date}` : hit.clawback_state === "expired" ? `Deadline passed: ${hit.clawback_expiry_date}` : "Deadline not recorded"}
                  </span>
                </div>
                <h3 className="text-lg font-bold mt-2">{hit.site_address || hit.ward}</h3>
                <p className="text-sm text-slate-700 mt-1">{hit.description}</p>
                <p className="text-xs text-slate-600 mt-1">Reporting period: {hit.reporting_year || "not supplied"}</p>
                {hit.data_quality_caveat && (
                  <p className="text-xs font-semibold text-amber-800 mt-1">{hit.data_quality_caveat}</p>
                )}
              </div>
              <div className="text-right">
                <div className="text-2xl font-extrabold text-blue-800">{gbp(hit.amount_gbp)}</div>
                <div className="text-xs text-slate-600">{hit.status === "spent_in_year" ? "Reported expenditure" : hit.status === "allocation_reported" ? "Reported allocation; balance unknown" : "Reported amount"}</div>
                {hit.planning_ref && <div className="text-xs text-slate-500">Ref: {hit.planning_ref}</div>}
              </div>
            </div>

            {hit.nearest_hotspot && (
              <div className="mt-3 text-xs bg-red-50 border border-red-200 text-red-900 px-3 py-2 rounded-lg">
                <strong>Nearby road safety hotspot:</strong> {hit.nearest_hotspot.name} ({Math.round(hit.nearest_hotspot.distance_m)}m away). Proximity does not establish funding eligibility.
              </div>
            )}

            <div className="mt-3 pt-3 border-t border-slate-100 text-xs text-slate-500 flex flex-wrap justify-between gap-2">
              <span>
                <strong>Audit Citation:</strong> p.{hit.citation.page_number} — &ldquo;{hit.citation.verbatim_row_label}&rdquo;
              </span>
              <a
                href={hit.citation.source_url}
                target="_blank"
                rel="noreferrer"
                className="text-blue-700 font-semibold hover:underline"
              >
                Open Official Council PDF →
              </a>
            </div>
            {hit.councillor_question_draft && (
              <div className="mt-3 bg-blue-50 border border-blue-200 rounded-xl p-3 text-sm text-blue-950">
                <p><strong>Councillor question preview:</strong> {hit.councillor_question_draft}</p>
                <button type="button" onClick={() => copyQuestion(hit)} className="mt-2 bg-blue-700 text-white text-xs font-semibold px-3 py-2 rounded-lg">
                  Copy councillor question
                </button>
                <span role="status" className="ml-2">{copyFeedback?.potId === hit.pot_id ? copyFeedback.message : ""}</span>
              </div>
            )}
          </article>
        ))}
      </section>

      <footer className="mt-10 pt-4 border-t border-slate-200 text-xs text-slate-500 flex flex-wrap justify-between gap-2">
        <span>
          <strong>London IFS Tracker</strong> (<code>londonifs.org.uk</code>) — Independent pro bono civic-data tracker. Not affiliated with the GLA or any London council.
        </span>
        <span>
          Road safety incident?{" "}
          <a href="https://www.met.police.uk/" target="_blank" rel="noreferrer" className="text-blue-700 font-medium hover:underline">
            Metropolitan Police website
          </a>{" "}
          • Non-emergency: <strong>101</strong> • Emergency: <strong>999</strong>
        </span>
      </footer>
      {/* What this is / Key legal provisions */}
      <details className="mt-6 bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-4"><summary className="cursor-pointer font-semibold">About the data and reporting</summary>
        <div>
          <h2 className="text-lg font-bold text-slate-900">What this is</h2>
          <p className="text-sm text-slate-600 mt-1 max-w-4xl">
            When property developers build in London, councils can require them to fund local improvements. This free, independent tracker maintains a coverage register of 34 current London planning authorities plus 1 legacy transition entry (LLDC, whose planning powers returned to boroughs in December 2024). The register is not a claim that every authority has a published or indexed statement; check the borough list for published, missing, and quarantined records. <strong>Cycling and transport pots are indexed today</strong>; wider categories (parks, walking, schools, housing, and air quality) are planned roadmap work. Statements report obligations agreed, receipts, allocations, expenditure, and retained balances separately — a retained balance is not necessarily unallocated or freely available for a new project, and any deadline or spending restriction depends on the source record and, for S106, the individual agreement terms.
          </p>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-4 gap-3 text-xs text-slate-600">
          <div className="bg-slate-50 border border-slate-200 rounded-xl p-3">
            <strong className="block text-slate-900 mb-1">Infrastructure Funding Statements (IFS)</strong>
            Under <em>CIL Regs 2010, Reg 121A (Schedule 2)</em>, <em>contribution receiving authorities</em> must publish an annual statement by 31 December following the reported financial year detailing developer contributions agreed, received, allocated, spent, and retained. Reports not verified by this tracker are flagged rather than estimated.
          </div>
          <div className="bg-slate-50 border border-slate-200 rounded-xl p-3">
            <strong className="block text-slate-900 mb-1">Section 106 (S106)</strong>
            Under the <em>Town and Country Planning Act 1990, s.106</em>, planning obligations can require works or financial contributions. For monetary obligations, any repayment (<strong>clawback</strong>) depends on that agreement&apos;s specific spending and repayment terms.
          </div>
          <div className="bg-slate-50 border border-slate-200 rounded-xl p-3">
            <strong className="block text-slate-900 mb-1">CIL &amp; Neighbourhood CIL</strong>
            A per-square-metre charge under <em>CIL Regs 2010</em>. A local share (15% subject to a statutory cap, or 25% where the relevant neighbourhood plan or qualifying neighbourhood development order applies) passes to a parish or town council where one exists; where there is no parish or town council, the charging authority retains the share and must spend it to support development of the area that generated the receipts. Government guidance recommends engaging local communities on those spending decisions.
          </div>
          <div className="bg-slate-50 border border-slate-200 rounded-xl p-3">
            <strong className="block text-slate-900 mb-1">Mayoral CIL handling (project policy)</strong>
            Mayoral CIL (MCIL1/MCIL2) is collected on behalf of the Mayor for strategic transport infrastructure, including the Elizabeth line. The index filters rows it identifies as Mayoral CIL; this does not independently verify every differently labelled pass-through or every borough total.
          </div>
        </div>
        <div id="incident-help" className="bg-blue-50 border border-blue-200 rounded-xl p-3 text-xs text-blue-950">
          <strong>Not an incident-reporting tool:</strong> London IFS Tracker tracks developer funding only — it does not accept road collision or near-miss reports. To report a road traffic incident or upload camera footage, visit the{" "}
          <a href="https://www.met.police.uk/" target="_blank" rel="noreferrer" className="text-blue-700 font-semibold underline">
            Metropolitan Police website
          </a>{" "}
          (or City of London Police / British Transport Police where relevant), or call <strong>101</strong> for non-emergencies. In an emergency, always call <strong>999</strong>.
        </div>
      </details>

      <p className="mt-4 text-sm text-slate-600">
        The coverage selector marks published, not verified, legacy, and under-review entries. Figures under review are withheld; independently verified streams remain searchable.
      </p>

    </main>
  );
}
