"""API regression and contract tests for the LCC London Developer Cash backend."""

from __future__ import annotations

from api.main import app
from fastapi.testclient import TestClient

client = TestClient(app)


def test_standalone_ui_and_security_headers() -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "London IFS Tracker" in resp.text
    assert "londonifs.org.uk" in resp.text
    assert "Reg 121A" in resp.text
    assert 'href="https://www.met.police.uk/"' in resp.text
    assert "Not an incident-reporting tool" in resp.text
    assert "Coverage Scorecard" in resp.text
    assert "Published statements under human review remain visible here but are excluded from search" in resp.text
    assert "does not independently verify every differently labelled pass-through" in resp.text
    assert "/favicon.ico" in resp.text
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert resp.headers.get("permissions-policy") is not None


def test_favicon() -> None:
    resp = client.get("/favicon.ico")
    assert resp.status_code == 200
    assert "image/svg+xml" in resp.headers.get("content-type", "")
    assert resp.headers.get("cache-control") == "public, max-age=86400"


def test_health() -> None:
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    data = resp.json()
    assert data["status"] == "ok"
    assert data["pots_indexed"] > 0
    assert data["skipped_mcil"] == 0


def test_boroughs_scorecard() -> None:
    resp = client.get("/api/boroughs")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    data = resp.json()
    assert data["count"] == 35
    assert len(data["boroughs"]) == 35


def test_coverage_register_and_quarantined_search_exclusion() -> None:
    coverage = client.get("/api/boroughs").json()
    rows = {row["lpa_code"]: row for row in coverage["boroughs"]}
    assert len(rows) == 35
    assert {code for code, row in rows.items() if row["needs_human_review"]} == {"E09000008", "MDC-OPDC"}
    assert all(rows[code]["indexed_transport_pots"] == 0 for code in ("E09000008", "MDC-OPDC"))
    assert sum(row["indexed_transport_pots"] for row in rows.values()) == client.get("/api/health").json()["pots_indexed"]
    for code in ("E09000008", "MDC-OPDC"):
        search = client.post(
            "/api/search",
            json={"query": "cycling transport", "borough": rows[code]["lpa_name"]},
        ).json()
        assert search["lpa_code"] == code
        assert search["results"] == []


def test_map_endpoint() -> None:
    resp = client.get("/api/map")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    data = resp.json()
    assert data["counts"]["hotspots"] == 10
    assert data["counts"]["geocoded_pots"] > 0
    for pot in data["pots"]:
        cit = pot["citation"]
        assert cit["source_url"]
        assert cit["page_number"] not in (None, "")
        assert cit["verbatim_row_label"]


def test_search_southwark_and_councillor_draft() -> None:
    resp = client.post(
        "/api/search",
        json={"query": "Mandela Way cycle infrastructure Old Kent Road S106", "borough": "Southwark"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["abstained"] is False
    assert data["results"][0]["pot_id"] == "E09000028-POT-001"
    cit = data["results"][0]["citation"]
    assert cit["source_url"] and cit["page_number"] not in (None, "") and cit["verbatim_row_label"]
    draft = data.get("councillor_question_draft", "")
    assert draft and "at None" not in draft


def test_search_abstention_missing_lpas() -> None:
    for borough in ("Ealing", "Camden"):
        resp = client.post(
            "/api/search",
            json={"query": f"unspent cycling S106 and CIL in {borough}", "borough": borough},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["abstained"] is True
        assert data["results"] == []


def test_foi_endpoint_and_404() -> None:
    ok = client.get("/api/boroughs/E09000009/foi")
    assert ok.status_code == 200
    data = ok.json()
    assert data["lpa_code"] == "E09000009"
    assert "Regulation 121A" in data["foi_draft"]
    assert "Ealing" in data["foi_draft"]

    missing = client.get("/api/boroughs/INVALID/foi")
    assert missing.status_code == 404


def test_changes_endpoint() -> None:
    resp = client.get("/api/changes")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=60"
    assert isinstance(resp.json()["runs"], list)
