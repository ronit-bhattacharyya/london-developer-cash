// Run with: node --test tests/test_change_feed_ui.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() { this.value = ""; this.textContent = ""; this.innerHTML = ""; this.events = {}; }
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
  return { get, run: (code) => vm.runInContext(code, context) };
}

test("feed leads with cited tracker events, separates failures, and filters boroughs", async () => {
  const ui = setup();
  ui.run(`state.boroughs = [{ lpa_code: 'A', lpa_name: 'Alpha' }, { lpa_code: 'B', lpa_name: 'Beta' }];
    state.changelog = [
      { run_at_utc: '2027-01-05T12:00:00Z', outcome: 'failed', gates_passed: null, event_schema_version: 2, error: 'Gate failed', diff: {} },
      { run_at_utc: '2027-01-04T12:00:00Z', outcome: 'completed', gates_passed: true, event_schema_version: 2, diff: {events: []} },
      { run_at_utc: '2027-01-03T12:00:00Z', outcome: 'completed', gates_passed: true, event_schema_version: 2, diff: {events: []} },
      { run_at_utc: '2027-01-02T12:00:00Z', outcome: 'completed', gates_passed: true, event_schema_version: 2, diff: {events: [
        { kind: 'report_recorded', lpa_code: 'A', lpa_name: 'Alpha', reporting_year: '2025/26', source_url: 'https://example.test/report' },
        { kind: 'record_changed', lpa_code: 'A', lpa_name: 'Alpha', reporting_year: '2025/26', changed_fields: ['status'],
          before: { title: 'Route A', status: 'unallocated', citation: {source_url: 'https://example.test/before', page_number: '1', verbatim_row_label: 'Original row'} },
          after: { title: 'Route A', status: 'allocated_unspent', citation: {source_url: 'https://example.test/after', page_number: '2', verbatim_row_label: 'Revised row'} } },
        { kind: 'record_removed', lpa_code: 'B', lpa_name: 'Beta', reporting_year: '2025/26', record: {title: 'Route B', citation: {source_url: 'https://example.test/removed', page_number: '3', verbatim_row_label: 'B row'}} }
      ]} },
      { run_at_utc: '2027-01-01T12:00:00Z', gates_passed: true, parsed_source: 'parsed', diff: {new_pots_count: 4, removed_pots_count: 3, compliance_transitions: []} }
    ]; populateChangelogFilter(); renderChangelog();`);
  let output = ui.get("changelogBody").innerHTML;
  assert.match(output, /latest refresh did not complete/);
  assert.match(output, /Statement now recorded as published/);
  assert.match(output, /status unallocated → allocated unspent/);
  assert.match(output, /does not establish a council withdrawal/);
  assert.match(output, /Previous evidence.*Original row/);
  assert.match(output, /Current evidence.*Revised row/);
  assert.match(output, /Reporting period 2025\/26/);
  assert.match(output, /Record evidence and a complete borough breakdown were not preserved/);
  assert.match(output, /<details><summary>Technical history/);
  assert.equal((output.match(/class="changelog-item"/g) || []).length, 4);

  ui.get("changelogFilter").value = "B";
  await ui.get("changelogFilter").dispatch("change");
  output = ui.get("changelogBody").innerHTML;
  assert.match(output, /Route B/);
  assert.doesNotMatch(output, /Route A|Statement now recorded as published|older tracker run recorded/);
  assert.match(output, /Older aggregate-only summaries appear under All coverage entries/);
});

test("a failed check with no events cannot be mistaken for a clean no-change check", () => {
  const ui = setup();
  ui.run("state.changelog = [{run_at_utc: '2027-01-01T12:00:00Z', outcome: 'failed', event_schema_version: 2, diff: {}}]; renderChangelog();");
  assert.match(ui.get("changelogBody").innerHTML, /incomplete check cannot establish whether anything changed/);
});


test("interrupted refreshes and unknown coverage metadata are not shown as a clean check", () => {
  const ui = setup();
  ui.run(`state.changelog = [
    {run_at_utc:'2027-01-02T12:00:00Z', outcome:'interrupted', event_schema_version:2, diff:{events:[]}},
    {run_at_utc:'2027-01-01T12:00:00Z', outcome:'completed', gates_passed:true, event_schema_version:2,
      diff:{events:[{kind:'coverage_metadata_unknown', lpa_code:'A', lpa_name:'Alpha', changed_fields:['source_url']},
        {kind:'coverage_metadata_available', lpa_code:'B', lpa_name:'Beta', changed_fields:['source_url']}]}}
  ]; renderChangelog();`);
  const output = ui.get("changelogBody").innerHTML;
  assert.match(output, /refresh was interrupted/);
  assert.match(output, /coverage information became unavailable/);
  assert.match(output, /coverage information is now recorded/);
  assert.match(output, /does not establish a funding change/);
  assert.match(output, /does not establish a council withdrawal/);
  assert.doesNotMatch(output, /No material updates were recorded/);
});


test("a reporting-year rollover is not described as a same-report status change", () => {
  const ui = setup();
  ui.run(`state.changelog = [{run_at_utc:'2027-01-01T12:00:00Z', outcome:'completed', gates_passed:true,
    event_schema_version:2, diff:{events:[{kind:'coverage_changed', lpa_code:'A', lpa_name:'Alpha',
      changed_fields:['reporting_year'], previous_status:'missing_2025_26', current_status:'published_on_time',
      before:{reporting_year:'2024/25'}, after:{reporting_year:'2025/26'}}]}}]; renderChangelog();`);
  const output = ui.get("changelogBody").innerHTML;
  assert.match(output, /reporting period changed from 2024\/25 to 2025\/26/);
  assert.match(output, /statuses refer to different reports/);
  assert.doesNotMatch(output, /statement status changed from/);
});
