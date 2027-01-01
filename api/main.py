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

import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from retrieval_engine import LCCRetrievalEngine, _deadline_state, months_until  # noqa: E402

DB_PATH = Path(os.environ.get("LCC_DB_PATH", str(REPO_ROOT / "data" / "lcc_search.db")))
MONEY_IN_FLAG_RE = re.compile(
    r"(?:£\s*\d[\d,]*(?:\.\d+)?|\bGBP\s*\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?\s*GBP\b)",
    re.IGNORECASE,
)
CHANGELOG_PATH = REPO_ROOT / "data" / "daily_changelog.json"
STANDALONE_UI_PATH = REPO_ROOT / "web" / "standalone.html"
COMPARISON_JS_PATH = REPO_ROOT / "web" / "comparison.js"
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



REQUIRED_INDEX_COLUMNS = {
    "meta": {"key", "value"},
    "lpas": {"lpa_code", "lpa_name", "authority_type", "primary_domain", "compliance_status", "publication_date",
             "unspent_borough_cil_gbp", "retained_s106_gbp", "mayoral_cil_excluded_gbp", "ncil_open_bidding_window",
             "needs_human_review", "reconciliation_flags_json", "source_url"},
    "pots": {"pot_id", "lpa_code", "lpa_name", "funding_stream", "category", "status", "amount_gbp", "planning_ref",
             "site_address", "postcode", "ward", "lat", "lon", "clawback_expiry_date", "clawback_months_left",
             "nearest_hotspot_id", "nearest_hotspot_name", "nearest_hotspot_dist_m", "description", "source_url",
             "page_number", "table_ref", "verbatim_row_label", "search_text", "tfidf_vec_json"},
    "hotspots": {"id", "rank", "name", "lpa_code", "borough", "lat", "lon", "fatal", "serious", "slight", "period"},
    "pots_fts": {"pot_id", "lpa_code", "lpa_name", "ward", "site_address", "postcode", "category", "funding_stream",
                 "nearest_hotspot_name", "description", "verbatim_row_label"},
}


def _validate_index_schema(engine: LCCRetrievalEngine) -> None:
    for table, required in REQUIRED_INDEX_COLUMNS.items():
        columns = {row[1] for row in engine.conn.execute(f"PRAGMA table_info({table})")}
        if not required.issubset(columns):
            raise sqlite3.DatabaseError("Incomplete index schema")
    definition = engine.conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='pots_fts'").fetchone()
    if not definition or not re.search(r"\bUSING\s+fts5\s*\(", definition[0] or "", re.IGNORECASE):
        raise sqlite3.DatabaseError("Index search table is not FTS5")
    metadata = engine.conn.execute("SELECT value FROM meta WHERE key='idf_json'").fetchone()
    if metadata is None or metadata[0] is None or not isinstance(engine.idf, dict) or any(
        not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
        for value in engine.idf.values()
    ):
        raise sqlite3.DatabaseError("Invalid index scoring metadata")

def _get_engine() -> LCCRetrievalEngine:
    if not DB_PATH.exists():
        raise HTTPException(
            status_code=503,
            detail=f"Search index not built yet at {DB_PATH}. Run `python scripts/daily_sync.py` first.",
        )
    engine = None
    try:
        engine = LCCRetrievalEngine(DB_PATH, readonly=True, consistent_snapshot=True)
        _validate_index_schema(engine)
        return engine
    except (sqlite3.DatabaseError, ValueError, TypeError) as exc:
        if engine is not None:
            engine.close()
        raise HTTPException(status_code=503, detail="Search index is unavailable or not yet initialized.") from exc


class SearchRequest(BaseModel):
    query: str = Field(..., description="Search terms, or empty to browse a selected borough")
    borough: Optional[str] = Field(None, description="Borough name or GSS code (e.g. 'Southwark' or 'E09000028')")
    funding_stream: Optional[str] = Field(None, description="S106 | Borough_CIL | Neighbourhood_CIL | S278")
    category: Optional[str] = None
    status: Optional[str] = Field(None, description="unallocated | allocated_unspent | secured_not_received | spent_in_year | allocation_reported | unverified")
    apply_inferred_status: bool = Field(True, description="Apply a balance restriction inferred from the query")
    max_clawback_months: Optional[float] = Field(None, ge=0)
    max_hotspot_dist_m: Optional[float] = Field(None, ge=0)
    top_k: int = Field(8, ge=1, le=25)


@app.get("/", include_in_schema=False)
def serve_ui():
    if not STANDALONE_UI_PATH.exists():
        raise HTTPException(status_code=404, detail="Standalone UI file not found.")
    return FileResponse(STANDALONE_UI_PATH, media_type="text/html")


@app.get("/comparison.js", include_in_schema=False)
def comparison_script():
    return FileResponse(COMPARISON_JS_PATH, media_type="application/javascript")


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
            if (not isinstance(b["quarantined_funding_streams"], list)
                    or not all(isinstance(item, str) and item for item in b["quarantined_funding_streams"])):
                b["quarantined_funding_streams"] = []
            audited_ids = eng.audited_pot_ids(b["lpa_code"]) if b["quarantined"] else set()
            if b["quarantined"]:
                if not audited_ids or not b["quarantined_funding_streams"] or "ALL_FUNDING_STREAMS" in b["quarantined_funding_streams"]:
                    audited_ids = set()
                    b["quarantined_funding_streams"] = []
                b["quarantine_caveat"] = "Quarantined / unverified pending human audit reconciliation"
            st = stored_transport_stats
            if period_ineligible:
                st = {"pot_count": 0, "unspent_transport_gbp": None}
            elif b["quarantined"]:
                visible = sum(
                    row["pot_id"] in audited_ids and row["funding_stream"] not in b["quarantined_funding_streams"]
                    for row in eng.conn.execute("SELECT pot_id, funding_stream FROM pots WHERE lpa_code = ?", (b["lpa_code"],))
                )
                st = {"pot_count": visible, "unspent_transport_gbp": None}
            b["indexed_transport_pots"] = st["pot_count"]
            global_quarantine = b["quarantined"]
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


def build_councillor_question_draft(target: dict[str, Any]) -> str | None:
    """Build a question about one cited record, without asserting a current balance."""
    citation = target.get("citation") or {}
    if not target.get("lpa_name") or any(
        citation.get(key) in (None, "") for key in ("source_url", "page_number", "verbatim_row_label")
    ):
        return None

    questions = {
        "allocated_unspent": (
            "was reported as allocated but unspent.",
            "When is delivery planned, and does the commitment remain in place?",
        ),
        "unallocated": (
            "was reported as unallocated.",
            "What uses, if any, are eligible for this funding, and how could it be used?",
        ),
        "spent_in_year": (
            "was reported as spent.",
            "What was delivered with this expenditure, and when?",
        ),
        "secured_not_received": (
            "was reported as secured but not yet received.",
            "When and under what conditions does the council expect to collect this contribution?",
        ),
        "allocation_reported": (
            "was reported as allocated, but the source does not state whether it remained unspent at year end.",
            "What was delivered or is planned, and what is the current status of the allocation?",
        ),
        "unverified": (
            "was reported, but its status and remaining balance have not been verified.",
            "Can the council clarify the status and reconcile any remaining balance?",
        ),
    }
    status_text = questions.get(str(target.get("status") or ""))
    if not status_text:
        return None

    year = target.get("reporting_year")
    year_text = f" for {year}" if year else ""
    project = target.get("site_address") or target.get("ward") or citation["verbatim_row_label"]
    stream = str(target.get("funding_stream") or "").replace("_", " ")
    amount = target.get("amount_gbp")
    amount_text = f"£{amount:,.2f}".removesuffix(".00") + " in " if amount is not None else ""
    funding = f"{amount_text}{stream + ' ' if stream else ''}funding"
    return (
        f"According to {target['lpa_name']}'s Infrastructure Funding Statement{year_text}, "
        f"{funding} for {project} {status_text[0]} {status_text[1]} "
        f"Source: {citation['source_url']}; page {citation['page_number']}; "
        f"row: {citation['verbatim_row_label']}."
    )


def _finding_tokens(result: dict[str, Any]) -> tuple[str, str]:
    """Identify a cited row independently of its index ordinal, and version its evidence."""
    citation = result.get("citation") or {}
    identity = [
        result.get("lpa_code"), result.get("reporting_year"), result.get("funding_stream"),
        result.get("category"), result.get("planning_ref"), result.get("site_address"),
        citation.get("source_url"), citation.get("page_number"), citation.get("table_ref"),
        citation.get("verbatim_row_label"),
    ]
    evidence = identity + [
        result.get("lpa_name"), result.get("status"), result.get("amount_gbp"), result.get("postcode"),
        result.get("ward"), result.get("clawback_expiry_date"), result.get("description"),
        result.get("nearest_hotspot"),
    ]
    def digest(value: list[Any]) -> str:
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return digest(identity), digest(evidence)


def _decorate_finding(result: dict[str, Any]) -> None:
    if result.get("status") == "allocation_reported":
        result["data_quality_caveat"] = "Reported allocation; the source does not state whether it remained unspent at year end."
    elif result.get("status") == "unverified":
        result["data_quality_caveat"] = "Unverified in-year or gross-allocation figure; not established as available at year end."
    draft = build_councillor_question_draft(result)
    if draft:
        result["councillor_question_draft"] = draft
    result["share_identity"], result["share_revision"] = _finding_tokens(result)


def _finding_from_row(row: dict[str, Any]) -> dict[str, Any]:
    today = dt.date.today()
    result = {
        key: row.get(key) for key in (
            "pot_id", "lpa_code", "lpa_name", "reporting_year", "funding_stream", "category", "status",
            "amount_gbp", "planning_ref", "site_address", "postcode", "ward", "clawback_expiry_date", "description",
        )
    }
    result["clawback_months_left"] = months_until(row.get("clawback_expiry_date"), today)
    result["clawback_state"] = _deadline_state(row.get("clawback_expiry_date"), today)
    result["nearest_hotspot"] = (
        {"id": row["nearest_hotspot_id"], "name": row["nearest_hotspot_name"], "distance_m": row["nearest_hotspot_dist_m"]}
        if row.get("nearest_hotspot_id") else None
    )
    result["citation"] = {key: row.get(key) for key in ("source_url", "page_number", "table_ref", "verbatim_row_label")}
    _decorate_finding(result)
    return result


@app.post("/api/search")
def search_pots(req: SearchRequest):
    if not req.query.strip() and not (req.borough and req.borough.strip()):
        raise HTTPException(status_code=422, detail="Choose a borough or enter search terms.")
    eng = _get_engine()
    try:
        out = eng.search(
            query=req.query.strip(),
            borough=req.borough,
            funding_stream=req.funding_stream,
            category=req.category,
            status=req.status,
            apply_inferred_status=req.apply_inferred_status,
            max_clawback_months=req.max_clawback_months,
            max_hotspot_dist_m=req.max_hotspot_dist_m,
            top_k=req.top_k,
        )
        for result in out["results"]:
            _decorate_finding(result)
        # Keep the original response field for existing API clients.
        eligible = [r for r in out["results"] if r.get("councillor_question_draft")]
        preferred = next((r for r in eligible if r.get("status") in ("unallocated", "allocated_unspent")), None)
        if eligible:
            out["councillor_question_draft"] = (preferred or eligible[0])["councillor_question_draft"]
        return out
    finally:
        eng.close()


@app.get("/api/findings/{identity}")
def get_shared_finding(identity: str, revision: str, authority: str, stream: str, year: str = ""):
    if not re.fullmatch(r"[0-9a-f]{64}", identity) or not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise HTTPException(status_code=422, detail="This finding link is invalid.")
    if len(authority) > 32 or len(stream) > 32 or len(year) > 32:
        raise HTTPException(status_code=422, detail="This finding link is invalid.")
    eng = _get_engine()
    try:
        lpa = eng.resolve_borough(authority)
        if not lpa or lpa["lpa_code"] != authority:
            raise HTTPException(status_code=404, detail="The authority in this link is no longer available.")
        if lpa["compliance_status"] in ("missing_2025_26", "legacy_transition"):
            raise HTTPException(status_code=410, detail="The report for this authority is not verified by the tracker or is a legacy record; this finding is unavailable.")
        try:
            withheld = json.loads(lpa.get("quarantined_funding_streams_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            withheld = []
        if not isinstance(withheld, list) or not all(isinstance(item, str) and item for item in withheld):
            withheld = []
        audited_ids = eng.audited_pot_ids(authority) if lpa.get("needs_human_review") else None
        if stream in withheld or (audited_ids is not None and (not audited_ids or not withheld or "ALL_FUNDING_STREAMS" in withheld)):
            raise HTTPException(status_code=410, detail="This finding's figures are withheld while under review.")
        columns = {row["name"] for row in eng.conn.execute("PRAGMA table_info(pots)").fetchall()}
        if "reporting_year" not in columns:
            if year:
                raise HTTPException(status_code=410, detail="This index does not record reporting years, so the shared finding cannot be verified. Rebuild the index and search again.")
            rows = eng.conn.execute(
                "SELECT * FROM pots WHERE lpa_code = ? AND funding_stream = ?", (authority, stream)
            ).fetchall()
        else:
            rows = eng.conn.execute(
                "SELECT * FROM pots WHERE lpa_code = ? AND funding_stream = ? AND COALESCE(reporting_year, '') = ?",
                (authority, stream, year),
            ).fetchall()
        matching = [hit for hit in (_finding_from_row(dict(row)) for row in rows
                                    if audited_ids is None or row["pot_id"] in audited_ids)
                    if hit["share_identity"] == identity]
        if not matching:
            raise HTTPException(status_code=404, detail="This finding is no longer available, or its identifying evidence has changed. Run a new search and review the source.")
        exact = [hit for hit in matching if hit["share_revision"] == revision]
        if len(exact) != 1:
            raise HTTPException(status_code=409, detail="This finding's evidence has changed or is ambiguous. Run a new search and review the source.")
        return {"result": exact[0]}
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
        legacy = lpa["compliance_status"] == "legacy_transition"
        try:
            streams = json.loads(lpa.get("quarantined_funding_streams_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            streams = []
        if not isinstance(streams, list):
            streams = []
        stream_labels = {"S106": "Section 106", "Borough_CIL": "Borough CIL", "Neighbourhood_CIL": "Neighbourhood CIL"}
        reviewed_streams = [stream_labels[s] for s in streams if s in stream_labels]
        if legacy:
            addressee = "[Responsible current authority]"
            area = f"the area formerly covered by {name}"
            evidence = (
                f"Please identify the authority responsible for {area} and provide any 2025/26 "
                "Infrastructure Funding Statement, supporting schedules and records of any transferred developer contributions."
            )
        else:
            addressee = name
            area = name
            evidence = (
                f"Please provide a copy of, or a direct link to, {name}'s 2025/26 Infrastructure Funding Statement "
                "and the supporting Section 106 and CIL schedules."
            )
            if lpa.get("needs_human_review"):
                scope = ", ".join(reviewed_streams) if reviewed_streams else "Section 106 and CIL"
                evidence += f" Please also provide the supporting evidence and reconciliation for the {scope} figures identified by the tracker as under review."
        draft = f"""Subject: Information request — 2025/26 developer contributions ({area})

Dear Freedom of Information Officer, {addressee},

Under the Freedom of Information Act 2000 and the Environmental Information Regulations 2004, and with reference to Regulation 121A of the Community Infrastructure Levy Regulations 2010, please provide the following information, in machine-readable form where available:

1. {evidence}
2. A line-item schedule for 2025/26 showing contributions for transport, walking, cycling, highways and public realm, including the planning reference, site, amount, status, restrictions and any spending or repayment deadlines recorded for each contribution.
3. The underlying figures and reconciliation for receipts, allocations, expenditure and retained balances, including Neighbourhood CIL where held.

Yours faithfully,
[Your name]
[Your contact address]"""
        return {
            "lpa_code": lpa["lpa_code"],
            "lpa_name": name,
            "compliance_status": lpa["compliance_status"],
            "foi_draft": draft.strip(),
        }
    finally:
        eng.close()


@app.get("/api/map")
def map_data(include_unverified: bool = False):
    eng = _get_engine()
    try:
        lpa_rows = eng.conn.execute("SELECT * FROM lpas").fetchall()
        withheld_by_lpa: dict[str, list[str]] = {}
        audited_by_lpa: dict[str, set[str]] = {}
        for raw_row in lpa_rows:
            row = dict(raw_row)
            if int(row.get("needs_human_review") or 0) != 1:
                continue
            try:
                streams = json.loads(row.get("quarantined_funding_streams_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                streams = []
            audited = eng.audited_pot_ids(row["lpa_code"])
            if audited and isinstance(streams, list) and streams and all(isinstance(item, str) and item for item in streams) and "ALL_FUNDING_STREAMS" not in streams:
                withheld_by_lpa[row["lpa_code"]] = streams
                audited_by_lpa[row["lpa_code"]] = audited
            else:
                withheld_by_lpa[row["lpa_code"]] = ["ALL_FUNDING_STREAMS"]

        pot_columns = {column[1] for column in eng.conn.execute("PRAGMA table_info(pots)")}
        reporting_year_column = "p.reporting_year" if "reporting_year" in pot_columns else "NULL AS reporting_year"
        pot_rows = eng.conn.execute(
            f"""
            SELECT p.pot_id, p.lpa_code, p.lpa_name, {reporting_year_column},
                   p.funding_stream, p.category, p.status,
                   p.amount_gbp, p.site_address, p.ward, p.postcode, p.lat, p.lon,
                   p.nearest_hotspot_id, p.nearest_hotspot_name, p.nearest_hotspot_dist_m,
                   p.description, p.source_url, p.page_number, p.table_ref, p.verbatim_row_label,
                   l.needs_human_review, l.compliance_status
            FROM pots AS p
            JOIN lpas AS l ON l.lpa_code = p.lpa_code
            ORDER BY p.amount_gbp DESC
            """
        ).fetchall()
        records = []
        for r in pot_rows:
            if r["compliance_status"] in ("missing_2025_26", "legacy_transition"):
                continue
            if r["status"] in ("unverified", "allocation_reported") and not include_unverified:
                continue
            if int(r["needs_human_review"] or 0) == 1:
                streams = withheld_by_lpa.get(r["lpa_code"], ["ALL_FUNDING_STREAMS"])
                if ("ALL_FUNDING_STREAMS" in streams or r["funding_stream"] in streams
                        or r["pot_id"] not in audited_by_lpa.get(r["lpa_code"], set())):
                    continue
            record = {
                "pot_id": r["pot_id"],
                "lpa_code": r["lpa_code"],
                "lpa_name": r["lpa_name"],
                "reporting_year": r["reporting_year"],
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
            if r["status"] == "unverified":
                record["data_quality_caveat"] = "Unverified: its status and remaining balance have not been established."
            elif r["status"] == "allocation_reported":
                record["data_quality_caveat"] = "Reported allocation; the source does not state whether it remained unspent."
            records.append(record)
        pots = [record for record in records if record["lat"] is not None and record["lon"] is not None]
        hs_rows = eng.conn.execute(
            """
            SELECT id, rank, name, lpa_code, borough, lat, lon, fatal, serious, slight, period
            FROM hotspots
            ORDER BY rank
            """
        ).fetchall()
        hotspots = [dict(r) for r in hs_rows]
        return {
            "counts": {"records": len(records), "geocoded_pots": len(pots), "hotspots": len(hotspots)},
            "pots": pots,
            "records": records,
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
