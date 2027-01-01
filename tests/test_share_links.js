// Run with: node --test tests/test_share_links.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.checked = false; this.textContent = ""; this._html = ""; this.events = {}; this.children = []; this.named = {}; this.buttons = []; this.dataset = {}; }
  set innerHTML(value) {
    this._html = value; this.children = []; this.named = {};
    for (const match of value.matchAll(/id="([^"]+)"/g)) this.named[`#${match[1]}`] = new Element();
    this.buttons = Array.from(value.matchAll(/class="btn btn-sm copy-finding-link" data-finding-index="(\d+)"/g), (match) => {
      const b = new Element(); b.dataset.findingIndex = match[1]; b.nextElementSibling = new Element(); return b;
    });
  }
  get innerHTML() { return this._html + this.children.map((item) => item.innerHTML).join(""); }
  appendChild(child) { this.children.push(child); }
  addEventListener(type, fn) { (this.events[type] ||= []).push(fn); }
  dispatch(type) { return Promise.all((this.events[type] || []).map((fn) => fn({ target: this, preventDefault() {} }))); }
  querySelector(selector) { return this.named[selector] || null; }
  querySelectorAll(selector) { return selector === ".copy-finding-link" ? this.buttons : []; }
}

function setup(initial = "https://tracker.example/?compare_borough=Ealing&compare_view=1") {
  const html = fs.readFileSync(path.join(__dirname, "../web/standalone.html"), "utf8");
  const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
  const source = script.slice(0, script.lastIndexOf("    (async () => {"));
  const elements = {};
  const get = (id) => elements[id] ||= new Element();
  const events = {};
  const stack = [initial];
  let cursor = 0;
  const window = { location: { href: initial }, addEventListener: (name, fn) => (events[name] ||= []).push(fn) };
  window.history = {
    pushState(_state, _title, url) { stack.splice(++cursor); stack.push(url); window.location.href = url; },
    back() { if (cursor) window.location.href = stack[--cursor]; return Promise.all((events.popstate || []).map((fn) => fn())); },
  };
  const requests = [];
  const fetch = (url, options) => new Promise((resolve) => requests.push({ url, options, resolve }));
  const copied = [];
  let failCopy = false;
  const navigator = { clipboard: { writeText: async (text) => { if (failCopy) throw new Error("denied"); copied.push(text); } } };
  const document = { getElementById: get, createElement: () => new Element(), querySelectorAll: () => [] };
  const context = vm.createContext({ document, window, fetch, navigator, URL, URLSearchParams, setTimeout() {}, console });
  vm.runInContext(source, context);
  vm.runInContext('state.boroughs = [{lpa_code:"E09000028",lpa_name:"Southwark"},{lpa_code:"E09000009",lpa_name:"Ealing"}]', context);
  return { get, window, requests, copied, run: () => context.runSearch(), restore: () => context.restoreSearchFromUrl(), failCopy: () => { failCopy = true; } };
}

const hit = {
  pot_id: "E09000028-POT-013", lpa_code: "E09000028", lpa_name: "Southwark", reporting_year: "2025/26",
  share_identity: "a".repeat(64), share_revision: "b".repeat(64), funding_stream: "S106", status: "unallocated",
  site_address: "St John's & Borough Road", amount_gbp: 123, description: "Original evidence",
  citation: { source_url: "https://council.example/a.pdf", page_number: "12", verbatim_row_label: "St John's & Borough Road" },
};

function ok(data) { return { ok: true, status: 200, json: async () => data }; }
const tick = () => new Promise((resolve) => setImmediate(resolve));

test("search and finding links round-trip special characters, filters, and browser Back", async () => {
  const ui = setup();
  ui.get("boroughSelect").value = "Southwark";
  ui.get("queryInput").value = "St John's & Borough Road / £";
  ui.get("streamFilter").value = "S106";
  ui.get("statusFilter").value = "unallocated";
  ui.get("clawbackFilter").value = "12";
  ui.get("inferredStatusFilter").checked = false;
  const searching = ui.run();
  ui.requests[0].resolve(ok({ results: [hit] }));
  await searching;
  let url = new URL(ui.window.location.href);
  assert.equal(url.searchParams.get("q"), "St John's & Borough Road / £");
  assert.equal(url.searchParams.get("compare_borough"), "Ealing");
  assert.equal(url.searchParams.get("period"), "2025/26");
  const copyButton = ui.get("resultsContainer").buttons[0];
  await copyButton.dispatch("click");
  const shared = new URL(ui.copied[0]);
  assert.equal(shared.searchParams.get("finding"), hit.share_identity);
  assert.equal(shared.searchParams.get("finding_revision"), hit.share_revision);
  assert.equal(shared.searchParams.get("q"), "St John's & Borough Road / £");
  assert.equal(shared.searchParams.get("compare_borough"), null, "only intended public search is shared");
  assert.doesNotMatch(shared.href, /sender|contact|councillor_question/i);
  assert.equal(new URL(ui.window.location.href).searchParams.get("compare_borough"), "Ealing");

  const back = ui.window.history.back();
  ui.requests[1].resolve(ok({ results: [hit] }));
  await back;
  assert.equal(new URL(ui.window.location.href).searchParams.has("finding"), false);
  assert.equal(ui.get("queryInput").value, "St John's & Borough Road / £");
  assert.equal(ui.get("statusFilter").value, "unallocated");
  assert.equal(ui.get("clawbackFilter").value, "12");
  assert.equal(ui.get("inferredStatusFilter").checked, false);

  const fresh = setup(shared.href);
  const restore = fresh.restore();
  fresh.requests[0].resolve(ok({ results: [] }));
  await tick();
  assert.match(fresh.requests[1].url, new RegExp(`/api/findings/${hit.share_identity}`));
  fresh.requests[1].resolve(ok({ result: hit }));
  await restore;
  assert.match(fresh.get("sharedFindingArea").innerHTML, /Shared finding/);
  assert.match(fresh.get("sharedFindingArea").innerHTML, /Original evidence/);
  assert.equal(fresh.get("queryInput").value, "St John's & Borough Road / £");
});

test("copy fallback remains available and invalid links make no request", async () => {
  const ui = setup();
  ui.get("boroughSelect").value = "Southwark";
  ui.get("queryInput").value = "cycle";
  ui.get("inferredStatusFilter").checked = true;
  const searching = ui.run();
  ui.requests[0].resolve(ok({ results: [hit] }));
  await searching;
  ui.failCopy();
  const area = ui.get("shareSearchArea");
  await area.querySelector("#copySearchLink").dispatch("click");
  assert.match(area.querySelector("#copySearchStatus").textContent, /Copy failed.*manually/);
  assert.match(area.innerHTML, /aria-label="Search link" readonly/);

  const invalid = setup("https://tracker.example/?view=search&v=1&period=2025%2F26&borough=Southwark&q=cycle&inferred=1&finding=bad");
  await invalid.restore();
  assert.equal(invalid.requests.length, 0);
  assert.match(invalid.get("searchState").textContent, /invalid/);
  assert.match(invalid.get("sharedFindingArea").innerHTML, /not opened/);
});

test("missing or withheld finding is explained rather than replaced by a search hit", async () => {
  const ui = setup();
  ui.get("boroughSelect").value = "Southwark";
  ui.get("queryInput").value = "cycling";
  ui.get("inferredStatusFilter").checked = true;
  const searching = ui.run();
  ui.requests[0].resolve(ok({ results: [hit] }));
  await searching;
  await ui.get("resultsContainer").buttons[0].dispatch("click");
  const fresh = setup(ui.copied[0]);
  const restore = fresh.restore();
  fresh.requests[0].resolve(ok({ abstained: true, borough_filter: "Southwark", lpa_code: "E09000028", compliance_status: "missing_2025_26", foi_recommended: true, results: [] }));
  await tick();
  fresh.requests[1].resolve({ ok: false, status: 410, json: async () => ({ detail: "This finding's figures are withheld while under review." }) });
  await restore;
  assert.match(fresh.get("sharedFindingArea").innerHTML, /not opened.*withheld/);
  assert.doesNotMatch(fresh.get("sharedFindingArea").innerHTML, /Original evidence/);
  assert.match(fresh.get("searchFeedback").innerHTML, /report not verified/);
});
