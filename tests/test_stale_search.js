const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const INLINE_SCRIPT_RE = /<script>\s*([\s\S]*?)<\/script>/i;

class Element {
  constructor() { this.value = ''; this.textContent = ''; this.html = ''; this.children = []; this.events = {}; this.dataset = {}; }
  set innerHTML(value) { this.html = value; this.children = []; }
  get innerHTML() { return this.html + this.children.map(child => child.innerHTML).join(''); }
  appendChild(child) { this.children.push(child); }
  replaceChildren(...nodes) { this.html = ''; this.children = nodes; }
  addEventListener(type, fn) { (this.events[type] ||= []).push(fn); }
  dispatch(type) { return Promise.all((this.events[type] || []).map(fn => fn({target:this, preventDefault(){}}))); }
  querySelector() { return new Element(); }
  querySelectorAll() { return []; }
}
function setup({ borough = '', query = '' } = {}) {
  const html = fs.readFileSync('web/standalone.html', 'utf8');
  const script = html.match(INLINE_SCRIPT_RE)[1];
  const source = script.slice(0, script.lastIndexOf('    (async () => {'));
  const elements = {}, get = id => elements[id] ||= new Element();
  get('boroughSelect').value = borough;
  get('queryInput').value = query;
  const requests = [];
  const quickChip = new Element();
  quickChip.dataset = {borough:'Wandsworth', query:'unspent cycling', stream:''};
  const context = vm.createContext({document:{getElementById:get, createElement:() => new Element(), querySelectorAll:(selector) => selector === '#quickChips .chip' ? [quickChip] : []},
    fetch:(url, options) => new Promise(resolve => requests.push({url, options, resolve})), navigator:{}, setTimeout, console});
  vm.runInContext(source, context);
  async function complete(index, data, ok = true) {
    requests[index].resolve({ok, status:ok ? 200 : 500, json:async () => data});
    await new Promise(resolve => setImmediate(resolve));
  }
  return {get, requests, complete, context, quickChip};
}

test('inline script extraction accepts upper-case HTML tags', () => {
  assert.equal('<SCRIPT>sample()</SCRIPT>'.match(INLINE_SCRIPT_RE)[1], 'sample()');
});

test('blank query submits browse-all search across all coverage entries or a chosen borough', async () => {
  const ui = setup();
  const browseAll = ui.get('searchForm').dispatch('submit');
  assert.equal(ui.requests.length, 1);
  assert.deepEqual(JSON.parse(ui.requests[0].options.body), {
    query: '', borough: null, funding_stream: null, status: null, max_clawback_months: null, sort_by: null, offset: 0, top_k: 25,
  });
  await ui.complete(0, {results: [], total_matches: 0, sort_by: 'amount_desc'});
  await browseAll;
  assert.match(ui.get('searchState').textContent, /Browsing: All coverage entries/);

  ui.get('boroughSelect').value = 'Wandsworth';
  await ui.get('boroughSelect').dispatch('change');
  const browseBorough = ui.get('searchForm').dispatch('submit');
  assert.equal(ui.requests.length, 2);
  assert.equal(JSON.parse(ui.requests[1].options.body).borough, 'Wandsworth');
  assert.equal(JSON.parse(ui.requests[1].options.body).query, '');
  await ui.complete(1, {results: [], total_matches: 0, sort_by: 'amount_desc'});
  await browseBorough;
  assert.match(ui.get('searchState').textContent, /Browsing: Wandsworth/);
});

test('switching borough or filters clears results, draft and example query', async () => {
  const ui = setup();
  await ui.quickChip.dispatch('click');
  await ui.complete(0, {results:[], councillor_question_draft:'Wandsworth draft'});
  assert.match(ui.get('searchFeedback').innerHTML, /Wandsworth draft/);
  ui.get('boroughSelect').value = 'Southwark';
  await ui.get('boroughSelect').dispatch('change');
  assert.equal(ui.get('queryInput').value, '');
  assert.equal(ui.get('searchFeedback').innerHTML, '');
  assert.equal(ui.get('resultsContainer').innerHTML, '');
  ui.get('queryInput').value = 'cycle routes';
  await ui.get('queryInput').dispatch('input');
  ui.get('boroughSelect').value = 'Ealing';
  await ui.get('boroughSelect').dispatch('change');
  assert.equal(ui.get('queryInput').value, 'cycle routes');
  ui.get('statusFilter').value = 'spent_in_year';
  await ui.get('statusFilter').dispatch('change');
  assert.match(ui.get('searchState').textContent, /Press Search/);
});

test('filter changes clear an example query and preserve the unrelated scorecard FOI draft', async () => {
  const ui = setup();
  await ui.quickChip.dispatch('click');
  await ui.complete(0, {results:[]});
  const foiArea = ui.get('scorecardFoiArea');
  foiArea.innerHTML = 'Southwark FOI draft';
  ui.get('statusFilter').value = 'spent_in_year';
  await ui.get('statusFilter').dispatch('change');
  assert.equal(ui.get('queryInput').value, '');
  assert.equal(foiArea.innerHTML, 'Southwark FOI draft');
});

test('quick borough chips clear an FOI draft for the previous borough', async () => {
  const ui = setup();
  const foiArea = ui.get('scorecardFoiArea');
  foiArea.innerHTML = 'Southwark FOI draft';
  await ui.quickChip.dispatch('click');
  assert.equal(foiArea.innerHTML, '');
  assert.equal(ui.get('boroughSelect').value, 'Wandsworth');
});

test('late and failed searches cannot revive old results or actions', async () => {
  const ui = setup();
  const old = ui.get('searchForm').dispatch('submit');
  ui.get('boroughSelect').value = 'Wandsworth';
  await ui.get('boroughSelect').dispatch('change');
  ui.get('queryInput').value = 'cycling';
  await ui.get('queryInput').dispatch('input');
  const current = ui.get('searchForm').dispatch('submit');
  await ui.complete(1, {results:[], councillor_question_draft:'Current question'});
  await current;
  await ui.complete(0, {results:[], councillor_question_draft:'Stale Southwark question'});
  await old;
  assert.match(ui.get('searchFeedback').innerHTML, /Current question/);
  assert.doesNotMatch(ui.get('searchFeedback').innerHTML, /Stale/);
  const failed = ui.get('searchForm').dispatch('submit');
  await ui.complete(2, {}, false);
  await failed;
  assert.match(ui.get('searchState').textContent, /Search failed/);
  assert.doesNotMatch(ui.get('searchFeedback').innerHTML, /Current question|Stale/);
});

test('late information requests do not restore a draft after borough changes', async () => {
  const ui = setup();
  const target = ui.get('scorecardFoiArea');
  const pending = ui.context.loadFoiInto('E09000028', target);
  ui.get('boroughSelect').value = 'Ealing';
  await ui.get('boroughSelect').dispatch('change');
  await ui.complete(0, {lpa_name:'Southwark', lpa_code:'E09000028', foi_draft:'Old draft'});
  await pending;
  assert.equal(target.innerHTML, '');
});

test('offset pagination appends results and ignores stale pages after borough change', async () => {
  const ui = setup();
  const pot = (id, amt) => ({
    pot_id: id, lpa_code: 'E09000028', lpa_name: 'Southwark', funding_stream: 'S106',
    status: 'unallocated', amount_gbp: amt, description: id,
    citation: { source_url: 'https://southwark.gov.uk/ifs', page_number: 1, verbatim_row_label: id },
  });
  const first = ui.get('searchForm').dispatch('submit');
  await ui.complete(0, { results: [pot('P1', 500000)], total_matches: 2, sort_by: 'amount_desc' });
  await first;
  const page2 = ui.context.runSearch(null, { offset: 1, append: true });
  assert.equal(JSON.parse(ui.requests[1].options.body).offset, 1);
  await ui.complete(1, { results: [pot('P2', 100000)], total_matches: 2, sort_by: 'amount_desc' });
  await page2;
  assert.match(ui.get('resultsContainer').innerHTML, /P1.*P2/s);

  const stalePage = ui.context.runSearch(null, { offset: 2, append: true });
  ui.get('boroughSelect').value = 'Wandsworth';
  await ui.get('boroughSelect').dispatch('change');
  await ui.complete(2, { results: [pot('P3', 50000)], total_matches: 3, sort_by: 'amount_desc' });
  await stalePage;
  assert.equal(ui.get('resultsContainer').innerHTML, '');
});
