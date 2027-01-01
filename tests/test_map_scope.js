// Run with: node --test tests/test_map_scope.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.textContent = ""; this.innerHTML = ""; this.events = {}; this.dataset = {}; }
  addEventListener(type, fn) { (this.events[type] ||= []).push(fn); }
  async dispatch(type) { await Promise.all((this.events[type] || []).map((fn) => fn({ target: this, preventDefault() {} }))); }
  querySelectorAll() { return []; }
  querySelector() { return new Element(); }
  appendChild() {}
}

function setup() {
  const html = fs.readFileSync(path.join(__dirname, "../web/standalone.html"), "utf8");
  const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
  const source = script.slice(0, script.lastIndexOf("    (async () => {"));
  const elements = {};
  const get = (id) => elements[id] ||= new Element();
  const document = { getElementById: get, querySelectorAll: () => [], createElement: () => new Element() };
  const context = vm.createContext({ document, window: { addEventListener() {} }, navigator: {}, setTimeout, console });
  vm.runInContext(source, context);
  const run = (source) => vm.runInContext(source, context);
  run(`state.boroughs = [
    { lpa_code: 'A', lpa_name: 'Alpha' },
    { lpa_code: 'B', lpa_name: 'Beta' },
    { lpa_code: 'C', lpa_name: 'Gamma' },
    { lpa_code: 'D', lpa_name: 'No records' }
  ];
  state.mapData = { records: [
    { pot_id: 'a1', lpa_code: 'A', lpa_name: 'Alpha', funding_stream: 'S106', status: 'unallocated', amount_gbp: 1, lat: 51.5, lon: -0.1, site_address: 'Mapped route', description: 'Mapped cycling', citation: {source_url: 'https://example.test/a', page_number: '1', verbatim_row_label: 'Mapped evidence'} },
    { pot_id: 'a2', lpa_code: 'A', lpa_name: 'Alpha', funding_stream: 'S106', status: 'allocated_unspent', amount_gbp: 2, lat: null, lon: null, site_address: 'Unmapped route', description: 'Unmapped cycling', citation: {source_url: 'https://example.test/b', page_number: '2', verbatim_row_label: 'Unmapped evidence'} },
    { pot_id: 'b1', lpa_code: 'B', lpa_name: 'Beta', funding_stream: 'S106', status: 'spent_in_year', amount_gbp: 3, lat: null, lon: null, site_address: 'Beta route', description: 'Beta cycling', citation: {source_url: 'https://example.test/c', page_number: '3', verbatim_row_label: 'Beta evidence'} },
    { pot_id: 'c1', lpa_code: 'C', lpa_name: 'Gamma', funding_stream: 'S106', status: 'unallocated', amount_gbp: 4, lat: 51.4, lon: -0.2, site_address: 'Gamma route', description: 'Gamma cycling', citation: {source_url: 'https://example.test/d', page_number: '4', verbatim_row_label: 'Gamma evidence'} }
  ], hotspots: [{ id: 'h1', lpa_code: 'A', name: 'Example junction', borough: 'Alpha', period: '2021–2025', fatal: 0, serious: 2, slight: 4, lat: 51.51, lon: -0.11 }] };
  populateMapBoroughFilter();`);
  return { get, run };
}

test("map preserves search scope, borough, and unmapped citations even without map tiles", async () => {
  const ui = setup();
  assert.match(ui.get("mapBoroughFilter").innerHTML, /No records/);
  ui.get("boroughSelect").value = "Alpha";
  ui.get("streamFilter").value = "S106";
  ui.get("queryInput").value = "cycling";
  ui.run("state.searchResultIds = ['a1', 'a2']; switchTab('map')");
  assert.equal(ui.get("mapBoroughFilter").value, "A");
  assert.equal(ui.get("mapStreamFilter").value, "S106");
  assert.match(ui.get("mapSummary").textContent, /1 of 2 records mapped • 1 road-safety hotspots/);
  assert.match(ui.get("mapScope").textContent, /limited to the 2 displayed results.*at most 10/);
  assert.match(ui.get("mapCanvas").innerHTML, /map could not load/);
  assert.match(ui.get("mapRecords").innerHTML, /Mapped evidence/);
  assert.match(ui.get("mapRecords").innerHTML, /Unmapped evidence/);
  assert.match(ui.get("mapRecords").innerHTML, /No coordinates recorded/);
  assert.match(ui.get("mapHotspots").innerHTML, /Example junction/);
  ui.run("switchTab('search')");
  assert.equal(ui.get("boroughSelect").value, "Alpha");
  assert.equal(ui.get("queryInput").value, "cycling");

  ui.run("switchTab('map')");
  ui.get("mapBoroughFilter").value = "B";
  await ui.get("mapBoroughFilter").dispatch("change");
  assert.equal(ui.get("boroughSelect").value, "Beta");
  assert.match(ui.get("mapSummary").textContent, /0 of 0 records mapped/);
  assert.match(ui.get("mapScope").textContent, /limited to the 2 displayed results/);
  await ui.get("mapResetScope").dispatch("click");
  assert.match(ui.get("mapSummary").textContent, /0 of 1 records mapped/);
  assert.match(ui.get("mapRecords").innerHTML, /Beta evidence/);
  assert.equal(ui.get("queryInput").value, "");

  ui.get("mapBoroughFilter").value = "C";
  await ui.get("mapBoroughFilter").dispatch("change");
  assert.match(ui.get("mapSummary").textContent, /1 of 1 records mapped/);
  assert.match(ui.get("mapRecords").innerHTML, /Gamma evidence/);
  ui.get("mapBoroughFilter").value = "D";
  await ui.get("mapBoroughFilter").dispatch("change");
  assert.equal(ui.get("boroughSelect").value, "No records");
  assert.match(ui.get("mapSummary").textContent, /0 of 0 records mapped/);
  assert.match(ui.get("mapRecords").innerHTML, /does not establish that no funding exists/);
});

test("map does not broaden a search whose text or deadline was not applied", async () => {
  const ui = setup();
  ui.get("boroughSelect").value = "Alpha";
  ui.get("queryInput").value = "unspent cycling";
  ui.run("switchTab('map')");
  assert.match(ui.get("mapSummary").textContent, /not yet applied/);
  assert.match(ui.get("mapScope").textContent, /cannot be applied.*until you run/);
  assert.doesNotMatch(ui.get("mapRecords").innerHTML, /Mapped route/);
  await ui.get("mapResetScope").dispatch("click");
  assert.match(ui.get("mapSummary").textContent, /1 of 2 records mapped/);
  assert.equal(ui.get("queryInput").value, "");
});

test("only records with both coordinates become map markers", () => {
  const ui = setup();
  ui.get("mapBoroughFilter").value = "A";
  ui.run(`globalThis.sources = { pots: { setData(data) { globalThis.potFeatures = data.features; } },
    hotspots: { setData(data) { globalThis.hotspotFeatures = data.features; } } };
    state.map = { getSource(name) { return sources[name]; } }; renderMapLayers();`);
  assert.equal(ui.run("potFeatures.length"), 1);
  assert.equal(ui.run("potFeatures[0].properties.pot_id"), "a1");
  assert.equal(ui.run("hotspotFeatures.length"), 1);
});

test("search hits remain in the map list if cached locations are missing or belong to different evidence", () => {
  const ui = setup();
  ui.get("boroughSelect").value = "Alpha";
  ui.get("queryInput").value = "cycling";
  ui.run(`state.searchResultIds = ['a1', 'new'];
    state.searchResults = [
      { pot_id: 'a1', lpa_code: 'A', lpa_name: 'Alpha', funding_stream: 'S106', status: 'unallocated', amount_gbp: 1, site_address: 'Changed route', description: 'Changed evidence', citation: { source_url: 'https://example.test/new', page_number: '8', verbatim_row_label: 'New evidence' } },
      { pot_id: 'new', lpa_code: 'A', lpa_name: 'Alpha', funding_stream: 'S106', status: 'allocated_unspent', amount_gbp: 2, site_address: 'New route', description: 'New record', citation: { source_url: 'https://example.test/newer', page_number: '9', verbatim_row_label: 'Newer evidence' } }
    ]; switchTab('map');`);
  assert.match(ui.get("mapSummary").textContent, /0 of 2 records mapped/);
  assert.match(ui.get("mapRecords").innerHTML, /New evidence/);
  assert.match(ui.get("mapRecords").innerHTML, /Newer evidence/);
  assert.match(ui.get("mapRecords").innerHTML, /Location unavailable in map data/);
});

test("map initialization failure and withheld funding do not hide the accessible list", () => {
  const ui = setup();
  ui.get("boroughSelect").value = "Alpha";
  ui.run(`state.mapData.withheld_funding_streams_by_lpa = { A: ['Borough_CIL'] };
    globalThis.maplibregl = { Map: class { constructor() { throw new Error('WebGL unavailable'); } } };
    window.maplibregl = maplibregl; switchTab('map');`);
  assert.match(ui.get("mapCanvas").innerHTML, /map could not load/);
  assert.match(ui.get("mapRecords").innerHTML, /Unmapped evidence/);
  assert.match(ui.get("mapWithheld").textContent, /Alpha: Borough_CIL/);
});
