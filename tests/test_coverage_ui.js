// Run with: node --test tests/test_coverage_ui.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() {
    this.value = "";
    this.textContent = "";
    this._html = "";
    this.children = [];
    this.events = {};
    this.dataset = {};
    this.named = {};
  }
  set innerHTML(value) {
    this._html = value;
    this.children = [];
    this.named = {};
    for (const match of value.matchAll(/id="([^"]+)"/g)) this.named[`#${match[1]}`] = new Element();
    if (value.includes("<textarea")) this.named.textarea = new Element();
    if (value.includes('class="btn btn-sm btn-outline copy-foi"')) this.named[".copy-foi"] = new Element();
    if (value.includes("copy-foi-status")) this.named[".copy-foi-status"] = new Element();
  }
  get innerHTML() { return this._html + this.children.map((child) => child.innerHTML).join(""); }
  addEventListener(type, callback) { (this.events[type] ||= []).push(callback); }
  dispatch(type) { return Promise.all((this.events[type] || []).map((fn) => fn({ target: this, preventDefault() {} }))); }
  appendChild(child) { this.children.push(child); }
  querySelector(selector) { return this.named[selector] || null; }
  querySelectorAll() { return []; }
}

function setup() {
  const html = fs.readFileSync(path.join(__dirname, "../web/standalone.html"), "utf8");
  const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
  const source = script.slice(0, script.lastIndexOf("    (async () => {"));
  const elements = {};
  const get = (id) => elements[id] ||= new Element();
  get("boroughSelect").value = "Ealing";
  get("queryInput").value = "cycling";
  const requests = [];
  const fetch = (url) => new Promise((resolve) => requests.push({ url, resolve }));
  const written = [];
  let clipboardFails = false;
  const navigator = { clipboard: { writeText: async (text) => {
    if (clipboardFails) throw new Error("denied");
    written.push(text);
  } } };
  const document = { getElementById: get, createElement: () => new Element(), querySelectorAll: () => [] };
  const context = vm.createContext({ document, fetch, navigator, setTimeout() {}, console });
  vm.runInContext(source, context);
  return {
    get, requests, written,
    render: (data) => context.renderSearchResults(data),
    search: () => context.runSearch(),
    failCopy: () => { clipboardFails = true; },
  };
}

function gap(name, code, extra = {}) {
  return { abstained: true, borough_filter: name, lpa_code: code, foi_recommended: true, results: [], ...extra };
}

test("missing, review, partial, legacy, no-match and ambiguous cases have distinct messages", () => {
  const ui = setup();
  const feedback = ui.get("searchFeedback");
  const results = ui.get("resultsContainer");
  ui.render(gap("Ealing", "E09000009", { compliance_status: "missing_2025_26", message: "has not published" }));
  assert.match(feedback.innerHTML, /Ealing.*2025\/26 report not verified/);
  assert.match(feedback.innerHTML, /figures are unknown/i);
  assert.doesNotMatch(feedback.innerHTML, /has not published/);
  assert.match(feedback.innerHTML, /Ask the council for this information/);

  ui.render(gap("Croydon", "E09000008", { quarantined: true }));
  assert.match(feedback.innerHTML, /Croydon.*2025\/26 figures under review/);
  assert.match(feedback.innerHTML, /values are unknown/);

  ui.render(gap("Kingston", "E09000021", { quarantined: true, withheld_funding_streams: ["Borough_CIL"] }));
  assert.match(feedback.innerHTML, /Borough_CIL.*withheld/);
  assert.match(feedback.innerHTML, /Independently verified streams remain searchable/);

  ui.render({ abstained: false, borough_filter: "Kingston", lpa_code: "E09000021", withheld_funding_streams: ["Borough_CIL"], results: [{ lpa_name: "Kingston", site_address: "Verified S106", pot_id: "1", funding_stream: "S106", status: "unallocated", amount_gbp: 3, citation: { page_number: "1", verbatim_row_label: "Verified S106" } }] });
  assert.match(feedback.innerHTML, /Kingston.*2025\/26 partial coverage/);
  assert.match(feedback.innerHTML, /Ask the council for this information/);
  assert.match(results.innerHTML, /Verified S106/);

  ui.render(gap("London Legacy Development Corporation", "MDC-LLDC", { compliance_status: "legacy_transition" }));
  assert.match(feedback.innerHTML, /legacy authority \(2025\/26\)/);
  assert.match(feedback.innerHTML, /current authority holds the records/);

  ui.render({ abstained: true, foi_recommended: false, compliance_status: "ambiguous_planning_reference", message: "Select an LPA", results: [] });
  assert.match(feedback.innerHTML, /More information needed/);
  assert.match(feedback.innerHTML, /Select an LPA/);
  assert.doesNotMatch(feedback.innerHTML, /Ask the council/);
  ui.render({ results: [] });
  assert.match(results.innerHTML, /No matching funding records/);
});

test("request preview copies edited text and gives a manual fallback", async () => {
  const ui = setup();
  ui.render(gap("Ealing", "E09000009", { compliance_status: "missing_2025_26" }));
  const feedback = ui.get("searchFeedback");
  const area = feedback.querySelector("#abstainFoiArea");
  const opening = feedback.querySelector("#abstainFoiBtn").dispatch("click");
  assert.match(ui.requests[0].url, /E09000009\/foi/);
  ui.requests[0].resolve({ ok: true, json: async () => ({ lpa_name: "Ealing", lpa_code: "E09000009", foi_draft: "Ealing 2025/26 [Your name]" }) });
  await opening;
  const panel = area.children[0];
  assert.match(panel.innerHTML, /will not be sent automatically/);
  const preview = panel.querySelector("textarea");
  preview.value = "Ealing 2025/26, sender Jane";
  await panel.querySelector(".copy-foi").dispatch("click");
  assert.deepEqual(ui.written, ["Ealing 2025/26, sender Jane"]);
  ui.failCopy();
  await panel.querySelector(".copy-foi").dispatch("click");
  assert.match(panel.querySelector(".copy-foi-status").textContent, /Copy failed.*manually/);
  assert.equal(preview.value, "Ealing 2025/26, sender Jane");
});

test("changing borough clears an opened draft and ignores delayed old drafts", async () => {
  const ui = setup();
  ui.render(gap("Ealing", "E09000009", { compliance_status: "missing_2025_26" }));
  const feedback = ui.get("searchFeedback");
  const opening = feedback.querySelector("#abstainFoiBtn").dispatch("click");
  ui.requests[0].resolve({ ok: true, json: async () => ({ lpa_name: "Ealing", lpa_code: "E09000009", foi_draft: "Ealing draft" }) });
  await opening;
  assert.equal(feedback.querySelector("#abstainFoiArea").children[0].querySelector("textarea").value, "Ealing draft");
  ui.get("boroughSelect").value = "Croydon";
  await ui.get("boroughSelect").dispatch("change");
  assert.equal(feedback.innerHTML, "");

  ui.get("boroughSelect").value = "Ealing";
  await ui.get("boroughSelect").dispatch("change");
  ui.render(gap("Ealing", "E09000009", { compliance_status: "missing_2025_26" }));
  const oldArea = feedback.querySelector("#abstainFoiArea");
  const delayed = feedback.querySelector("#abstainFoiBtn").dispatch("click");
  ui.get("boroughSelect").value = "Croydon";
  await ui.get("boroughSelect").dispatch("change");
  ui.requests[1].resolve({ ok: true, json: async () => ({ lpa_name: "Ealing", lpa_code: "E09000009", foi_draft: "Stale Ealing draft" }) });
  await delayed;
  assert.equal(feedback.innerHTML, "");
  assert.equal(oldArea.children.length, 0);
  ui.render(gap("Croydon", "E09000008", { quarantined: true }));
  const area = feedback.querySelector("#abstainFoiArea");
  const next = feedback.querySelector("#abstainFoiBtn").dispatch("click");
  ui.requests[2].resolve({ ok: true, json: async () => ({ lpa_name: "Croydon", lpa_code: "E09000008", foi_draft: "Croydon draft" }) });
  await next;
  assert.equal(area.children[0].querySelector("textarea").value, "Croydon draft");
  assert.doesNotMatch(area.children[0].innerHTML, /Ealing/);
});

test("service failure is an error rather than a missing report", async () => {
  const ui = setup();
  const search = ui.search();
  ui.requests[0].resolve({ ok: false, status: 503 });
  await search;
  assert.match(ui.get("searchState").textContent, /Search failed/);
  assert.match(ui.get("searchFeedback").innerHTML, /Search error/);
  assert.doesNotMatch(ui.get("searchFeedback").innerHTML, /report not verified|Ask the council/);
});
