"""Bundled HTML pages must remain bound to their own canonical URLs."""
import copy
import hashlib
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from scripts.extract_and_validate import _html_bundle_pages, validate_record

ROOT = "https://council.example/ifs"
A = "https://council.example/ifs/income"
B = "https://council.example/ifs/retained"


def _page(url: str, text: str) -> str:
    return f'<html><head><link rel="canonical" href="{url}"></head><body>{text}</body></html>'


def _bundle() -> str:
    return f"<!-- PAGE: income ({A}) -->" + _page(A, "income £111") + f"<!-- PAGE: retained ({B}) -->" + _page(B, "retained £222")


def test_bundle_returns_only_the_page_for_each_url() -> None:
    pages = _html_bundle_pages(_bundle(), ROOT)
    assert set(pages) == {A, B}
    assert "£111" in BeautifulSoup(pages[A], "html.parser").get_text()
    assert "£222" not in BeautifulSoup(pages[A], "html.parser").get_text()
    assert "£222" in BeautifulSoup(pages[B], "html.parser").get_text()
    assert _html_bundle_pages(_page(ROOT, "ordinary page"), ROOT) == {}
    assert set(_html_bundle_pages(_bundle().replace("<!-- PAGE:", "<!-- page:"), ROOT)) == {A, B}


@pytest.mark.parametrize("broken", [
    _bundle().replace(f'href="{A}"', f'href="{B}"', 1),
    _bundle().replace(f"retained ({B})", f"retained ({A})"),
    _bundle().replace(B, "https://other.example/ifs/retained"),
    _bundle().replace(B, "https://council.example:444/ifs/retained"),
    f"<!-- PAGE: root ({ROOT}) -->" + _page(ROOT, "root £333"),
    _bundle().replace(f'href="{A}"', f'href="{A}" /><link rel="canonical" href="{A}"', 1),
])
def test_bundle_rejects_wrong_canonical_duplicate_or_other_authority(broken: str) -> None:
    with pytest.raises(ValueError):
        _html_bundle_pages(broken, ROOT)


def test_strict_audit_requires_manifest_hash_and_correct_bundled_page(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    (raw / "E09000099").mkdir(parents=True)
    content = _bundle().encode("utf-8")
    (raw / "E09000099" / "bundle.html").write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    source = {"url": ROOT, "sha256": digest, "file_type": "html", "local_path": "raw/E09000099/bundle.html"}
    record = {
        "lpa_code": "E09000099", "reporting_year": "2025/26", "compliance_status": "published_on_time",
        "source_documents": [source], "reconciliation_checks": {}, "s106_schedule_2_para_3": {},
        "cil_schedule_2_para_1": {"para_1a_demand_notices_issued": {
            "amount_gbp": 111, "reporting_basis": "in_year", "excludes_mayoral_cil": True,
            "citation": {"source_url": A, "page_number": "income", "verbatim_row_label": "income"},
        }}, "transport_and_active_travel_pots": [],
    }
    manifest = {"E09000099": dict(source, subpage_urls=[A, B])}
    ok, errors, _ = validate_record(record, raw_dir=raw, manifest=manifest, audit_strict=True)
    assert ok, errors
    bundle_url_citation = copy.deepcopy(record)
    bundle_url_citation["cil_schedule_2_para_1"]["para_1a_demand_notices_issued"]["citation"]["source_url"] = ROOT
    ok, errors, _ = validate_record(bundle_url_citation, raw_dir=raw, manifest=manifest, audit_strict=True)
    assert not ok and any("citation source_url does not match" in error for error in errors)
    wrong_page = copy.deepcopy(record)
    wrong_page["cil_schedule_2_para_1"]["para_1a_demand_notices_issued"]["citation"]["source_url"] = B
    ok, errors, _ = validate_record(wrong_page, raw_dir=raw, manifest=manifest, audit_strict=True)
    assert not ok and any("not found verbatim" in error for error in errors)
    lowercase_bundle = raw / "E09000099" / "lowercase.html"
    lowercase_bundle.write_text(_bundle().replace("<!-- PAGE:", "<!-- page:"), encoding="utf-8")
    lowercase_source = dict(source, local_path="raw/E09000099/lowercase.html")
    lowercase_source["sha256"] = hashlib.sha256(lowercase_bundle.read_bytes()).hexdigest()
    root_cited_record = copy.deepcopy(record)
    root_cited_record["source_documents"] = [lowercase_source]
    root_cited_record["cil_schedule_2_para_1"]["para_1a_demand_notices_issued"]["citation"]["source_url"] = ROOT
    root_only_manifest = {"E09000099": dict(lowercase_source, subpage_urls=[A, B])}
    ok, errors, _ = validate_record(root_cited_record, raw_dir=raw, manifest=root_only_manifest, audit_strict=True)
    assert not ok and any("citation source_url does not match" in error for error in errors)
    no_allowlist_manifest = {"E09000099": dict(lowercase_source)}
    ok, errors, _ = validate_record(root_cited_record, raw_dir=raw, manifest=no_allowlist_manifest, audit_strict=True)
    assert not ok and any("HTML bundle requires matching source and manifest provenance" in error for error in errors)

    subpage_forgery_path = raw / "E09000099" / "subpage.html"
    subpage_forgery_path.write_text(_page(A, "income £111"), encoding="utf-8")
    subpage_forgery = {
        "url": A, "file_type": "html", "local_path": "raw/E09000099/subpage.html",
        "sha256": hashlib.sha256(subpage_forgery_path.read_bytes()).hexdigest(),
    }
    for sources in ([subpage_forgery], [source, subpage_forgery]):
        forged_record = copy.deepcopy(record)
        forged_record["source_documents"] = sources
        ok, errors, _ = validate_record(forged_record, raw_dir=raw, manifest=manifest, audit_strict=True)
        assert not ok and any("manifest subpage URL must be registered" in error for error in errors)
    root_alias_path = raw / "E09000099" / "root-alias.csv"
    root_alias_path.write_text("income £111", encoding="utf-8")
    root_alias = {
        "url": ROOT, "file_type": "csv", "local_path": "raw/E09000099/root-alias.csv",
        "sha256": hashlib.sha256(root_alias_path.read_bytes()).hexdigest(),
    }
    root_alias_record = copy.deepcopy(record)
    root_alias_record["source_documents"] = [source, root_alias]
    ok, errors, _ = validate_record(root_alias_record, raw_dir=raw, manifest=manifest, audit_strict=True)
    assert not ok and any("bundle root URL cannot be used" in error for error in errors)
    root_alias_first = copy.deepcopy(record)
    root_alias_first["source_documents"] = [root_alias, source]
    ok, errors, _ = validate_record(root_alias_first, raw_dir=raw, manifest=manifest, audit_strict=True)
    assert not ok and any("HTML bundle root URL collides" in error for error in errors)

    unrelated_url = "https://council.example/ifs/other"
    unrelated_path = raw / "E09000099" / "other.html"
    unrelated_path.write_text(_page(unrelated_url, "unrelated £333"), encoding="utf-8")
    unrelated_source = {
        "url": unrelated_url, "file_type": "html", "local_path": "raw/E09000099/other.html",
        "sha256": hashlib.sha256(unrelated_path.read_bytes()).hexdigest(),
    }
    unrelated_record = copy.deepcopy(record)
    unrelated_record["source_documents"] = [source, unrelated_source]
    ok, errors, _ = validate_record(unrelated_record, raw_dir=raw, manifest=manifest, audit_strict=True)
    assert ok, errors
    misdeclared_record = copy.deepcopy(record)
    misdeclared_record["source_documents"] = [dict(source, file_type="csv")]
    ok, errors, _ = validate_record(misdeclared_record, raw_dir=raw, manifest=manifest, audit_strict=True)
    assert not ok and any("marked HTML bundle must be declared as html" in error for error in errors)
    mismatched_manifest = {"E09000099": dict(source, file_type="csv", subpage_urls=[A, B])}
    ok, errors, _ = validate_record(record, raw_dir=raw, manifest=mismatched_manifest, audit_strict=True)
    assert not ok and any("file_type does not match raw/manifest.json" in error for error in errors)
    unmarked = raw / "E09000099" / "unmarked.html"
    unmarked.write_text(_page(ROOT, "income £111"), encoding="utf-8")
    unmarked_source = dict(source, local_path="raw/E09000099/unmarked.html")
    unmarked_source["sha256"] = hashlib.sha256(unmarked.read_bytes()).hexdigest()
    unmarked_record = copy.deepcopy(record)
    unmarked_record["source_documents"] = [unmarked_source]
    unmarked_manifest = {"E09000099": dict(unmarked_source, subpage_urls=[A, B])}
    ok, errors, _ = validate_record(unmarked_record, raw_dir=raw, manifest=unmarked_manifest, audit_strict=True)
    assert not ok and any("HTML bundle pages do not match manifest subpages" in error for error in errors)
    for bad_manifest in (None, {"E09000099": dict(source, sha256="0" * 64)}):
        ok, errors, _ = validate_record(record, raw_dir=raw, manifest=bad_manifest, audit_strict=True)
        assert not ok and any("HTML bundle requires matching source and manifest provenance" in error for error in errors)
