"""Exercise publication badges, health fallback, and quarantine filtering in standalone.html."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the standalone UI")
def test_publication_status_and_quarantine_ui() -> None:
    repo = Path(__file__).resolve().parent.parent
    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const html = fs.readFileSync('web/standalone.html', 'utf8');
const src = html.match(/<script>\s*([\s\S]*?)<\/script>/i)[1];
const body = src.slice(0, src.lastIndexOf('    (async () => {'));
const els = {};
const el = (id) => (els[id] ||= { value: '', innerHTML: '', textContent: '', addEventListener() {}, querySelectorAll: () => [] });
let nextHealth = {};
const ctx = vm.createContext({
  document: { getElementById: el, createElement: () => el('_tmp'), querySelectorAll: () => [] },
  fetch: async () => ({ ok: true, json: async () => nextHealth }),
  setTimeout, console,
});
vm.runInContext(body, ctx);
const badge = (b) => vm.runInContext(`statusBadge(${JSON.stringify(b)})`, ctx);
const noDate = badge({ compliance_status: 'published_on_time', publication_date: null });
assert.match(noDate, /Published/);
assert.doesNotMatch(noDate, /on time/);
assert.match(badge({ compliance_status: 'published_on_time', publication_date: '2026-12-30' }), /Published on time/);
const qOnly = badge({ compliance_status: 'published_date_unknown', quarantined: true });
assert.match(qOnly, /Published; date unknown/);
assert.match(qOnly, /Quarantined/);
assert.match(badge({ compliance_status: 'legacy_transition', quarantined: true }), /Legacy/);
assert.doesNotMatch(badge({ compliance_status: 'legacy_transition', quarantined: true }), /Quarantined/);
(async () => {
  nextHealth = { built_at_utc: '2027-01-01T00:00:00Z', pots_indexed: 5, skipped_mcil: 0, quarantined_lpas: 1, lpa_compliance_breakdown: { published_on_time: 1, published_late: 1, published_date_unknown: 3 } };
  await ctx.fetchHealth();
  assert.match(el('healthBox').innerHTML, /5 published \(1 on time, 1 late, 3 date unknown\)/);
  nextHealth = { ...nextHealth, published_lpas: 6 };
  await ctx.fetchHealth();
  assert.match(el('healthBox').innerHTML, /6 published/);
  vm.runInContext('state.boroughs = [{lpa_code:"E1",lpa_name:"A",compliance_status:"published_date_unknown",quarantined:true},{lpa_code:"E2",lpa_name:"B",compliance_status:"published_on_time"}];', ctx);
  el('scoreFilter').value = 'quarantined';
  ctx.renderScorecard();
  assert.match(el('scorecardBody').innerHTML, /E1/);
  assert.doesNotMatch(el('scorecardBody').innerHTML, /E2/);
  el('scoreFilter').value = 'published';
  ctx.renderScorecard();
  assert.match(el('scorecardBody').innerHTML, /E1[\s\S]*E2/);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    node_bin = shutil.which("node")
    assert node_bin is not None
    res = subprocess.run([node_bin, "-e", script], cwd=repo, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr + "\n" + res.stdout
