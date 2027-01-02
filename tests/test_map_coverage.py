"""Map endpoint retains cited records even when coordinates are incomplete (#177)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

ROOT = Path(__file__).resolve().parent.parent


def test_map_returns_unmapped_records_and_explicit_review_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified_source_builder
) -> None:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    boroughs = (
        ("E09000028", "Southwark", [(51.5, -0.1, "unallocated"), (None, None, "allocated_unspent")]),
        ("E09000032", "Wandsworth", [(None, None, "spent_in_year"), (51.4, None, "unverified")]),
        ("E09000022", "Lambeth", [(51.45, -0.11, "allocation_reported")]),
    )
    for code, name, rows in boroughs:
        pots = [
            {
                "funding_stream": "S106",
                "category": "cycling_active_travel",
                "status": status,
                "amount_gbp": 1000,
                "site_address": f"{name} route {i}",
                "description": "Cycling project",
                "lat": lat,
                "lon": lon,
                "citation": {
                    "source_url": "https://example.test/statement.pdf",
                    "page_number": i,
                    "verbatim_row_label": f"{name} route {i}",
                },
            }
            for i, (lat, lon, status) in enumerate(rows, 1)
        ]
        record = {
            "lpa_code": code,
            "lpa_name": name,
            "reporting_year": "2025/26",
            "compliance_status": "published_on_time",
            "publication_date": "2026-10-01",
            "reconciliation_checks": {"needs_human_review": False},
            "transport_and_active_travel_pots": pots,
        }
        verified_source_builder["attach"](record)
        (parsed / f"{code}.json").write_text(json.dumps(record), encoding="utf-8")
    db_path = tmp_path / "map.db"
    build_index(parsed, ROOT / "config/london_lpas.csv", ROOT / "config/lcc_danger_hotspots_2026.json", db_path,
                raw_dir=verified_source_builder["raw_dir"])
    monkeypatch.setattr(api_main, "DB_PATH", db_path)
    client = TestClient(api_main.app)

    result = client.get("/api/map").json()
    assert result["counts"]["records"] == 3
    assert result["counts"]["geocoded_pots"] == 1
    assert result["counts"]["unmapped_records"] == 2
    assert result["counts"]["unspent_records"] == 2
    assert result["counts"]["unspent_geocoded_pots"] == 1
    assert result["counts"]["unspent_unmapped_records"] == 1
    assert len(result["records"]) == 3
    assert len(result["pots"]) == 1
    assert all(rec["lat"] is not None and rec["lon"] is not None for rec in result["pots"])
    unmapped = [rec for rec in result["records"] if rec["lat"] is None or rec["lon"] is None]
    assert len(unmapped) == 2
    assert all(rec["status"] not in ("unverified", "allocation_reported") for rec in result["records"])
    assert all(rec["citation"]["source_url"] and rec["citation"]["page_number"] for rec in unmapped)

    review = client.get("/api/map?include_unverified=true").json()
    assert review["counts"]["records"] == 5
    assert review["counts"]["geocoded_pots"] == 2
    assert review["counts"]["unmapped_records"] == 3
    unknown = next(rec for rec in review["records"] if rec["status"] == "unverified")
    assert unknown["lat"] == 51.4 and unknown["lon"] is None
    assert "not been established" in unknown["data_quality_caveat"]

    # Stale index must not surface rows for missing, legacy, or quarantined authorities.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE lpas SET compliance_status = 'missing_2025_26' WHERE lpa_code = 'E09000028'")
        conn.execute("UPDATE lpas SET compliance_status = 'legacy_transition' WHERE lpa_code = 'E09000032'")
    guarded = client.get("/api/map?include_unverified=true").json()
    assert all(rec["lpa_code"] not in {"E09000028", "E09000032"} for rec in guarded["records"])
    assert guarded["counts"]["records"] == 1
    by_code = {b["lpa_code"]: b for b in guarded["boroughs"]}
    assert by_code["E09000028"]["map_category"] == "missing_ifs"
    assert by_code["E09000032"]["map_category"] == "legacy"
    assert by_code["E09000022"]["map_category"] == "published"
    assert guarded["records"][0]["location_scope"] == "point"

    # Malformed reconciliation_flags_json or unknown compliance_status must fail closed to quarantined.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE lpas SET reconciliation_flags_json = '{bad-json' WHERE lpa_code = 'E09000022'")
    corrupted = client.get("/api/map").json()
    corrupted_by_code = {b["lpa_code"]: b for b in corrupted["boroughs"]}
    assert corrupted_by_code["E09000022"]["map_category"] == "quarantined"
    assert corrupted_by_code["E09000022"]["quarantined"] is True

    bnd = client.get("/api/map/boundaries")
    assert bnd.status_code == 200
    bnd_json = bnd.json()
    assert bnd_json["type"] == "FeatureCollection"
    meta = bnd_json["metadata"]
    assert meta["crs"] == "EPSG:4326"
    assert meta["borough_count"] == 33 and meta["mdc_overlay_count"] == 1
    assert meta["ons_vintage"] and meta["ons_source_url"].startswith("https://")
    assert meta["opdc_source_url"].startswith("https://")
    codes = {f["properties"]["lpa_code"] for f in bnd_json["features"]}
    assert len(codes) == 34
    opdc_feat = next(f for f in bnd_json["features"] if f["properties"]["lpa_code"] == "MDC-OPDC")
    assert opdc_feat["properties"]["overlay_only"] is True
    for feat in bnd_json["features"]:
        geom = feat["geometry"]
        polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
        for poly in polys:
            for ring in poly:
                assert len(ring) >= 4 and len({(p[0], p[1]) for p in ring}) >= 3


def test_map_ui_defaults_to_unspent_status_colors_and_unmapped_table() -> None:
    """Standalone Map tab defaults to unspent, styles circles by status, and lists unmapped pots."""
    import shutil
    import subprocess

    node_bin = shutil.which("node") or (
        r"C:\Program Files\nodejs\node.exe" if Path(r"C:\Program Files\nodejs\node.exe").is_file() else None
    )
    if not node_bin:
        pytest.skip("Node is needed to exercise standalone map JS")

    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync('web/standalone.html', 'utf8');
assert.match(html, /"circle-color":\s*\["match",\s*\["get",\s*"status"\]/);
assert.match(html, /"unallocated",\s*"#059669"/);
assert.match(html, /"allocated_unspent",\s*"#d97706"/);
assert.match(html, /"spent_in_year",\s*0\.18/);
assert.match(html, /id="mapStatusFilter"/);
assert.match(html, /id="mapUnmappedBody"/);

const scriptMatch = html.match(/<script>\s*([\s\S]*?)<\/script>/i)[1];
const src = scriptMatch.slice(0, scriptMatch.lastIndexOf('    (async () => {'));
class El {
  constructor() { this.value = ''; this.checked = false; this.textContent = ''; this.innerHTML = ''; this.events = {}; this.dataset = {}; }
  addEventListener(t, fn) { (this.events[t] ||= []).push(fn); }
  querySelectorAll() { return []; }
  getAttribute() { return null; }
  hasAttribute() { return false; }
  setAttribute() {}
  removeAttribute() {}
  matches() { return false; }
}
const els = {}, get = (id) => (els[id] ||= new El());
get('mapStatusFilter').value = 'unspent';
let potsGeo = null;
const fakeMap = {
  getSource(name) {
    if (name === 'pots') return { setData(d) { potsGeo = d; } };
    if (name === 'hotspots') return { setData() {} };
    return null;
  },
  fitBounds() {}
};
const ctx = vm.createContext({
  document: { getElementById: get, createElement: () => new El(), querySelector: () => null, querySelectorAll: () => [], addEventListener() {} },
  window: { location: { origin: 'http://localhost' } },
  navigator: {}, setTimeout, clearTimeout, console
});
vm.runInContext(src, ctx);
vm.runInContext(`
  state.map = globalThis.__map;
  state.mapData = {
    hotspots: [{ id: 'HS1', lpa_code: 'E09000032', lat: 51.43, lon: -0.16 }],
    records: [
      { pot_id: 'P1', lpa_code: 'E09000032', lpa_name: 'Wandsworth', funding_stream: 'Borough_CIL', status: 'allocated_unspent', amount_gbp: 908000, site_address: 'Wandsworth Bridge', lat: 51.464859, lon: -0.187707, description: 'Cycleways', citation: { source_url: 'https://wandsworth.gov.uk/ifs.pdf', page_number: 5, verbatim_row_label: 'Wandsworth Bridge Cycleways' } },
      { pot_id: 'P2', lpa_code: 'E09000032', lpa_name: 'Wandsworth', funding_stream: 'S106', status: 'spent_in_year', amount_gbp: 1071905, site_address: 'Burntwood Lane', lat: 51.4422, lon: -0.170583, description: 'Spent corridor', citation: { source_url: 'https://wandsworth.gov.uk/ifs.pdf', page_number: 9, verbatim_row_label: 'Burntwood Lane' } },
      { pot_id: 'P3', lpa_code: 'E09000005', lpa_name: 'Brent', funding_stream: 'Neighbourhood_CIL', status: 'unallocated', amount_gbp: 11139587, site_address: 'Borough-wide NCIL Unallocated Pool', lat: null, lon: null, description: 'NCIL pool', citation: { source_url: 'https://brent.gov.uk/ifs.pdf', page_number: 20, verbatim_row_label: 'Unallocated' } },
      { pot_id: 'P4', lpa_code: 'E09000032', lpa_name: 'Wandsworth', funding_stream: 'Borough_CIL', status: 'allocated_unspent', amount_gbp: 23437000, site_address: 'Wandsworth Town Centre', lat: null, lon: null, description: 'Town centre', citation: { source_url: 'https://wandsworth.gov.uk/ifs.pdf', page_number: 5, verbatim_row_label: 'Wandsworth Town Centre' } }
    ]
  };
`, Object.assign(ctx, { __map: fakeMap }));

ctx.updateMapView(false);
// 1. Default 'unspent' excludes spent_in_year (P2) from map pins, keeping only P1
assert.strictEqual(potsGeo.features.length, 1);
assert.strictEqual(potsGeo.features[0].properties.pot_id, 'P1');
assert.strictEqual(potsGeo.features[0].properties.status, 'allocated_unspent');
// Verify popup citation fields (page_number, verbatim_row_label, source_url) are preserved in GeoJSON feature properties & rendered HTML
const popupHtml = ctx.buildPotPopupHtml(potsGeo.features[0].properties);
assert.match(popupHtml, /p\.5/);
assert.match(popupHtml, /Wandsworth Bridge Cycleways/);
assert.match(popupHtml, /https:\/\/wandsworth\.gov\.uk\/ifs\.pdf/);
assert.match(popupHtml, /openstreetmap\.org\/\?mlat=51\.464859&amp;mlon=-0\.187707/);
// 2. Unmapped table lists P4 (£23.4M) and P3 (£11.1M), sorted descending, with OSM link on named site P4 but not Borough-wide P3
assert.match(get('mapUnmappedBody').innerHTML, /Wandsworth Town Centre[\s\S]*Borough-wide NCIL Unallocated Pool/);
assert.match(get('mapUnmappedBody').innerHTML, /openstreetmap\.org\/search\?query=Wandsworth%20Town%20Centre/);
assert.doesNotMatch(get('mapUnmappedBody').innerHTML, /Borough-wide%20NCIL/);
assert.doesNotMatch(get('mapUnmappedBody').innerHTML, /Burntwood Lane/);

// 3. Switching to 'all' brings P2 onto the map
get('mapStatusFilter').value = 'all';
ctx.updateMapView(false);
assert.strictEqual(potsGeo.features.length, 2);
"""
    subprocess.run([node_bin, "-e", script], cwd=ROOT, check=True, capture_output=True, text=True)

