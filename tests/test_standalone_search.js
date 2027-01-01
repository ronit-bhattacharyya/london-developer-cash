// Run with: node --test tests/test_standalone_search.js
// Execute the actual standalone-page script with a small DOM and controlled API responses.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(value = "") {
    this.value = value;
    this.textContent = "";
    this._html = "";
    this.children = [];
    this.events = {};
    this.dataset = {};
  }
  set innerHTML(value) { this._html = value; this.children = []; }
  get innerHTML() { return this._html + this.children.map((child) => child.innerHTML).join(""); }
  addEventListener(type, callback) { (this.events[type] ||= []).push(callback); }
  dispatch(type) {
    return Promise.all((this.events[type] || []).map((callback) => callback({ target: this, preventDefault() {} })));
  }
  appendChild(child) { this.children.push(child); }
  querySelector() { return new Element(); }
  querySelectorAll() { return []; }
}

function setup() {
  const html = fs.readFileSync(path.join(__dirname, "../web/standalone.html"), "utf8");
  const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
  // Initial health/borough/map loading is unrelated to search and is exercised by the app.
  const source = script.slice(0, script.lastIndexOf("    (async () => {"));
  const elements = {};
  const get = (id) => elements[id] ||= new Element();
  get("boroughSelect").value = "Southwark";
  get("queryInput").value = "Mandela Way cycle infrastructure Old Kent Road S106";
  get("inferredStatusFilter").checked = true;
  const exampleChip = new Element();
  exampleChip.dataset = { borough: "Southwark", query: "Mandela Way cycle infrastructure Old Kent Road S106" };
  const requests = [];
  const document = {
    getElementById: get,
    createElement: () => new Element(),
    querySelectorAll: (selector) => selector === "#quickChips .chip" ? [exampleChip] : [],
  };
  const fetch = (url, options) => new Promise((resolve, reject) => requests.push({ url, options, resolve, reject }));
  const context = vm.createContext({ document, fetch, navigator: {}, setTimeout, console });
  vm.runInContext(source, context);
  const complete = async (index, data, ok = true) => {
    requests[index].resolve({ ok, status: ok ? 200 : 500, json: async () => data });
    await new Promise((resolve) => setImmediate(resolve));
  };
  const search = () => get("searchForm").dispatch("submit");
  const change = async (id, value, type = "change") => { get(id).value = value; await get(id).dispatch(type); };
  return { get, requests, complete, search, change, useExample: () => exampleChip.dispatch("click") };
}

function hit(borough, title) {
  return { lpa_name: borough, site_address: title, pot_id: title, description: title, funding_stream: "S106", status: "allocated_unspent", amount_gbp: 1, citation: { page_number: "1", verbatim_row_label: title } };
}

test("borough changes clear example, results and drafts; missing reports cannot restore old actions", async () => {
  const ui = setup();
  await ui.useExample();
  await ui.complete(0, { results: [hit("Southwark", "Mandela Way")], councillor_question_draft: "Southwark question" });
  assert.match(ui.get("resultsContainer").innerHTML, /Mandela Way/);
  assert.match(ui.get("searchState").textContent, /Applied search: Southwark/);

  await ui.change("boroughSelect", "Wandsworth");
  assert.equal(ui.get("queryInput").value, "");
  assert.equal(ui.get("resultsContainer").innerHTML, "");
  assert.equal(ui.get("searchFeedback").innerHTML, "");
  assert.match(ui.get("searchState").textContent, /Press Search/);
  await ui.change("queryInput", "cycle routes", "input");
  const second = ui.search();
  await ui.complete(1, { results: [hit("Wandsworth", "Wandsworth Bridge")] });
  await second;
  assert.match(ui.get("resultsContainer").innerHTML, /Wandsworth Bridge/);

  await ui.change("boroughSelect", "Ealing");
  assert.equal(ui.get("queryInput").value, "cycle routes", "deliberate text is preserved");
  assert.equal(ui.get("resultsContainer").innerHTML, "");
  const missing = ui.search();
  await ui.complete(2, { abstained: true, lpa_code: "Ealing", message: "Report missing", results: [] });
  await missing;
  assert.match(ui.get("searchFeedback").innerHTML, /Report missing/);
  assert.doesNotMatch(ui.get("searchFeedback").innerHTML + ui.get("resultsContainer").innerHTML, /Southwark|Wandsworth/);
});

test("rapid changes and delayed responses never revive old results, including after errors", async () => {
  const ui = setup();
  const older = ui.search();
  await ui.change("boroughSelect", "Wandsworth");
  await ui.change("queryInput", "cycling", "input");
  const newer = ui.search();
  await ui.complete(1, { results: [hit("Wandsworth", "Current result")] });
  await newer;
  await ui.complete(0, { results: [hit("Southwark", "Stale result")], councillor_question_draft: "Stale draft" });
  await older;
  assert.match(ui.get("resultsContainer").innerHTML, /Current result/);
  assert.doesNotMatch(ui.get("resultsContainer").innerHTML + ui.get("searchFeedback").innerHTML, /Stale/);

  await ui.change("statusFilter", "unallocated");
  assert.equal(ui.get("resultsContainer").innerHTML, "");
  const failing = ui.search();
  await ui.complete(2, {}, false);
  await failing;
  assert.match(ui.get("searchState").textContent, /Search failed/);
  assert.doesNotMatch(ui.get("resultsContainer").innerHTML + ui.get("searchFeedback").innerHTML, /Current result|Stale/);
});

test("filter edits and cleared text remove actions, then browse the selected borough", async () => {
  const ui = setup();
  const first = ui.search();
  await ui.complete(0, { results: [hit("Southwark", "Mandela Way")] });
  await first;
  await ui.change("streamFilter", "S106");
  assert.equal(ui.get("resultsContainer").innerHTML, "");
  assert.match(ui.get("searchState").textContent, /Press Search/);
  await ui.change("queryInput", "", "input");
  const browse = ui.search();
  const payload = JSON.parse(ui.requests[1].options.body);
  assert.equal(payload.query, "");
  assert.equal(payload.borough, "Southwark");
  await ui.complete(1, { results: [hit("Southwark", "Browsed record")] });
  await browse;
  assert.match(ui.get("searchState").textContent, /browsing/);
  assert.match(ui.get("resultsContainer").innerHTML, /Browsed record/);
  await ui.change("boroughSelect", "");
  await ui.search();
  assert.equal(ui.requests.length, 2);
  assert.match(ui.get("searchState").textContent, /Choose a borough or enter a search term/);
  assert.equal(ui.get("searchFeedback").innerHTML, "");
});

test("a late response cannot restore results after a no-match search or cleared query", async () => {
  const ui = setup();
  const older = ui.search();
  await ui.change("boroughSelect", "Wandsworth");
  await ui.change("queryInput", "no such place", "input");
  const newer = ui.search();
  await ui.complete(1, { results: [] });
  await newer;
  assert.match(ui.get("resultsContainer").innerHTML, /No matching/);
  await ui.complete(0, { results: [hit("Southwark", "Old Mandela Way")], councillor_question_draft: "Old draft" });
  await older;
  assert.match(ui.get("resultsContainer").innerHTML, /No matching/);
  assert.doesNotMatch(ui.get("resultsContainer").innerHTML + ui.get("searchFeedback").innerHTML, /Old/);

  const pending = ui.search();
  await ui.change("queryInput", "", "input");
  await ui.complete(2, { results: [hit("Wandsworth", "Late result")] });
  await pending;
  assert.equal(ui.get("resultsContainer").innerHTML, "");
  assert.match(ui.get("searchState").textContent, /Press Search/);
});

test("inferred status, conflict override and reset use the selected filters", async () => {
  const ui = setup();
  await ui.change("queryInput", "unspent cycling", "input");
  const first = ui.search();
  let payload = JSON.parse(ui.requests[0].options.body);
  assert.equal(payload.apply_inferred_status, true);
  assert.equal(payload.status, null);
  await ui.complete(0, {
    results: [hit("Southwark", "Unallocated cycling")],
    status_filter: { inferred_unspent: true, inferred_unspent_active: true, conflict: false },
    match_explanation: "Results can include broader topic matches.",
  });
  await first;
  assert.match(ui.get("resultsContainer").innerHTML, /Unallocated cycling/);
  assert.match(ui.get("searchFeedback").children.map((el) => el.textContent).join(" "), /Allocated funds may already be committed/);
  assert.match(ui.get("searchFeedback").children.map((el) => el.textContent).join(" "), /broader topic matches/);

  await ui.change("statusFilter", "spent_in_year");
  const conflicting = ui.search();
  payload = JSON.parse(ui.requests[1].options.body);
  assert.equal(payload.status, "spent_in_year");
  assert.equal(payload.apply_inferred_status, true);
  await ui.complete(1, {
    results: [],
    status_filter: { inferred_unspent: true, inferred_unspent_active: true, conflict: true },
  });
  await conflicting;
  assert.match(ui.get("searchFeedback").children.map((el) => el.textContent).join(" "), /selected status conflicts/);
  assert.match(ui.get("resultsContainer").innerHTML, /No matching/);
  assert.doesNotMatch(ui.get("resultsContainer").innerHTML, /Unallocated cycling/);

  ui.get("inferredStatusFilter").checked = false;
  await ui.get("inferredStatusFilter").dispatch("change");
  const override = ui.search();
  payload = JSON.parse(ui.requests[2].options.body);
  assert.equal(payload.status, "spent_in_year");
  assert.equal(payload.apply_inferred_status, false);
  const spent = { ...hit("Southwark", "Spent cycling"), status: "spent_in_year" };
  await ui.complete(2, {
    results: [spent],
    status_filter: { inferred_unspent: true, inferred_unspent_active: false, conflict: false },
  });
  await override;
  assert.match(ui.get("resultsContainer").innerHTML, /Spent cycling/);
  assert.match(ui.get("searchFeedback").children.map((el) => el.textContent).join(" "), /filter is off/);

  await ui.change("streamFilter", "S106");
  await ui.change("clawbackFilter", "24");
  await ui.get("resetFilters").dispatch("click");
  assert.equal(ui.get("statusFilter").value, "");
  assert.equal(ui.get("streamFilter").value, "");
  assert.equal(ui.get("clawbackFilter").value, "");
  assert.equal(ui.get("inferredStatusFilter").checked, true);
  assert.equal(ui.get("queryInput").value, "unspent cycling");
  assert.equal(ui.get("resultsContainer").innerHTML, "");
  assert.match(ui.get("searchState").textContent, /Filters reset/);
  const reset = ui.search();
  payload = JSON.parse(ui.requests[3].options.body);
  assert.equal(payload.status, null);
  assert.equal(payload.funding_stream, null);
  assert.equal(payload.max_clawback_months, null);
  assert.equal(payload.apply_inferred_status, true);
  await ui.complete(3, { results: [hit("Southwark", "Unallocated cycling")] });
  await reset;
  assert.match(ui.get("resultsContainer").innerHTML, /Unallocated cycling/);
  assert.doesNotMatch(ui.get("resultsContainer").innerHTML, /Spent cycling/);
});

test("deadline coverage distinguishes unknown dates from no matches", async () => {
  const ui = setup();
  await ui.change("clawbackFilter", "12");
  const pending = ui.search();
  await ui.complete(0, { results: [], lpa_code: "E09000028", deadline_coverage: { eligible_records: 8, known_dates: 0, unknown_dates: 8, expired_dates: 0 } });
  await pending;
  const coverage = ui.get("searchFeedback").children.find(el => /Deadlines cannot be assessed/.test(el.textContent));
  assert.ok(coverage);
  assert.ok(coverage.children.some(el => el.textContent === "Ask the council for this information"));
  const second = ui.search();
  await ui.complete(1, { results: [], lpa_code: "E09000028", deadline_coverage: { eligible_records: 8, known_dates: 5, unknown_dates: 3, expired_dates: 1 } });
  await second;
  assert.match(ui.get("searchFeedback").children.map(el => el.textContent).join(" "), /5 of 8.*3 have unknown dates.*1 recorded deadline/);
});
