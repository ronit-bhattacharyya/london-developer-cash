#!/usr/bin/env python3
"""
FastAPI Backend for London IFS Tracker (londonifs.org.uk).

Endpoints:
  GET  /api/health                  -> Index freshness, last daily sync, LPA compliance counts
  GET  /api/boroughs                -> Coverage register (34 current LPAs plus one legacy entry)
  POST /api/search                  -> Borough-scoped hybrid search with verbatim PDF citations
  GET  /api/boroughs/{code}/foi     -> Auto-drafted FOIA 2000 / EIR 2004 / CIL Reg 121A request
  GET  /api/changes                 -> Daily tracker changelog of new pots & compliance shifts
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from retrieval_engine import LCCRetrievalEngine  # noqa: E402

DB_PATH = Path(os.environ.get("LCC_DB_PATH", str(REPO_ROOT / "data" / "lcc_search.db")))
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
    title="London IFS Tracker API",
    version="1.0.0",
    description="Search API for indexed records from published London 2025/26 Infrastructure Funding Statements (londonifs.org.uk). The coverage register includes current authorities and a legacy LLDC transition entry; only a subset has published data, and the indexed categories currently focus on cycling and transport. Borough coverage statuses are returned by /api/boroughs.",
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
        return {
            "status": "ok",
            "db_path": str(DB_PATH),
            "built_at_utc": meta.get("built_at_utc"),
            "pots_indexed": int(meta.get("pot_count", 0)),
            "skipped_mcil": int(meta.get("skipped_mcil", 0)),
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
                       COALESCE(SUM(CASE WHEN status IN ('unallocated', 'allocated_unspent') THEN amount_gbp ELSE 0 END), 0) AS total_amt
                FROM pots
                GROUP BY lpa_code
                """
            ).fetchall()
        }

        for b in lpas:
            st = pot_stats.get(b["lpa_code"], {"pot_count": 0, "unspent_transport_gbp": 0.0})
            b["indexed_transport_pots"] = st["pot_count"]
            b["indexed_unspent_transport_gbp"] = st["unspent_transport_gbp"]
            b["danger_hotspots"] = hotspots_by_lpa.get(b["lpa_code"], [])
        return {"count": len(lpas), "boroughs": lpas}
    finally:
        eng.close()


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
        # Attach a ready-to-paste councillor question snippet for the top hit
        if out["results"]:
            top = out["results"][0]
            hs_note = (
                f" — located {int(top['nearest_hotspot']['distance_m'])}m from LCC Danger Hotspot '{top['nearest_hotspot']['name']}'"
                if top.get("nearest_hotspot")
                else ""
            )
            claw_note = (
                f" (clawback deadline: {top['clawback_expiry_date']})"
                if top.get("clawback_expiry_date")
                else ""
            )
            out["councillor_question_draft"] = (
                f"According to {top['lpa_name']}'s 2025/26 Infrastructure Funding Statement "
                f"(p.{top['citation']['page_number']}, '{top['citation']['verbatim_row_label']}'), "
                f"£{top['amount_gbp']:,.0f} in {top['funding_stream'].replace('_', ' ')} funding is currently "
                f"{top['status'].replace('_', ' ')} at {top['site_address'] or top['ward'] or top['citation']['verbatim_row_label']}{hs_note}{claw_note}. "
                f"Ahead of the March capital budget vote, will the Cabinet Member commit to allocating these funds "
                f"to LTN 1/20-compliant cycle safety improvements?"
            )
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
        pot_rows = eng.conn.execute(
            """
            SELECT pot_id, lpa_code, lpa_name, funding_stream, category, status,
                   amount_gbp, site_address, ward, postcode, lat, lon,
                   nearest_hotspot_id, nearest_hotspot_name, nearest_hotspot_dist_m,
                   description, source_url, page_number, table_ref, verbatim_row_label
            FROM pots
            WHERE lat IS NOT NULL AND lon IS NOT NULL
            ORDER BY amount_gbp DESC
            """
        ).fetchall()
        pots = [
            {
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
            }
            for r in pot_rows
        ]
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
        }
    finally:
        eng.close()


@app.get("/api/changes")
def daily_changes():
    if not CHANGELOG_PATH.exists():
        return {"runs": []}
    return {"runs": json.loads(CHANGELOG_PATH.read_text(encoding="utf-8"))}
