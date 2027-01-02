"""Exercise publication badges using the standalone page's actual JavaScript."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the standalone UI")
def test_publication_badges_do_not_invent_timing() -> None:
    repo = Path(__file__).resolve().parent.parent
    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync('web/standalone.html', 'utf8');
const js = html.slice(html.indexOf('    const publishedStatuses ='), html.indexOf('    async function copyText'));
const ctx = {esc: String};
vm.createContext(ctx);
vm.runInContext(js + '\nthis.badge = statusBadge;', ctx);
const noDate = ctx.badge({compliance_status: 'published_on_time', publication_date: null});
assert.match(noDate, /Published/);
assert.doesNotMatch(noDate, /on time/);
const known = ctx.badge({compliance_status: 'published_on_time', publication_date: '2026-12-30'});
assert.match(known, /Published on time/);
const review = ctx.badge({compliance_status: 'published_date_unknown', needs_human_review: true});
assert.match(review, /Published; date unknown/);
assert.match(review, /Quarantined/);
"""
    subprocess.run([shutil.which("node"), "-e", script], cwd=repo, check=True, capture_output=True, text=True)
