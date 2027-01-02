from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest
import scripts.build_fixture_sources as fixture_sources
import scripts.extract_and_validate as validator_module

TEST_PUBLICATION_BYTES = b"Synthetic Westminster 2025/26 Infrastructure Funding Statement source."
TEST_PUBLICATION_SHA256 = hashlib.sha256(TEST_PUBLICATION_BYTES).hexdigest()


@pytest.fixture
def publication_raw_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    raw_dir = tmp_path_factory.mktemp("publication_source") / "raw"
    source_path = raw_dir / "E09000033" / "ifs_2025_26.html"
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(TEST_PUBLICATION_BYTES)
    manifest = {
        "E09000033": {
            "status": "downloaded",
            "bytes_written": len(TEST_PUBLICATION_BYTES),
            "url": "https://www.westminster.gov.uk/ifs-2025-26.html",
            "final_url": "https://www.westminster.gov.uk/ifs-2025-26.html",
            "sha256": TEST_PUBLICATION_SHA256,
            "local_path": "raw/E09000033/ifs_2025_26.html",
            "file_type": "html",
        }
    }
    (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return raw_dir


@pytest.fixture(autouse=True)
def use_synthetic_publication_sources(publication_raw_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(validator_module, "DEFAULT_RAW_DIR", publication_raw_dir)


REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLISHED_STATUSES = {"published_on_time", "published_late", "published_date_unknown"}

# Council source documents are deliberately gitignored; CI hydrates them from the private
# GCS mirror before running the gates. Tests that assert on the real bytes cannot run on a
# bare checkout, so they skip rather than fail there.
LIVE_RAW_MANIFEST = REPO_ROOT / "raw" / "manifest.json"
LIVE_RAW_AVAILABLE = LIVE_RAW_MANIFEST.is_file()
requires_live_raw = pytest.mark.skipif(
    not LIVE_RAW_AVAILABLE,
    reason="requires the live council sources in raw/ (gitignored; hydrated from GCS in CI)",
)


def attach_verified_source(record: dict[str, object], domains: dict[str, str], raw_dir: Path, manifest: dict) -> None:
    """Point a published record at a synthetic source that satisfies checksum provenance.

    Real council PDFs are gitignored, so tests cannot rely on them existing. This renders a
    deterministic multi-page stand-in whose cited pages carry the record's cited labels and
    amounts, so the strict raw audit can actually verify each citation. A byte-stub would
    satisfy the checksum gate but fail every citation, which silently downgrades
    pots_verified_for_search and quarantines authorities the tests expect to be live.
    """
    code = str(record["lpa_code"])
    if record.get("compliance_status") not in PUBLISHED_STATUSES:
        return
    url = f"https://{domains[code]}/synthetic-ifs-2025-26.pdf"
    local_path = f"raw/{code}/synthetic-ifs-2025-26.pdf"
    source_file = raw_dir / code / "synthetic-ifs-2025-26.pdf"
    source_file.parent.mkdir(parents=True, exist_ok=True)

    docs = record.setdefault("source_documents", [])
    assert isinstance(docs, list)
    main_ifs = next((doc for doc in docs if isinstance(doc, dict) and doc.get("doc_role") == "main_ifs"), None)
    if main_ifs is None:
        main_ifs = {"doc_role": "main_ifs"}
        docs.append(main_ifs)
    main_ifs.update(
        url=url,
        file_type="pdf",
        local_path=local_path,
        reporting_year="2025/26",
    )

    def _repoint(node: object) -> None:
        """Every nested citation must name the source document we actually pinned."""
        if isinstance(node, dict):
            if "source_url" in node:
                node["source_url"] = url
            for value in node.values():
                _repoint(value)
        elif isinstance(node, list):
            for value in node:
                _repoint(value)

    _repoint(record)

    pages = fixture_sources.cited_pages(record)
    payload = fixture_sources.build_pdf(pages, max(pages) if pages else 1)
    digest = hashlib.sha256(payload).hexdigest()
    source_file.write_bytes(payload)
    main_ifs["sha256"] = digest

    manifest[code] = {
        "status": "downloaded",
        "bytes_written": len(payload),
        "url": url,
        "final_url": url,
        "sha256": digest,
        "local_path": local_path,
        "file_type": "pdf",
    }
    (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _load_primary_domains() -> dict[str, str]:
    with (REPO_ROOT / "config" / "london_lpas.csv").open(encoding="utf-8", newline="") as fh:
        return {row["lpa_code"]: row["primary_domain"] for row in csv.DictReader(fh)}


def _verified_source_builder(raw_dir: Path, _scratch: Path | None = None) -> dict:
    """Plain factory for a manifest-backed source builder (non-fixture callers)."""
    domains = _load_primary_domains()
    manifest: dict[str, dict[str, object]] = {}
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def attach(record: dict[str, object]) -> None:
        attach_verified_source(record, domains, raw_dir, manifest)

    return {"raw_dir": raw_dir, "attach": attach}


@pytest.fixture(scope="session")
def verified_corpus(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """A checksum-verified copy of the canonical parsed corpus, built once per session."""
    base = tmp_path_factory.mktemp("verified_corpus")
    parsed_dir, raw_dir = base / "parsed", base / "raw"
    parsed_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    domains, manifest = _load_primary_domains(), {}
    (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for source_file in sorted((REPO_ROOT / "parsed").glob("*.json")):
        record = json.loads(source_file.read_text(encoding="utf-8"))
        attach_verified_source(record, domains, raw_dir, manifest)
        (parsed_dir / source_file.name).write_text(json.dumps(record), encoding="utf-8")
    return {"parsed_dir": parsed_dir, "raw_dir": raw_dir}


@pytest.fixture
def verified_source_builder(tmp_path: Path):
    built = _verified_source_builder(tmp_path / "verified_raw")

    def copy_parsed_dir(source: Path, target: Path) -> Path:
        target.mkdir(parents=True, exist_ok=True)
        for source_file in source.glob("*.json"):
            record = json.loads(source_file.read_text(encoding="utf-8"))
            built["attach"](record)
            (target / source_file.name).write_text(json.dumps(record), encoding="utf-8")
        return target

    return {"raw_dir": built["raw_dir"], "attach": built["attach"], "copy_parsed_dir": copy_parsed_dir}
