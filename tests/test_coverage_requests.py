"""Coverage gaps and evidence request regression tests for issue #172."""

from pathlib import Path

import api.main as api_main
import pytest
from fastapi.testclient import TestClient
from scripts.retrieval_engine import build_index

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    db = tmp_path_factory.mktemp("coverage") / "search.db"
    build_index(ROOT / "parsed", ROOT / "config/london_lpas.csv", ROOT / "config/lcc_danger_hotspots_2026.json", db)
    original = api_main.DB_PATH
    api_main.DB_PATH = db
    try:
        yield TestClient(api_main.app)
    finally:
        api_main.DB_PATH = original


@pytest.mark.parametrize(
    ("code", "authority", "evidence"),
    [
        ("E09000009", "Ealing", "Infrastructure Funding Statement"),
        ("E09000008", "Croydon", "figures identified by the tracker as under review"),
        ("E09000021", "Kingston upon Thames", "Borough CIL"),
        ("MDC-LLDC", "London Legacy Development Corporation", "Responsible current authority"),
    ],
)
def test_request_names_the_authority_year_and_relevant_evidence(client, code, authority, evidence):
    response = client.get(f"/api/boroughs/{code}/foi")
    assert response.status_code == 200
    body = response.json()
    assert body["lpa_code"] == code
    draft = body["foi_draft"]
    for phrase in (authority, "2025/26", evidence, "Freedom of Information Act 2000", "Environmental Information Regulations 2004", "Regulation 121A", "[Your name]", "[Your contact address]"):
        assert phrase in draft
    assert "has not published" not in draft
    if code == "MDC-LLDC":
        assert "the area formerly covered by" in draft
        assert "identify the authority responsible" in draft


def test_missing_and_under_review_coverage_remain_distinct(client):
    missing = client.post("/api/search", json={"query": "cycling", "borough": "Ealing"}).json()
    assert missing["abstained"] and missing["compliance_status"] == "missing_2025_26"
    assert "has not published" not in missing["message"].lower()
    review = client.post("/api/search", json={"query": "cycling", "borough": "Croydon"}).json()
    assert review["abstained"] and review["quarantined"]
    reviewed = client.post("/api/search", json={"query": "Canbury Park Road Contraflow Cycle Path", "borough": "Kingston upon Thames"}).json()
    assert not reviewed["abstained"] and reviewed["quarantined"]
    assert reviewed["withheld_funding_streams"]
    assert reviewed["results"] and all(row["funding_stream"] == "S106" for row in reviewed["results"])
