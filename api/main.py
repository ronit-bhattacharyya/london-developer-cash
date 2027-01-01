#!/usr/bin/env python3
"""
FastAPI Backend for the LCC London Developer Cash Search Engine & Daily Tracker.

Endpoints:
  GET  /api/health                  -> Index freshness, last daily sync, LPA compliance counts
  GET  /api/boroughs                -> All 35 London LPAs with unspent CIL/S106 & hotspots
  POST /api/search                  -> Borough-scoped hybrid search with verbatim PDF citations
  GET  /api/boroughs/{code}/foi     -> Auto-drafted FOIA 2000 / EIR 2004 / CIL Reg 121A request
  GET  /api/changes                 -> Daily tracker changelog of new pots & compliance shifts
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from retrieval_engine import LCCRetrievalEngine  # noqa: E402

DB_PATH = Path(os.environ.get("LCC_DB_PATH", str(REPO_ROOT / "data" / "lcc_search.db")))
MONEY_IN_FLAG_RE = re.compile(
    r"(?:£\s*\d[\d,]*(?:\.\d+)?|\bGBP\s*\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?\s*GBP\b)",
    re.IGNORECASE,
)
CHANGELOG_PATH = REPO_ROOT / "data" / "daily_changelog.json"
STANDALONE_UI_PATH = REPO_ROOT / "web" / "standalone.html"
CORS_ORIGINS = [
    o.strip() for o in os.environ.get("LCC_CORS_ORIGINS", "*").split(",") if o.strip()
] or ["*"]
CACHEABLE_GET_PATHS = {"/api/health", "/api/boroughs", "/api/changes", "/api/map"}
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#1d4ed8"/>'
    '<circle cx="20" cy="40" r="10" fill="none" stroke="#fff" stroke-width="4"/>'
    '<circle cx="44" cy="40" r="10" fill="none" stroke="#fff" stroke-width="4"/>'
    '<path d="M20 40l10-16h12l2 16M30 24l6 16" fill="none" stroke="#fff" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/>'
    '<circle cx="48" cy="18" r="10" fill="#10b981"/>'
    '<text x="48" y="22.5" text-anchor="middle" font-family="Arial,sans-serif" font-size="13" font-weight="bold" fill="#fff">&#163;</text>'
    '</svg>'
)

app = FastAPI(
    title="LCC London Developer Cash Search & Daily Tracker API",
    version="1.0.0",
    description="Audit-grade, citation-backed borough search engine over UK 2025/26 Infrastructure Funding Statements.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_security_and_cache_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    if request.method == "GET" and request.url.path in CACHEABLE_GET_PATHS:
        response.headers.setdefault("Cache-Control", "public, max-age=60")
    return response


def _get_engine() -> LCCRetrievalEngine:
    if not DB_PATH.exists():
        raise HTTPException(
            status_code=503,
            detail=f"Search index not built yet at {DB_PATH}. Run `python scripts/daily_sync.py` first.",
        )
    return LCCRetrievalEngine(DB_PATH)


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, description="Natural language query for a borough or across London")
    borough: Optional[str] = Field(None, description="Borough name or GSS code (e.g. 'Southwark' or 'E09000028')")
    funding_stream: Optional[str] = Field(None, description="S106 | Borough_CIL | Neighbourhood_CIL | S278")
    category: Optional[str] = None
    status: Optional[str] = Field(None, description="unallocated | allocated_unspent | secured_not_received | spent_in_year")
    max_clawback_months: Optional[float] = Field(None, ge=0)
    max_hotspot_dist_m: Optional[float] = Field(None, ge=0)
    top_k: int = Field(8, ge=1, le=25)


@app.get("/", include_in_schema=False)
def serve_ui():
    if not STANDALONE_UI_PATH.exists():
        raise HTTPException(status_code=404, detail="Standalone UI file not found.")
    return FileResponse(STANDALONE_UI_PATH, media_type="text/html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(
        content=FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/health")
def health():
    eng = _get_engine()
    try:
        meta = dict(eng.conn.execute("SELECT key, value FROM meta WHERE key != 'idf_json'").fetchall())
        counts = dict(
            eng.conn.execute("SELECT compliance_status, COUNT(*) FROM lpas GROUP BY compliance_status").fetchall()
        )
        quarantined_row = eng.conn.execute("SELECT COUNT(*) FROM lpas WHERE needs_human_review = 1").fetchone()
        quarantined_count = int(quarantined_row[0]) if quarantined_row else 0
        return {
            "status": "ok",
            "db_path": str(DB_PATH),
            "built_at_utc": meta.get("built_at_utc"),
            "pots_indexed": int(meta.get("pot_count", 0)),
            "skipped_mcil": int(meta.get("skipped_mcil", 0)),
            "quarantined_lpas": quarantined_count,
            "lpa_compliance_breakdown": counts,
        }
    finally:
        eng.close()


@app.get("/api/boroughs")
def list_boroughs():
    eng = _get_engine()
    try:
        lpas = [dict(r) for r in eng.conn.execute("SELECT * FROM lpas ORDER BY lpa_name").fetchall()]
        hotspots_by_lpa: dict[str, list[dict]] = {}
        for r in eng.conn.execute("SELECT * FROM hotspots ORDER BY rank").fetchall():
            d = dict(r)
            hotspots_by_lpa.setdefault(d["lpa_code"], []).append(d)

        pot_stats = {
            r["lpa_code"]: {"pot_count": r["cnt"], "unspent_transport_gbp": r["total_amt"]}
            for r in eng.conn.execute(
                """
                SELECT lpa_code, COUNT(*) AS cnt,
                       SUM(CASE WHEN status IN ('unallocated', 'allocated_unspent') THEN amount_gbp END) AS total_amt
                FROM pots
                GROUP BY lpa_code
                """
            ).fetchall()
        }

        for b in lpas:
            raw_flags = b.pop("reconciliation_flags_json", None)
            flags: list[str] = []
            if isinstance(raw_flags, str) and raw_flags.strip():
                try:
                    parsed_flags = json.loads(raw_flags)
                    if isinstance(parsed_flags, list):
                        flags = [str(f) for f in parsed_flags]
                except json.JSONDecodeError:
                    pass
            b["reconciliation_flags"] = flags
            legacy_transition = b.get("compliance_status") == "legacy_transition"
            period_ineligible = b.get("compliance_status") in {"legacy_transition", "missing_2025_26"}
            if period_ineligible:
                flags = [flag for flag in flags if not MONEY_IN_FLAG_RE.search(flag)]
                b["reconciliation_flags"] = flags
            stored_unspent_borough_cil = b.get("unspent_borough_cil_gbp")
            stored_retained_s106 = b.get("retained_s106_gbp")
            stored_mayoral_cil = b.get("mayoral_cil_excluded_gbp")
            stored_transport_stats = pot_stats.get(
                b["lpa_code"], {"pot_count": 0, "unspent_transport_gbp": None}
            )
            if period_ineligible:
                b["unspent_borough_cil_gbp"] = None
                b["retained_s106_gbp"] = None
                b["mayoral_cil_excluded_gbp"] = None
                b["ncil_open_bidding_window"] = None
                b["reporting_period_data_withheld"] = bool(
                    b.get("reporting_period_data_withheld")
                    or stored_unspent_borough_cil is not None
                    or stored_retained_s106 is not None
                    or stored_mayoral_cil is not None
                    or stored_transport_stats["pot_count"]
                    or stored_transport_stats["unspent_transport_gbp"] is not None
                )
            if legacy_transition:
                b["legacy_transition_data_withheld"] = True
            scalar_citation_complete = bool(b.get("unspent_borough_cil_citation_complete", 0))
            scalar_unverified = b.get("unspent_borough_cil_gbp") is not None and not scalar_citation_complete
            b["unspent_borough_cil_withheld"] = any(
                "UNVERIFIED_HEADLINE_SCALAR_WITHHELD: total_unspent_borough_cil_gbp" in flag for flag in flags
            )
            try:
                b["quarantined_funding_streams"] = json.loads(b.pop("quarantined_funding_streams_json", "[]"))
            except (TypeError, json.JSONDecodeError):
                b["quarantined_funding_streams"] = []
            b["quarantined"] = bool(b.get("needs_human_review"))
            if b["quarantined"]:
                b["quarantine_caveat"] = "Quarantined / unverified pending human audit reconciliation"
            st = (
                {"pot_count": 0, "unspent_transport_gbp": None}
                if period_ineligible
                else stored_transport_stats
            )
            b["indexed_transport_pots"] = st["pot_count"]
            global_quarantine = b["quarantined"] and not b["quarantined_funding_streams"]
            borough_cil_quarantined = global_quarantine or "Borough_CIL" in b["quarantined_funding_streams"]
            s106_quarantined = global_quarantine or "S106" in b["quarantined_funding_streams"]
            b["unspent_borough_cil_withheld"] = bool(
                (period_ineligible and b.get("reporting_period_data_withheld"))
                or (period_ineligible and stored_unspent_borough_cil is not None)
                or b["unspent_borough_cil_withheld"]
                or borough_cil_quarantined
                or scalar_unverified
            )
            if b["unspent_borough_cil_withheld"]:
                b["unspent_borough_cil_gbp"] = None
            b["unspent_borough_cil_not_reported"] = (
                b.get("unspent_borough_cil_gbp") is None and not b["unspent_borough_cil_withheld"]
            )
            retained_withheld_by_reconciliation = any(
                flag.startswith("S106_RETAINED_TOTAL_WITHHELD:") for flag in flags
            )
            retained_citation_complete = bool(b.get("retained_s106_citation_complete", 0))
            retained_evidence_incomplete = bool(
                b.get("retained_s106_evidence_withheld", 0)
                or (stored_retained_s106 is not None and not retained_citation_complete)
            )
            b["retained_s106_withheld"] = bool(
                (period_ineligible and b.get("reporting_period_data_withheld"))
                or (period_ineligible and stored_retained_s106 is not None)
                or s106_quarantined
                or retained_withheld_by_reconciliation
                or retained_evidence_incomplete
            )
            if b["retained_s106_withheld"]:
                b["retained_s106_gbp"] = None
            b["retained_s106_not_reported"] = b.get("retained_s106_gbp") is None and not b["retained_s106_withheld"]
            b["indexed_unspent_transport_withheld"] = bool(
                (period_ineligible and (stored_transport_stats["pot_count"] > 0 or stored_transport_stats["unspent_transport_gbp"] is not None))
                or global_quarantine
                or b["quarantined_funding_streams"]
            )
            b["indexed_unspent_transport_not_reported"] = (
                not b["indexed_unspent_transport_withheld"]
                and (st["pot_count"] == 0 or st["unspent_transport_gbp"] is None)
            )
            b["indexed_unspent_transport_gbp"] = (
                None
                if b["indexed_unspent_transport_withheld"] or b["indexed_unspent_transport_not_reported"]
                else st["unspent_transport_gbp"]
            )
            b["danger_hotspots"] = hotspots_by_lpa.get(b["lpa_code"], [])
        return {"count": len(lpas), "boroughs": lpas}
    finally:
        eng.close()


def build_councillor_question_draft(results: list[dict[str, Any]]) -> str | None:
    """
    H4.3: Build a status-aware councillor question draft preferring unspent pots
    and using round(distance_m) to match UI hotspot distance rounding.
    """
    if not results:
        return None
    spendable = next((r for r in results if r.get("status") in ("unallocated", "allocated_unspent")), None)
    target = spendable if spendable is not None else results[0]

    hs = target.get("nearest_hotspot")
    hs_note = (
        f" — located {round(float(hs['distance_m']))}m from LCC Danger Hotspot '{hs['name']}'"
        if hs and hs.get("distance_m") is not None
        else ""
    )
    claw_note = (
        f" (clawback deadline: {target['clawback_expiry_date']})"
        if target.get("clawback_expiry_date")
        else ""
    )
    loc = target.get("site_address") or target.get("ward") or target["citation"]["verbatim_row_label"]
    stream = str(target["funding_stream"]).replace("_", " ")
    pot_status = str(target.get("status") or "")
    header = (
        f"According to {target['lpa_name']}'s 2025/26 Infrastructure Funding Statement "
        f"(p.{target['citation']['page_number']}, '{target['citation']['verbatim_row_label']}'), "
        f"£{target['amount_gbp']:,.0f} in {stream} funding"
    )

    if pot_status == "spent_in_year":
        return (
            f"{header} was reported as spent in 2025/26 at {loc}{hs_note}. "
            f"Can the Cabinet Member publish the itemised delivery audit and confirm what LTN 1/20-compliant "
            f"cycling infrastructure was delivered on-street with this expenditure?"
        )
    if pot_status == "secured_not_received":
        return (
            f"{header} has been secured under planning obligations (not yet received) at {loc}{hs_note}{claw_note}. "
            f"Can the Cabinet Member confirm the development trigger date for collecting this contribution "
            f"and ringfence it for LTN 1/20-compliant cycle safety improvements upon receipt?"
        )
    if pot_status == "allocation_reported":
        return (
            f"{header} was reported as allocated during 2025/26 at {loc}, but the source does not state whether it "
            f"remained unspent at year end. Can the Cabinet Member publish the year-end reconciliation before any "
            f"further allocation is considered?"
        )
    if pot_status == "unverified":
        return (
            f"{header} appears in an in-year or gross-allocation table at {loc}, but its spendable year-end balance "
            f"has not been verified. Can the Cabinet Member publish the reconciliation showing how much remains "
            f"available for new cycle safety improvements?"
        )
    return (
        f"{header} is currently {pot_status.replace('_', ' ')} at {loc}{hs_note}{claw_note}. "
        f"Ahead of the March capital budget vote, will the Cabinet Member commit to allocating these funds "
        f"to LTN 1/20-compliant cycle safety improvements?"
    )


@app.post("/api/search")
def search_pots(req: SearchRequest):
    eng = _get_engine()
    try:
        out = eng.search(
            query=req.query,
            borough=req.borough,
            funding_stream=req.funding_stream,
            category=req.category,
            status=req.status,
            max_clawback_months=req.max_clawback_months,
            max_hotspot_dist_m=req.max_hotspot_dist_m,
            top_k=req.top_k,
        )
        for result in out["results"]:
            if result.get("status") == "allocation_reported":
                result["data_quality_caveat"] = (
                    "Reported allocation; the source does not state whether it remained unspent at year end."
                )
            elif result.get("status") == "unverified":
                result["data_quality_caveat"] = (
                    "Unverified in-year or gross-allocation figure; not established as available at year end."
                )
        draft = build_councillor_question_draft(out.get("results") or [])
        if draft:
            out["councillor_question_draft"] = draft
        return out
    finally:
        eng.close()


@app.get("/api/boroughs/{lpa_code}/foi")
def generate_foi(lpa_code: str):
    eng = _get_engine()
    try:
        lpa = eng.resolve_borough(lpa_code)
        if not lpa:
            raise HTTPException(status_code=404, detail=f"Unknown LPA code: {lpa_code}")
        name = lpa["lpa_name"]
        draft = f"""Subject: Freedom of Information / EIR Request — 2025/26 Infrastructure Funding Statement & Unspent S106/CIL Transport Contributions ({name})

Dear Freedom of Information Officer ({name}),

Under the Freedom of Information Act 2000 and the Environmental Information Regulations 2004, and with reference to the Council's statutory duty under Regulation 121A of the Community Infrastructure Levy Regulations 2010 (as amended) to publish an Infrastructure Funding Statement for 2025/26 by 31 December 2026, please provide the following information in machine-readable format (CSV or XLSX):

1. A copy of (or direct public URL to) {name}'s published 2025/26 Infrastructure Funding Statement (Schedule 2 Paragraph 1 Borough CIL summary and Paragraph 3 Section 106 summary, excluding Mayoral CIL).
2. A line-item schedule of all unallocated and allocated-but-unspent Section 106 contributions held as of 31 March 2026 earmarked for transport, highways, cycling, walking, Healthy Streets, or public realm, including: planning reference, site address/postcode, amount held (£), and contractual clawback/expiry date.
3. Current unspent Neighbourhood CIL (NCIL) balances by ward and the dates of the next public community bidding window.

Yours faithfully,
[Local LCC Borough Group Coordinator — {name}]
"""
        return {
            "lpa_code": lpa["lpa_code"],
            "lpa_name": name,
            "compliance_status": lpa["compliance_status"],
            "foi_draft": draft.strip(),
        }
    finally:
        eng.close()


@app.get("/api/map")
def map_data():
    eng = _get_engine()
    try:
        quarantine_column = (
            "quarantined_funding_streams_json"
            if eng._has_quarantine_column
            else "'[]' AS quarantined_funding_streams_json"
        )
        joined_quarantine_column = (
            "l.quarantined_funding_streams_json"
            if eng._has_quarantine_column
            else "'[]' AS quarantined_funding_streams_json"
        )
        lpa_rows = eng.conn.execute(
            f"SELECT lpa_code, needs_human_review, {quarantine_column} FROM lpas"
        ).fetchall()
        withheld_by_lpa: dict[str, list[str]] = {}
        for row in lpa_rows:
            try:
                streams = json.loads(row["quarantined_funding_streams_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                streams = []
            if int(row["needs_human_review"] or 0) == 1:
                withheld_by_lpa[row["lpa_code"]] = streams or ["ALL_FUNDING_STREAMS"]

        pot_rows = eng.conn.execute(
            f"""
            SELECT p.pot_id, p.lpa_code, p.lpa_name, p.funding_stream, p.category, p.status,
                   p.amount_gbp, p.site_address, p.ward, p.postcode, p.lat, p.lon,
                   p.nearest_hotspot_id, p.nearest_hotspot_name, p.nearest_hotspot_dist_m,
                   p.description, p.source_url, p.page_number, p.table_ref, p.verbatim_row_label,
                   l.needs_human_review, {joined_quarantine_column}
            FROM pots AS p
            JOIN lpas AS l ON l.lpa_code = p.lpa_code
            WHERE p.lat IS NOT NULL AND p.lon IS NOT NULL
              AND p.status NOT IN ('unverified', 'allocation_reported')
              AND l.compliance_status NOT IN ('missing_2025_26', 'legacy_transition')
            ORDER BY p.amount_gbp DESC
            """
        ).fetchall()
        pots = []
        for r in pot_rows:
            if int(r["needs_human_review"] or 0) == 1:
                streams = withheld_by_lpa.get(r["lpa_code"], ["ALL_FUNDING_STREAMS"])
                if "ALL_FUNDING_STREAMS" in streams or r["funding_stream"] in streams:
                    continue
            pots.append({
                "pot_id": r["pot_id"],
                "lpa_code": r["lpa_code"],
                "lpa_name": r["lpa_name"],
                "funding_stream": r["funding_stream"],
                "category": r["category"],
                "status": r["status"],
                "amount_gbp": r["amount_gbp"],
                "site_address": r["site_address"],
                "ward": r["ward"],
                "postcode": r["postcode"],
                "lat": r["lat"],
                "lon": r["lon"],
                "nearest_hotspot_id": r["nearest_hotspot_id"],
                "nearest_hotspot_name": r["nearest_hotspot_name"],
                "nearest_hotspot_dist_m": r["nearest_hotspot_dist_m"],
                "description": r["description"],
                "citation": {
                    "source_url": r["source_url"],
                    "page_number": r["page_number"],
                    "table_ref": r["table_ref"],
                    "verbatim_row_label": r["verbatim_row_label"],
                },
            })
        hs_rows = eng.conn.execute(
            """
            SELECT id, rank, name, lpa_code, borough, lat, lon, fatal, serious, slight, period
            FROM hotspots
            ORDER BY rank
            """
        ).fetchall()
        hotspots = [dict(r) for r in hs_rows]
        return {
            "counts": {"geocoded_pots": len(pots), "hotspots": len(hotspots)},
            "pots": pots,
            "hotspots": hotspots,
            "withheld_funding_streams_by_lpa": withheld_by_lpa,
        }
    finally:
        eng.close()


@app.get("/api/changes")
def daily_changes():
    if not CHANGELOG_PATH.exists():
        return {"runs": []}
    return {"runs": json.loads(CHANGELOG_PATH.read_text(encoding="utf-8"))}
