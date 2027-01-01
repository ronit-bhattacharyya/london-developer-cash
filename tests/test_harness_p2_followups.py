"""Focused follow-up tests for PR #185 P2 review findings."""

from __future__ import annotations

import copy
import math
import urllib.parse
from typing import Any

import pytest
import scripts.geocode_pots as geocoder
from scripts.extract_and_validate import _amount_appears_on_page, validate_record
from tests.test_properties import URL, _missing_rec, _rec


def test_missing_2025_26_publication_metadata_consistency() -> None:
    clean = _missing_rec()
    assert validate_record(clean, audit_strict=True) == (True, [], [])

    with_pub_date = copy.deepcopy(clean)
    with_pub_date["publication_date"] = "2026-12-15"
    ok, errs, _ = validate_record(with_pub_date, audit_strict=True)
    assert not ok and any("publication_date" in e for e in errs)

    with_main_ifs = copy.deepcopy(clean)
    with_main_ifs["source_documents"] = [
        {"url": URL, "file_type": "pdf", "sha256": "0" * 64, "local_path": "raw/E09000099/ifs.pdf", "doc_role": "main_ifs"}
    ]
    ok, errs, _ = validate_record(with_main_ifs, audit_strict=True)
    assert not ok and any("source_documents" in e for e in errs)

    bad_docs: Any
    for bad_docs in (
        "not-a-list",
        [{}],
        [{"url": URL, "file_type": "pdf", "sha256": "0" * 64, "local_path": "raw/x.pdf"}],
        [{"url": URL, "file_type": "pdf", "sha256": "0" * 64, "local_path": "raw/x.pdf", "doc_role": "unknown"}],
        [{"url": URL, "file_type": ["pdf"], "sha256": "0" * 64, "local_path": "raw/x.pdf", "doc_role": "mhclg_csv"}],
        [{"url": URL, "file_type": "pdf", "sha256": "0" * 64, "local_path": "raw/x.pdf", "doc_role": {"role": "mhclg_csv"}}],
        [{"url": "ftp://bad", "file_type": "csv", "sha256": "0" * 64, "local_path": "raw/x.csv", "doc_role": "mhclg_csv"}],
        [{"url": URL, "file_type": "csv", "sha256": "not-a-sha", "local_path": "raw/x.csv", "doc_role": "mhclg_csv"}],
        [{"url": URL, "file_type": "csv", "sha256": "0" * 64, "local_path": "raw/../etc/passwd", "doc_role": "mhclg_csv"}],
    ):
        with_bad_docs = copy.deepcopy(clean)
        with_bad_docs["source_documents"] = bad_docs
        assert not validate_record(with_bad_docs, audit_strict=True)[0]

    # Non-main_ifs discovery/appendix metadata does not contradict missing_2025_26
    with_discovery = copy.deepcopy(clean)
    with_discovery["source_documents"] = [
        {"url": URL, "file_type": "csv", "sha256": "0" * 64, "local_path": "raw/E09000099/mhclg.csv", "doc_role": "mhclg_csv"}
    ]
    assert validate_record(with_discovery, audit_strict=True) == (True, [], [])


@pytest.mark.parametrize(
    "key",
    ["mayoral_cil_excluded_gbp_citation", "total_unspent_borough_cil_gbp_citation"],
)
def test_missing_2025_26_explicitly_cleared_headline_citations(key: str) -> None:
    empty_cit = {"source_url": "", "page_number": None, "table_ref": None, "verbatim_row_label": None}

    cleared_none = _missing_rec()
    cleared_none["cil_schedule_2_para_1"][key] = None
    assert validate_record(cleared_none, audit_strict=True) == (True, [], [])

    cleared_empty = _missing_rec()
    cleared_empty["cil_schedule_2_para_1"][key] = dict(empty_cit)
    assert validate_record(cleared_empty, audit_strict=True) == (True, [], [])

    populated = _missing_rec()
    populated["cil_schedule_2_para_1"][key] = {
        "source_url": URL,
        "page_number": 3,
        "table_ref": "Table 1",
        "verbatim_row_label": "Headline total",
    }
    ok, errs, _ = validate_record(populated, audit_strict=True)
    assert not ok and any(key in e for e in errs)


@pytest.mark.parametrize(
    "path,value",
    [
        (("amount_gbp",), 0.0),
        (("amount_gbp",), 123.45),
        (("reporting_basis",), "in_year"),
        (("is_derived",), True),
        (("derivation_note",), "estimated"),
        (("excludes_mayoral_cil",), True),
        (("citation", "source_url"), URL),
        (("citation", "page_number"), 2),
        (("citation", "table_ref"), "Table 4"),
        (("citation", "verbatim_row_label"), "Printed row"),
        (("citation", "extra_gbp"), 1),
    ],
)
def test_missing_2025_26_single_field_mutation_isolation(path: tuple[str, ...], value: Any) -> None:
    rec = _missing_rec()
    assert validate_record(rec, audit_strict=True) == (True, [], [])
    target: dict[str, Any] = rec["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    ok, errs, _ = validate_record(rec, audit_strict=True)
    assert not ok and any("para_1b_receipts_in_year" in e for e in errs)


@pytest.mark.parametrize("phrase", ["TfL pass-through", "TfL pass through", "Elizabeth Line CIL"])
@pytest.mark.parametrize("stream", ["Borough_CIL", "S106"])
def test_mcil_tfl_passthrough_and_elizabeth_line_cil_rejected(phrase: str, stream: str) -> None:
    rec = _rec()
    pot = rec["transport_and_active_travel_pots"][0]
    pot["funding_stream"] = stream
    pot["description"] = f"Contribution for {phrase}"
    ok, errs, _ = validate_record(rec, audit_strict=True)
    assert not ok and any("Mayoral CIL contamination" in e for e in errs)


def test_generic_tfl_elizabeth_line_project_and_exclusion_wording() -> None:
    for ok_desc, ok_lbl in (
        ("TfL bus priority and cycle lane", "Total CIL receipts collected excluding Mayoral CIL"),
        ("Elizabeth Line station cycle parking", "Total CIL receipts not including Mayoral CIL"),
        ("TfL healthy streets scheme", "Total receipts (does not currently include Mayoral CIL)"),
    ):
        clean = _rec()
        clean["transport_and_active_travel_pots"][0]["description"] = ok_desc
        clean["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["citation"]["verbatim_row_label"] = ok_lbl
        assert validate_record(clean, audit_strict=True) == (True, [], [])

    for bad_lbl in (
        "Total CIL receipts (including Mayoral CIL)",
        "Total CIL receipts including the Mayoral CIL",
        "Total CIL receipts inclusive of MCIL2",
        "Total receipts inclusive of Borough CIL and Mayoral CIL",
        "Total Borough CIL plus MCIL2",
    ):
        bad = _rec()
        bad["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["excludes_mayoral_cil"] = True
        bad["cil_schedule_2_para_1"]["para_1b_receipts_in_year"]["citation"]["verbatim_row_label"] = bad_lbl
        ok, errs, _ = validate_record(bad, audit_strict=True)
        assert not ok and any("contradicts inclusion wording" in e for e in errs)

    bad_headline = _rec()
    bad_headline["cil_schedule_2_para_1"]["total_unspent_borough_cil_gbp_citation"]["verbatim_row_label"] = (
        "Total unspent Borough CIL plus MCIL2"
    )
    ok, errs, _ = validate_record(bad_headline, audit_strict=True)
    assert not ok and any("headline total citation contradicts" in e for e in errs)


@pytest.mark.parametrize(
    "amount,text,expected",
    [
        (1234.56, "Row £1,234.56 end", True),
        (1234.56, "Row £1,234.56. end", True),
        (1234.56, "Row £1,234.55 end", False),
        (1234.56, "Row £1,234.57 end", False),
        (1234.56, "Row £1,235 end", False),
        (1234.56, "Row £1,234.6 end", False),
        (1234.0, "Row £1,234.56 end", False),
        (1234.0, "Row £1,234,567 end", False),
        (123.45, "Row -£123.45 end", False),
        (123.45, "Row \u2212£123.45 end", False),
        (123.45, "Row (£123.45) end", False),
        (123.45, "Row (123.45) end", False),
        (123.45, "Row £123.45m end", False),
        (123.45, "Row £123.45 million end", False),
        (123.45, "Row £1,123.45 end", False),
        (123.45, "Row £123.450 end", False),
        (123.45, "Row 9123.45 end", False),
    ],
)
def test_amount_appears_on_page_near_miss_and_embedded(amount: float, text: str, expected: bool) -> None:
    assert _amount_appears_on_page(amount, text) is expected


@pytest.mark.parametrize("distance_m,expect_accepted", [(499.99, True), (500.0, True), (500.01, False)])
def test_geocoder_500m_cutoff_exact_comparison(
    distance_m: float, expect_accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_http(url: str, timeout: int = 12) -> Any:
        if urllib.parse.urlparse(url).hostname == "nominatim.openstreetmap.org":
            return [
                {"lat": "51.5000", "lon": "-0.1000", "class": "highway", "type": "residential", "display_name": "A"},
                {"lat": "51.5045", "lon": "-0.1000", "class": "highway", "type": "residential", "display_name": "B"},
            ]
        return {"status": 200, "result": [{"admin_district": "Southwark", "admin_ward": "Faraday", "postcode": "SE17 1AA"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_http)
    monkeypatch.setattr(geocoder, "_haversine_m", lambda *_: distance_m)
    cache: dict[str, Any] = {}
    res = geocoder._lookup_nominatim(f"Exact Cutoff {distance_m}", "E09000028", "Southwark", cache, sleep_seconds=0)
    assert (res is not None) is expect_accepted
    if not expect_accepted:
        rejected = [v for v in cache.values() if isinstance(v, dict) and v.get("rejected")]
        assert any(v.get("reason") == "ambiguous_intra_borough_match" for v in rejected)


@pytest.mark.parametrize("distance_m,expect_accepted", [(499.0, True), (501.0, False)])
def test_geocoder_500m_cutoff_coordinate_integration(
    distance_m: float, expect_accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    lat1, lon1 = 51.5000, -0.1000
    lat2 = lat1 + math.degrees(distance_m / 6_371_000.0)

    def fake_http(url: str, timeout: int = 12) -> Any:
        if urllib.parse.urlparse(url).hostname == "nominatim.openstreetmap.org":
            return [
                {"lat": str(lat1), "lon": str(lon1), "class": "highway", "type": "residential", "display_name": "A"},
                {"lat": str(lat2), "lon": str(lon1), "class": "highway", "type": "residential", "display_name": "B"},
            ]
        return {"status": 200, "result": [{"admin_district": "Southwark", "admin_ward": "Faraday", "postcode": "SE17 1AA"}]}

    monkeypatch.setattr(geocoder, "_http_get_json", fake_http)
    cache: dict[str, Any] = {}
    res = geocoder._lookup_nominatim(f"Coord St {distance_m}", "E09000028", "Southwark", cache, sleep_seconds=0)
    assert (res is not None) is expect_accepted
