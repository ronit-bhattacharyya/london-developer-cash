const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { rowsForScope, toCsv, csvCell } = require('../web/comparison.js');

const boroughs = [
  { lpa_code:'A', lpa_name:'Alpha', compliance_status:'published_on_time', unspent_borough_cil_gbp:0, retained_s106_gbp:null, retained_s106_not_reported:true, source_url:'https://council.test/a' },
  { lpa_code:'B', lpa_name:'Beta', compliance_status:'missing_2025_26', unspent_borough_cil_gbp:null, unspent_borough_cil_withheld:true, retained_s106_gbp:null, retained_s106_not_reported:true },
  { lpa_code:'MDC-OPDC', lpa_name:'OPDC overlap', compliance_status:'published_on_time', needs_human_review:true, unspent_borough_cil_withheld:true, retained_s106_withheld:true },
];
const records = [
  { pot_id:'a1', lpa_code:'A', lpa_name:'Alpha', reporting_year:'2024/25', status:'unallocated', funding_stream:'S106', amount_gbp:12, site_address:'="Road, café"', citation:{source_url:'https://council.test/a',page_number:'2',verbatim_row_label:'Label, "quoted"'} },
  { pot_id:'a2', lpa_code:'A', lpa_name:'Alpha', reporting_year:'2025/26', status:'allocated_unspent', funding_stream:'Borough_CIL', amount_gbp:31, site_address:'Funded project', citation:{source_url:'https://council.test/b',page_number:'4',verbatim_row_label:'Funded'} },
  { pot_id:'a3', lpa_code:'A', lpa_name:'Alpha', reporting_year:'2025/26', status:'unverified', funding_stream:'S106', amount_gbp:999, site_address:'Under review', citation:{source_url:'https://council.test/c',page_number:'8',verbatim_row_label:'Unknown'} },
  { pot_id:'m1', lpa_code:'MDC-OPDC', lpa_name:'OPDC overlap', status:'allocated_unspent', funding_stream:'S106', amount_gbp:null, citation:{source_url:'https://council.test/d',page_number:'9',verbatim_row_label:'Missing amount'} },
];
const scope = { view:'coverage', borough:'', coverage:'', status:'', stream:'', sort:'name' };

test('coverage preserves zero, unknown, withheld and overlap without adding amounts', () => {
  const rows = rowsForScope(boroughs, records, scope);
  assert.equal(rows.length, 6);
  assert.equal(rows.find((r) => r.authority_code === 'A' && r.measure.includes('CIL')).amount, 0);
  assert.equal(rows.find((r) => r.authority_code === 'B' && r.measure.includes('CIL')).amount_state, 'withheld');
  assert.equal(rows.find((r) => r.authority_code === 'A' && r.measure.includes('S106')).amount_state, 'unknown');
  assert.ok(rows.every((r) => r.basis === 'Not available in index' && r.caveat.includes('not a cycling budget')));
  assert.equal(rows.filter((r) => r.authority_code === 'MDC-OPDC').length, 2);
});

test('project views and filters retain periods, sources, status and unverified safeguards', () => {
  const opportunities = rowsForScope(boroughs, records, {...scope,view:'opportunities',stream:'S106'});
  assert.deepEqual(opportunities.map((r) => r.record_id), ['a1']);
  assert.equal(opportunities[0].year, '2024/25');
  assert.equal(opportunities[0].page, '2');
  const funded = rowsForScope(boroughs, records, {...scope,view:'funded'});
  assert.deepEqual(funded.map((r) => r.record_id), ['a2','m1']);
  assert.equal(funded[1].amount_state, 'unknown');
  const gaps = rowsForScope(boroughs, records, {...scope,view:'gaps',status:'unverified'});
  assert.equal(gaps.length, 1);
  assert.equal(gaps[0].amount, null);
  assert.equal(gaps[0].amount_state, 'withheld');
  const all = rowsForScope(boroughs, records, {...scope,view:'all'});
  assert.equal(all.length, records.length);
  assert.equal(all.find((r) => r.record_id === 'a3').amount, null);
  assert.deepEqual(rowsForScope(boroughs, records, {...scope,view:'funded',borough:'B'}), []);
});

test('CSV includes scope even when empty, quotes Unicode and protects spreadsheet formulas', () => {
  const narrowed = {...scope,view:'opportunities',stream:'S106'};
  const rows = rowsForScope(boroughs, records, narrowed);
  const csv = toCsv(rows, narrowed, '2027-01-01T00:00:00Z', {time:'2027-01-02T00:00:00Z', outcome:'failed'});
  assert.match(csv, /"Matching measures","1"/);
  assert.match(csv, /"Last tracker run","2027-01-02T00:00:00Z"/);
  assert.match(csv, /"Last run outcome","failed"/);
  assert.match(csv, /"'=\"\"Road, café\"\""/);
  assert.match(csv, /"Label, ""quoted"""/);
  assert.match(csv, /"2024\/25"/);
  assert.equal(csvCell(' \t=1+1'), '"\' \t=1+1"');
  assert.equal(csvCell('@SUM(A1:A2)'), '"\'@SUM(A1:A2)"');
  assert.match(toCsv([], {...narrowed,borough:'B'}, null), /"Matching measures","0"/);
});

test('comparison links restore the same scope and do not override shared search links', () => {
  const html = fs.readFileSync(path.join(__dirname, '../web/standalone.html'), 'utf8');
  const functions = html.slice(html.indexOf('    function comparisonScope()'), html.indexOf('    function renderScorecard()'));
  const options = {scoreView:['coverage','opportunities'],scoreBorough:['','A'],scoreFilter:['','published_on_time'],scoreStatus:['','unallocated'],scoreStream:['','S106'],scoreSort:['name','cil']};
  const controls = Object.fromEntries(Object.entries(options).map(([id, values]) => [id,{value:values[0],options:values.map((value) => ({value}))}]));
  let tab = '';
  const context = vm.createContext({URL,window:{location:{href:'https://example.test/?view=search'}},document:{getElementById:(id) => controls[id]},switchTab:(name) => {tab=name;}});
  vm.runInContext(functions, context);
  const desired = {view:'opportunities',borough:'A',coverage:'published_on_time',status:'unallocated',stream:'S106',sort:'cil'};
  const url = context.comparisonUrl(desired);
  context.window.location.href = url;
  context.restoreComparisonFromUrl();
  assert.equal(tab, 'scorecard');
  assert.deepEqual(JSON.parse(JSON.stringify(context.comparisonScope())), desired);
  tab = '';
  context.window.location.href = url.replace('view=compare','view=search');
  context.restoreComparisonFromUrl();
  assert.equal(tab, '');
});
