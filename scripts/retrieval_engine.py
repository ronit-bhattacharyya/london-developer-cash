#!/usr/bin/env python3
"""
Hybrid Borough Search & Grounded Retrieval Engine for London Cycling Campaign (LCC).

Architecture:
  - Storage: Single portable SQLite database (`data/lcc_search.db`) with FTS5 full-text index.
  - Retrieval: Hybrid BM25 (SQLite FTS5) + Semantic Cosine Similarity (lightweight char/word TF-IDF
    or optional Gemini text-embedding-004 when GEMINI_API_KEY is configured), fused via
    Reciprocal Rank Fusion (RRF, k=60).
  - Hard Guardrails:
      * Strict borough isolation (`lpa_code` / `borough` SQL WHERE predicate BEFORE fusion)
      * Mayoral CIL exclusion at index ingestion time
      * Mandatory verbatim PDF citations (`source_url`, `page_number`, `verbatim_row_label`)
      * Safe abstention with FOI trigger for non-compliant (`missing_2025_26`) LPAs
      * Haversine geospatial matching to 2026 LCC Danger Hotspots
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import json
import math
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

UNSPENT_QUERY_RE = re.compile(
    r"\b(unspent|unallocated|available|remaining|balance|still\s+to\s+spend|yet\s+to\s+spend|(?:not\s+)?yet\s+(?:to\s+be\s+)?spent|has\s+not\s+been\s+spent|left\s+to\s+spend|funds?\s+(?:are\s+)?left|cash\s+left|funding\s+(?:(?:is|are)\s+)?(?:left|remain(?:s|ing)?|available)|money\s+(?:(?:is|are)\s+)?(?:left|remain(?:s|ing)?|available))\b"
    r"|\bhow\s+much(?:\s+(?:of\s+(?:it|that|this|the\s+(?:allocation|money|funding))|money))?(?:\s+is)?\s+(?:left|remain(?:s|ing)?)\b"
    r"|\bhow\s+much\b.{0,100}\b(?:allocation|funding|money)\b.{0,45}\b(?:is\s+)?(?:left|remain(?:s|ing)?|unspent)\b"
    r"|\bhow\s+much\b.{0,50}\b(?:was|were)\s+(?:left|remaining)\b"
    r"|\b(?:left|remaining)\b.{0,45}\bfrom\s+(?:the\s+)?reported\s+allocation\b"
    r"|\bwhat(?:['’]s|\s+is)\s+(?:left|remaining)\b",
    re.IGNORECASE,
)
PLANNING_REF_QUERY_RE = re.compile(
    r"\b(?:\d{2,4}\s*[/\-]\s*\d{3,}(?:\s*[/\-]\s*[A-Z]{2,10})?|\d{2,4}\s+\d{3,}(?:\s+[A-Z]{2,10})?|\d{6,}|[A-Z]?\d{5,}[A-Z]{2,})\b",
    re.IGNORECASE,
)
REPORTED_ALLOCATION_QUERY_RE = re.compile(
    r"\b(?:reported|disclosed|published)\b.{0,40}\ballocations?\b|\ballocations?\b.{0,40}\b(?:reported|disclosed|published)\b",
    re.IGNORECASE,
)
INDEPENDENT_POT_RELEASES: dict[str, dict[str, tuple[float, str, str]]] = {
    # Backed by audits/kingston-s106-release-audit.md and the pinned source SHA.
    "E09000021:900ac030fdaa0f1a752df6d6d473be4c30c4fb19fad066cb1d3f4fe579865aaf": {
        "E09000021-POT-001": (41000.0, "28", "Canbury Park Road - Contraflow Cycle Path"),
        "E09000021-POT-002": (32113.0, "28", "Kingston Town Centre Highways Renegeration (Part 1) - Hostile Vehicle Mitigation"),
        "E09000021-POT-003": (20000.0, "28", "Seething Wells: Highway Works (s106)"),
    }
}


def _normalize_planning_ref(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _independently_verified_pot_ids(record: dict[str, Any]) -> set[str]:
    code = str(record.get("lpa_code") or "")
    for document in record.get("source_documents") or []:
        sha256 = str(document.get("sha256") or "").lower()
        release = INDEPENDENT_POT_RELEASES.get(f"{code}:{sha256}")
        if release is None:
            continue
        document_url = document.get("url")
        verified: set[str] = set()
        for index, pot in enumerate(record.get("transport_and_active_travel_pots") or []):
            pot_id = str(pot.get("pot_id") or f"{code}-POT-{index + 1:03d}")
            expected = release.get(pot_id)
            citation = pot.get("citation") or {}
            if (
                expected is not None
                and pot.get("funding_stream") == "S106"
                and pot.get("status") == "allocated_unspent"
                and pot.get("amount_gbp") == expected[0]
                and str(citation.get("page_number") or "") == expected[1]
                and citation.get("verbatim_row_label") == expected[2]
                and citation.get("source_url") == document_url
            ):
                verified.add(pot_id)
        return verified
    return set()


def _borough_cil_headline_citation_complete(cil: dict[str, Any]) -> bool:
    citation = cil.get("total_unspent_borough_cil_gbp_citation") or {}
    if not (
        citation.get("source_url")
        and citation.get("page_number") not in (None, "")
        and citation.get("verbatim_row_label")
    ):
        return False
    evidence = f"{citation.get('table_ref') or ''} {citation.get('verbatim_row_label') or ''}"
    row_label = str(citation.get("verbatim_row_label") or "")
    if not re.search(r"\b(?:borough|bcil)\s+cil\b", evidence, re.IGNORECASE):
        return False
    if re.search(
        r"\b(?:combined|mayoral|mcil\s*[12]?|crossrail|elizabeth\s+line|tfl|pass[- ]?through|opening)\b",
        evidence,
        re.IGNORECASE,
    ):
        return False
    current_period = bool(re.search(r"\b2025\s*[/\-]\s*26\b", evidence, re.IGNORECASE))
    closing_date = bool(re.search(r"\b(?:31\s+march\s+2026|31[/.-]0?3[/.-]2026)\b", evidence, re.IGNORECASE))
    dates = re.findall(
        r"\b(?:\d{1,2}[/.-]\d{1,2}[/.-]20\d{2}|\d{1,2}\s+[A-Za-z]+\s+20\d{2})\b", evidence
    )
    valid_dates = all(
        re.fullmatch(r"31(?:[/.-]0?3|\s+March)\s*[/.-]?\s*2026", date, re.IGNORECASE) for date in dates
    )
    closing_statement = bool(
        re.search(
            r"\b(?:year[- ]end|end of (?:the )?(?:reported )?year|closing|as at|at the end of)\b",
            row_label,
            re.IGNORECASE,
        )
    )
    return bool(
        (current_period or closing_date)
        and valid_dates
        and re.search(r"\b(?:total|balance|unspent|retained)\b", evidence, re.IGNORECASE)
        and re.search(r"\b(?:balance|unspent|retained)\b", row_label, re.IGNORECASE)
        and not re.search(r"\b(?:spen[dt]|expenditure|receipt|received|issued|allocation)\b", row_label, re.IGNORECASE)
        and closing_statement
    )


def _retained_s106_citation_complete(retained: dict[str, Any]) -> bool:
    citation = retained.get("citation") or {}
    if retained.get("reporting_basis") != "cumulative" or not all(
        citation.get(key) not in (None, "") for key in ("source_url", "page_number", "verbatim_row_label")
    ):
        return False
    evidence = f"{citation.get('table_ref') or ''} {citation.get('verbatim_row_label') or ''}"
    fiscal_periods = re.findall(r"\b20\d{2}\s*[/\-]\s*\d{2}\b", evidence, re.IGNORECASE)
    period = bool(re.search(r"\b2025\s*[/\-]\s*26\b", evidence, re.IGNORECASE))
    closing_date = bool(re.search(r"\b(?:31\s+march\s+2026|31[/.-]0?3[/.-]2026)\b", evidence, re.IGNORECASE))
    dates = re.findall(
        r"\b(?:\d{1,2}[/.-]\d{1,2}[/.-]20\d{2}|\d{1,2}\s+[A-Za-z]+\s+20\d{2})\b", evidence
    )
    return bool(
        re.search(r"\bs106\b", evidence, re.IGNORECASE)
        and not re.search(r"\b(?:borough|neighbourhood|mayoral)?\s*cil\b|\bmcil\b|\bcrossrail\b|\belizabeth\s+line\b|\btfl\b|pass[- ]?through", evidence, re.IGNORECASE)
        and re.search(r"\bretain(?:ed|s)?\b", evidence, re.IGNORECASE)
        and (period or closing_date)
        and all(re.sub(r"\s+", "", value).replace("-", "/") == "2025/26" for value in fiscal_periods)
        and all(
            re.fullmatch(r"31(?:[/.-]0?3|\s+March)\s*[/.-]?\s*2026", date, re.IGNORECASE) for date in dates
        )
        and (
            closing_date
            or re.search(r"\b(?:year[- ]end|end of (?:the )?2025\s*[/\-]\s*26)\b", evidence, re.IGNORECASE)
        )
    )


def _planning_ref_appears(ref: str, query: str) -> bool:
    normalized = _normalize_planning_ref(ref)
    if len(normalized) < 5:
        return False
    pattern = r"(?<![A-Z0-9])" + r"[^A-Z0-9]*".join(re.escape(char) for char in normalized) + r"(?![A-Z0-9])"
    return bool(re.search(pattern, query, re.IGNORECASE))

MCIL_DENYLIST = ("mayoral cil", "mcil", "mcil1", "mcil2", "crossrail", "elizabeth line cil")

BOROUGH_ALIASES: dict[str, str] = {
    "opdc": "MDC-OPDC",
    "old oak": "MDC-OPDC",
    "park royal": "MDC-OPDC",
    "lldc": "MDC-LLDC",
    "legacy": "MDC-LLDC",
    "olympic park": "MDC-LLDC",
    "rbkc": "E09000020",
    "k&c": "E09000020",
    "kensington & chelsea": "E09000020",
    "lbhf": "E09000013",
    "h&f": "E09000013",
    "hammersmith & fulham": "E09000013",
    "lbbd": "E09000002",
    "b&d": "E09000002",
    "barking & dagenham": "E09000002",
    "rbg": "E09000011",
    "royal greenwich": "E09000011",
    "city": "E09000001",
    "city of london corporation": "E09000001",
}
STOPWORDS = {
    "the", "a", "an", "in", "on", "at", "for", "of", "to", "and", "or", "is", "are",
    "with", "by", "from", "near", "around", "about", "what", "which", "show", "me",
    "find", "get", "any", "how", "much", "money", "cash", "funding", "funds", "pots",
}

SYNONYM_MAP = {
    "bike": ["cycle", "cycling", "bicycle", "active travel"],
    "bikes": ["cycle", "cycling", "bicycle", "hangar"],
    "biking": ["cycling", "cycle", "active travel"],
    "lane": ["cycleway", "corridor", "route", "segregated"],
    "lanes": ["cycleway", "corridor", "route", "segregated"],
    "hangars": ["hangar", "cycle parking", "storage"],
    "parking": ["hangar", "cycle parking", "stands"],
    "crossing": ["junction", "signal", "pedestrian", "toucan", "cyclops"],
    "junctions": ["junction", "crossing", "cyclops", "highways"],
    "expiring": ["clawback", "expiry", "deadline", "unspent"],
    "clawback": ["expiring", "expiry", "deadline", "refund"],
    "ncil": ["neighbourhood cil", "neighborhood cil", "ward"],
    "towpath": ["canal", "greenway", "waterway", "walking", "cycling"],
    "school": ["school street", "school streets", "pedestrian"],
}


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    return [t for t in tokens if len(t) > 1 and t not in STOPWORDS]


def expand_query_tokens(text: str) -> list[str]:
    base = tokenize(text)
    expanded = list(base)
    for tok in base:
        if tok in SYNONYM_MAP:
            for syn in SYNONYM_MAP[tok]:
                expanded.extend(tokenize(syn))
    return expanded


def months_until(date_str: str | None, ref_date: dt.date | None = None) -> float | None:
    if not date_str:
        return None
    ref = ref_date or dt.date(2026, 12, 30)
    try:
        target = dt.date.fromisoformat(date_str[:10])
    except ValueError:
        return None
    return round((target - ref).days / 30.4375, 1)


def _expiry_date(value: Any) -> dt.date | None:
    """Only an actual ISO date is evidence of a recorded deadline."""
    if not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def _deadline_state(value: Any, today: dt.date) -> str:
    expiry = _expiry_date(value)
    return "unknown" if expiry is None else "expired" if expiry < today else "upcoming"


def _window_end(today: dt.date, months: float) -> dt.date:
    # Whole-month windows end on the same calendar day (or the last day of
    # the month); fractional windows are supported for API callers as well.
    if not math.isfinite(months) or months >= (9999 - today.year) * 12:
        return dt.date.max
    whole = int(months)
    month_index = today.year * 12 + today.month - 1 + whole
    year, month = divmod(month_index, 12)
    month += 1
    end = dt.date(year, month, min(today.day, calendar.monthrange(year, month)[1]))
    return end + dt.timedelta(days=(months - whole) * 30.4375)


def _deadline_coverage(records: list[dict[str, Any]], today: dt.date) -> dict[str, Any]:
    dates = [_expiry_date(row.get("clawback_expiry_date")) for row in records]
    known = sum(date is not None for date in dates)
    return {
        "eligible_records": len(records),
        "known_dates": known,
        "unknown_dates": len(records) - known,
        "expired_dates": sum(date is not None and date < today for date in dates),
        "as_of": today.isoformat(),
    }


def _is_mcil_contaminated(text: str) -> bool:
    low = text.lower()
    return any(term in low for term in MCIL_DENYLIST)


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        DROP TABLE IF EXISTS lpas;
        DROP TABLE IF EXISTS hotspots;
        DROP TABLE IF EXISTS pots;
        DROP TABLE IF EXISTS pots_fts;
        DROP TABLE IF EXISTS planning_ref_owners;
        DROP TABLE IF EXISTS audited_pot_releases;
        DROP TABLE IF EXISTS meta;

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE lpas (
            lpa_code TEXT PRIMARY KEY,
            lpa_name TEXT NOT NULL,
            authority_type TEXT NOT NULL,
            primary_domain TEXT,
            compliance_status TEXT NOT NULL,
            publication_date TEXT,
            unspent_borough_cil_gbp REAL,
            unspent_borough_cil_citation_complete INTEGER NOT NULL DEFAULT 0,
            retained_s106_gbp REAL,
            retained_s106_citation_complete INTEGER NOT NULL DEFAULT 0,
            retained_s106_evidence_withheld INTEGER NOT NULL DEFAULT 0,
            mayoral_cil_excluded_gbp REAL,
            ncil_open_bidding_window TEXT,
            needs_human_review INTEGER NOT NULL DEFAULT 0,
            reconciliation_flags_json TEXT NOT NULL DEFAULT '[]',
            quarantined_funding_streams_json TEXT NOT NULL DEFAULT '[]',
            reporting_period_data_withheld INTEGER NOT NULL DEFAULT 0,
            source_url TEXT
        );

        CREATE TABLE planning_ref_owners (
            normalized_ref TEXT NOT NULL,
            planning_ref TEXT NOT NULL,
            lpa_code TEXT NOT NULL,
            pot_id TEXT NOT NULL,
            PRIMARY KEY (normalized_ref, lpa_code, pot_id)
        );

        CREATE TABLE audited_pot_releases (
            lpa_code TEXT NOT NULL,
            pot_id TEXT PRIMARY KEY,
            funding_stream TEXT NOT NULL,
            status TEXT NOT NULL,
            amount_gbp REAL NOT NULL,
            source_url TEXT NOT NULL,
            page_number TEXT NOT NULL,
            verbatim_row_label TEXT NOT NULL
        );

        CREATE TABLE hotspots (
            id TEXT PRIMARY KEY,
            rank INTEGER NOT NULL,
            name TEXT NOT NULL,
            lpa_code TEXT NOT NULL,
            borough TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            fatal INTEGER NOT NULL,
            serious INTEGER NOT NULL,
            slight INTEGER NOT NULL,
            period TEXT NOT NULL
        );

        CREATE TABLE pots (
            pot_id TEXT PRIMARY KEY,
            lpa_code TEXT NOT NULL,
            lpa_name TEXT NOT NULL,
            reporting_year TEXT,
            funding_stream TEXT NOT NULL,
            category TEXT NOT NULL,
            status TEXT NOT NULL,
            amount_gbp REAL NOT NULL,
            planning_ref TEXT,
            site_address TEXT,
            postcode TEXT,
            ward TEXT,
            lat REAL,
            lon REAL,
            clawback_expiry_date TEXT,
            clawback_months_left REAL,
            nearest_hotspot_id TEXT,
            nearest_hotspot_name TEXT,
            nearest_hotspot_dist_m REAL,
            description TEXT NOT NULL,
            source_url TEXT NOT NULL,
            page_number TEXT NOT NULL,
            table_ref TEXT,
            verbatim_row_label TEXT NOT NULL,
            search_text TEXT NOT NULL,
            tfidf_vec_json TEXT NOT NULL
        );

        CREATE INDEX idx_pots_lpa ON pots(lpa_code);
        CREATE INDEX idx_pots_stream ON pots(funding_stream);
        CREATE INDEX idx_pots_status ON pots(status);
        CREATE INDEX idx_pots_clawback ON pots(clawback_months_left);

        CREATE VIRTUAL TABLE pots_fts USING fts5(
            pot_id UNINDEXED,
            lpa_code UNINDEXED,
            lpa_name,
            ward,
            site_address,
            postcode,
            category,
            funding_stream,
            nearest_hotspot_name,
            description,
            verbatim_row_label,
            tokenize='porter unicode61'
        );
        """
    )


def build_index(
    parsed_dir: Path,
    lpas_csv: Path,
    hotspots_json: Path,
    db_path: Path,
) -> dict[str, Any]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    init_db(conn)

    # 1. Load 35 LPAs baseline from CSV
    lpa_registry: dict[str, dict[str, Any]] = {}
    with lpas_csv.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            lpa_registry[row["lpa_code"]] = {
                "lpa_code": row["lpa_code"],
                "lpa_name": row["lpa_name"],
                "authority_type": row["authority_type"],
                "primary_domain": row["primary_domain"],
                "compliance_status": "legacy_transition" if row["status"] == "legacy_transition" else "missing_2025_26",
                "publication_date": None,
                "unspent_borough_cil_gbp": None,
                "unspent_borough_cil_citation_complete": 0,
                "retained_s106_gbp": None,
                "retained_s106_citation_complete": 0,
                "retained_s106_evidence_withheld": 0,
                "mayoral_cil_excluded_gbp": None,
                "ncil_open_bidding_window": None,
                "needs_human_review": 0,
                "reconciliation_flags_json": "[]",
                "quarantined_funding_streams_json": "[]",
                "reporting_period_data_withheld": 0,
                "source_url": row.get("seed_ifs_2025_26_url") or None,
            }

    # 2. Load LCC Danger Hotspots
    hotspots = json.loads(hotspots_json.read_text(encoding="utf-8"))
    for hs in hotspots:
        conn.execute(
            """
            INSERT INTO hotspots (id, rank, name, lpa_code, borough, lat, lon, fatal, serious, slight, period)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                hs["id"], hs["rank"], hs["name"], hs["lpa_code"], hs["borough"],
                hs["lat"], hs["lon"], hs["fatal"], hs["serious"], hs["slight"], hs["period"]
            ),
        )

    # 3. Ingest parsed JSONs, filter MCIL, compute hotspot proximity
    raw_pots: list[dict[str, Any]] = []
    skipped_mcil = 0
    quarantined_lpas = 0

    for fpath in sorted(parsed_dir.glob("*.json")):
        rec = json.loads(fpath.read_text(encoding="utf-8"))
        code = rec["lpa_code"]
        period_ineligible = rec.get("compliance_status") in {"missing_2025_26", "legacy_transition"}
        cil = rec.get("cil_schedule_2_para_1") or {}
        s106 = rec.get("s106_schedule_2_para_3") or {}
        recon = rec.get("reconciliation_checks") or {}
        source_pots = rec.get("transport_and_active_travel_pots") or []
        verified_pot_ids = _independently_verified_pot_ids(rec)
        quarantined_streams = set(recon.get("quarantined_funding_streams") or [])
        if recon.get("needs_human_review"):
            quarantined_streams.update({"Borough_CIL", "Neighbourhood_CIL"})
            if not verified_pot_ids:
                quarantined_streams.add("S106")
        docs = rec.get("source_documents") or []
        main_url = docs[0]["url"] if docs else None

        needs_review = 1 if recon.get("needs_human_review") else 0
        reporting_period_data_withheld = bool(
            period_ineligible
            and (
                cil.get("total_unspent_borough_cil_gbp") is not None
                or (s106.get("para_3i_total_retained_end_of_year") or {}).get("amount_gbp") is not None
                or cil.get("mayoral_cil_excluded_gbp") is not None
                or source_pots
            )
        )
        # Human review stays fail-closed except for pot rows pinned to an independent
        # source audit above; headline totals remain withheld while review is open.
        global_quarantine = bool(needs_review) and not verified_pot_ids
        quarantined_streams_sorted = [] if global_quarantine else sorted(quarantined_streams)
        if needs_review:
            quarantined_lpas += 1

        if code in lpa_registry:
            borough_cil_is_quarantined = global_quarantine or "Borough_CIL" in quarantined_streams
            ncil_is_quarantined = global_quarantine or "Neighbourhood_CIL" in quarantined_streams
            cil_is_quarantined = borough_cil_is_quarantined or ncil_is_quarantined
            s106_is_quarantined = global_quarantine or "S106" in quarantined_streams
            headline_citation_complete = _borough_cil_headline_citation_complete(cil)
            retained = s106.get("para_3i_total_retained_end_of_year") or {}
            retained_citation_complete = _retained_s106_citation_complete(retained)
            retained_withheld_by_reconciliation = any(
                str(flag).startswith("S106_RETAINED_TOTAL_WITHHELD:") for flag in recon.get("flags") or []
            )
            lpa_registry[code].update(
                {
                    "compliance_status": rec["compliance_status"],
                    "publication_date": rec.get("publication_date"),
                    "unspent_borough_cil_gbp": None
                    if period_ineligible or borough_cil_is_quarantined
                    else cil.get("total_unspent_borough_cil_gbp"),
                    "unspent_borough_cil_citation_complete": int(headline_citation_complete),
                    "retained_s106_gbp": None
                    if period_ineligible
                    or s106_is_quarantined
                    or retained_withheld_by_reconciliation
                    or bool(needs_review)
                    or not retained_citation_complete
                    else retained.get("amount_gbp"),
                    "retained_s106_citation_complete": int(retained_citation_complete),
                    "retained_s106_evidence_withheld": int(
                        retained.get("amount_gbp") is not None
                        and (bool(needs_review) or not retained_citation_complete)
                    ),
                    "mayoral_cil_excluded_gbp": None
                    if period_ineligible or cil_is_quarantined
                    else cil.get("mayoral_cil_excluded_gbp"),
                    "ncil_open_bidding_window": None
                    if period_ineligible or ncil_is_quarantined
                    else cil.get("ncil_open_bidding_window"),
                    "needs_human_review": needs_review,
                    "reporting_period_data_withheld": int(reporting_period_data_withheld),
                    "reconciliation_flags_json": json.dumps(recon.get("flags") or [], ensure_ascii=False),
                    "quarantined_funding_streams_json": json.dumps(quarantined_streams_sorted),
                    "source_url": main_url or lpa_registry[code]["source_url"],
                }
            )

        if period_ineligible:
            continue

        for idx, pot in enumerate(source_pots):
            pot_id = str(pot.get("pot_id") or f"{code}-POT-{idx + 1:03d}")
            cit = pot.get("citation") or {}
            # Enforce hard citation and MCIL guardrails at index time
            if not cit.get("source_url") or cit.get("page_number") in (None, "") or not cit.get("verbatim_row_label"):
                continue
            check_blob = f"{pot.get('description', '')} {cit.get('verbatim_row_label', '')}"
            if _is_mcil_contaminated(check_blob):
                skipped_mcil += 1
                continue

            planning_ref = str(pot.get("planning_ref") or "").strip()
            normalized_ref = _normalize_planning_ref(planning_ref)
            if len(normalized_ref) >= 5:
                conn.execute(
                    "INSERT OR IGNORE INTO planning_ref_owners (normalized_ref, planning_ref, lpa_code, pot_id) VALUES (?, ?, ?, ?)",
                    (normalized_ref, planning_ref, code, pot_id),
                )
            if pot.get("funding_stream") in quarantined_streams:
                continue
            if needs_review and pot_id not in verified_pot_ids:
                continue
            if needs_review:
                conn.execute(
                    "INSERT INTO audited_pot_releases VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (code, pot_id, pot["funding_stream"], pot["status"], float(pot["amount_gbp"]),
                     cit["source_url"], str(cit["page_number"]), cit["verbatim_row_label"]),
                )

            nearest_hs_id = None
            nearest_hs_name = None
            nearest_hs_dist = None
            if pot.get("lat") is not None and pot.get("lon") is not None:
                best = None
                for hs in hotspots:
                    d = haversine_m(pot["lat"], pot["lon"], hs["lat"], hs["lon"])
                    if best is None or d < best[0]:
                        best = (d, hs)
                if best is not None and best[0] <= 2500.0:
                    nearest_hs_dist = round(best[0], 1)
                    nearest_hs_id = best[1]["id"]
                    nearest_hs_name = best[1]["name"]

            search_text = " ".join(
                filter(
                    None,
                    [
                        rec["lpa_name"],
                        pot.get("funding_stream", "").replace("_", " "),
                        pot.get("category", "").replace("_", " "),
                        pot.get("status", "").replace("_", " "),
                        pot.get("ward"),
                        pot.get("site_address"),
                        pot.get("postcode"),
                        pot.get("planning_ref"),
                        nearest_hs_name,
                        pot.get("description"),
                        cit.get("verbatim_row_label"),
                    ],
                )
            )
            raw_pots.append(
                {
                    "pot_id": pot_id,
                    "lpa_code": code,
                    "lpa_name": rec["lpa_name"],
                    "reporting_year": rec.get("reporting_year"),
                    "funding_stream": pot["funding_stream"],
                    "category": pot["category"],
                    "status": pot["status"],
                    "amount_gbp": float(pot["amount_gbp"]),
                    "planning_ref": pot.get("planning_ref"),
                    "site_address": pot.get("site_address"),
                    "postcode": pot.get("postcode"),
                    "ward": pot.get("ward"),
                    "lat": pot.get("lat"),
                    "lon": pot.get("lon"),
                    "clawback_expiry_date": pot.get("clawback_expiry_date"),
                    "clawback_months_left": months_until(pot.get("clawback_expiry_date")),
                    "nearest_hotspot_id": nearest_hs_id,
                    "nearest_hotspot_name": nearest_hs_name,
                    "nearest_hotspot_dist_m": nearest_hs_dist,
                    "description": pot["description"],
                    "source_url": cit["source_url"],
                    "page_number": str(cit["page_number"]),
                    "table_ref": cit.get("table_ref"),
                    "verbatim_row_label": cit["verbatim_row_label"],
                    "search_text": search_text,
                }
            )

    # 4. Compute lightweight IDF over all indexed pots for semantic cosine reranking
    df_counts: Counter[str] = Counter()
    pot_tokens: list[list[str]] = []
    for p in raw_pots:
        toks = tokenize(p["search_text"])
        pot_tokens.append(toks)
        for t in set(toks):
            df_counts[t] += 1

    n_docs = max(len(raw_pots), 1)
    idf = {t: math.log((n_docs + 1.0) / (df + 1.0)) + 1.0 for t, df in df_counts.items()}

    for p, toks in zip(raw_pots, pot_tokens, strict=True):
        tf = Counter(toks)
        vec = {t: (cnt / max(len(toks), 1)) * idf.get(t, 1.0) for t, cnt in tf.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        vec = {t: round(v / norm, 5) for t, v in vec.items()}
        p["tfidf_vec_json"] = json.dumps(vec)

        conn.execute(
            """
            INSERT INTO pots VALUES (
                :pot_id, :lpa_code, :lpa_name, :reporting_year, :funding_stream, :category, :status,
                :amount_gbp, :planning_ref, :site_address, :postcode, :ward, :lat, :lon,
                :clawback_expiry_date, :clawback_months_left, :nearest_hotspot_id,
                :nearest_hotspot_name, :nearest_hotspot_dist_m, :description,
                :source_url, :page_number, :table_ref, :verbatim_row_label,
                :search_text, :tfidf_vec_json
            )
            """,
            p,
        )
        conn.execute(
            """
            INSERT INTO pots_fts (
                pot_id, lpa_code, lpa_name, ward, site_address, postcode,
                category, funding_stream, nearest_hotspot_name, description, verbatim_row_label
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["pot_id"], p["lpa_code"], p["lpa_name"], p["ward"] or "",
                p["site_address"] or "", p["postcode"] or "", p["category"].replace("_", " "),
                p["funding_stream"].replace("_", " "), p["nearest_hotspot_name"] or "",
                p["description"], p["verbatim_row_label"],
            ),
        )

    for info in lpa_registry.values():
        conn.execute(
            """
            INSERT INTO lpas (
                lpa_code, lpa_name, authority_type, primary_domain, compliance_status,
                publication_date, unspent_borough_cil_gbp, unspent_borough_cil_citation_complete,
                retained_s106_gbp, retained_s106_citation_complete, retained_s106_evidence_withheld,
                mayoral_cil_excluded_gbp, ncil_open_bidding_window, needs_human_review,
                reconciliation_flags_json, quarantined_funding_streams_json, reporting_period_data_withheld, source_url
            ) VALUES (
                :lpa_code, :lpa_name, :authority_type, :primary_domain, :compliance_status,
                :publication_date, :unspent_borough_cil_gbp, :unspent_borough_cil_citation_complete,
                :retained_s106_gbp, :retained_s106_citation_complete, :retained_s106_evidence_withheld,
                :mayoral_cil_excluded_gbp, :ncil_open_bidding_window, :needs_human_review,
                :reconciliation_flags_json, :quarantined_funding_streams_json, :reporting_period_data_withheld, :source_url
            )
            """,
            info,
        )

    now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
    conn.execute("INSERT INTO meta VALUES ('built_at_utc', ?)", (now_utc,))
    conn.execute("INSERT INTO meta VALUES ('idf_json', ?)", (json.dumps(idf),))
    conn.execute("INSERT INTO meta VALUES ('pot_count', ?)", (str(len(raw_pots)),))
    conn.execute("INSERT INTO meta VALUES ('skipped_mcil', ?)", (str(skipped_mcil),))
    conn.execute("INSERT INTO meta VALUES ('quarantined_lpas', ?)", (str(quarantined_lpas),))
    conn.commit()
    conn.close()

    return {
        "db_path": str(db_path),
        "built_at_utc": now_utc,
        "lpas_total": len(lpa_registry),
        "pots_indexed": len(raw_pots),
        "skipped_mcil": skipped_mcil,
        "quarantined_lpas": quarantined_lpas,
    }


class LCCRetrievalEngine:
    """Borough-scoped Hybrid Retrieval Engine (BM25 FTS5 + Cosine + RRF + Urgency Boost)."""

    def __init__(self, db_path: Path | str, *, readonly: bool = False, consistent_snapshot: bool = False):
        self.db_path = Path(db_path)
        if readonly:
            db_uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
            self.conn = sqlite3.connect(db_uri, uri=True, check_same_thread=False)
        else:
            self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        try:
            self.conn.row_factory = sqlite3.Row
            lpa_table = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'lpas'"
            ).fetchone()
            if lpa_table:
                columns = {row[1] for row in self.conn.execute("PRAGMA table_info(lpas)").fetchall()}
                if "quarantined_funding_streams_json" not in columns:
                    try:
                        self.conn.execute(
                            "ALTER TABLE lpas ADD COLUMN quarantined_funding_streams_json TEXT NOT NULL DEFAULT '[]'"
                        )
                        self.conn.commit()
                        columns.add("quarantined_funding_streams_json")
                    except sqlite3.OperationalError as exc:
                        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(lpas)").fetchall()}
                        if "quarantined_funding_streams_json" not in columns and "readonly" not in str(exc).lower():
                            raise
                for column, definition in (
                    ("retained_s106_citation_complete", "INTEGER NOT NULL DEFAULT 0"),
                    ("retained_s106_evidence_withheld", "INTEGER NOT NULL DEFAULT 0"),
                    ("reporting_period_data_withheld", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if column not in columns:
                        try:
                            self.conn.execute(f"ALTER TABLE lpas ADD COLUMN {column} {definition}")
                            self.conn.commit()
                            columns.add(column)
                        except sqlite3.OperationalError as exc:
                            columns = {row[1] for row in self.conn.execute("PRAGMA table_info(lpas)").fetchall()}
                            if column not in columns and "readonly" not in str(exc).lower():
                                raise
                self._has_quarantine_column = "quarantined_funding_streams_json" in columns
            else:
                self._has_quarantine_column = False
            if consistent_snapshot:
                # Request-scoped callers close the engine after using this snapshot.
                self.conn.execute("PRAGMA query_only=ON")
                self.conn.execute("BEGIN")
                columns = {row[1] for row in self.conn.execute("PRAGMA table_info(lpas)").fetchall()}
                self._has_quarantine_column = "quarantined_funding_streams_json" in columns
            row = self.conn.execute("SELECT value FROM meta WHERE key='idf_json'").fetchone()
            self.idf: dict[str, float] = json.loads(row["value"]) if row else {}
        except Exception:
            self.conn.close()
            raise

    def audited_pot_ids(self, lpa_code: str) -> set[str]:
        """Return independently audited release IDs; older indexes fail closed."""
        table = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'audited_pot_releases'"
        ).fetchone()
        if not table:
            return set()
        return {str(row[0]) for row in self.conn.execute(
            "SELECT r.pot_id FROM audited_pot_releases r JOIN pots p ON p.pot_id = r.pot_id "
            "AND p.lpa_code = r.lpa_code AND p.funding_stream = r.funding_stream "
            "AND p.status = r.status AND p.amount_gbp = r.amount_gbp AND p.source_url = r.source_url "
            "AND p.page_number = r.page_number AND p.verbatim_row_label = r.verbatim_row_label "
            "WHERE r.lpa_code = ?", (lpa_code,)
        )}

    @classmethod
    def from_snapshot(cls, conn: sqlite3.Connection, db_path: Path | str) -> LCCRetrievalEngine:
        """Borrow a caller-owned read transaction for gates on the published snapshot."""
        engine = cls.__new__(cls)
        engine.db_path = Path(db_path)
        engine.conn = conn
        columns = {row[1] for row in conn.execute("PRAGMA table_info(lpas)").fetchall()}
        engine._has_quarantine_column = "quarantined_funding_streams_json" in columns
        row = conn.execute("SELECT value FROM meta WHERE key='idf_json'").fetchone()
        engine.idf = json.loads(row["value"]) if row else {}
        return engine

    def close(self) -> None:
        self.conn.close()

    def resolve_borough(self, borough_or_code: str | None) -> dict[str, Any] | None:
        if not borough_or_code or not borough_or_code.strip():
            return None
        needle = borough_or_code.strip().lower()
        if needle in BOROUGH_ALIASES:
            row = self.conn.execute("SELECT * FROM lpas WHERE lpa_code = ? LIMIT 1", (BOROUGH_ALIASES[needle],)).fetchone()
            if row:
                return dict(row)

        row = self.conn.execute(
            "SELECT * FROM lpas WHERE lower(lpa_code) = ? OR lower(lpa_name) = ? LIMIT 1",
            (needle, needle),
        ).fetchone()
        if row:
            return dict(row)

        if len(needle) >= 3:
            # Partial names are convenient, but must be unique. Escape LIKE
            # metacharacters so input is treated as a literal substring.
            escaped = needle.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            rows = self.conn.execute(
                "SELECT * FROM lpas WHERE lower(lpa_code) LIKE ? ESCAPE '!' "
                "OR lower(lpa_name) LIKE ? ESCAPE '!' LIMIT 2",
                (f"%{escaped}", f"%{escaped}%"),
            ).fetchall()
            if len(rows) == 1:
                return dict(rows[0])
        return None

    def infer_borough_from_query(self, query: str) -> dict[str, Any] | None:
        q_low = query.lower()
        rows = self.conn.execute("SELECT * FROM lpas").fetchall()
        # Sort longest name first to match "Kensington and Chelsea" or "City of London" cleanly
        for r in sorted(rows, key=lambda x: len(x["lpa_name"]), reverse=True):
            if r["lpa_name"].lower() in q_low or r["lpa_code"].lower() in q_low:
                return dict(r)
        for alias, target_code in sorted(BOROUGH_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True):
            if alias == "city":
                continue
            if re.search(rf"\b{re.escape(alias)}\b", q_low):
                row = self.conn.execute("SELECT * FROM lpas WHERE lpa_code = ? LIMIT 1", (target_code,)).fetchone()
                if row:
                    return dict(row)
        return None

    @staticmethod
    def _extract_reconciliation_flags(lpa: dict[str, Any]) -> list[str]:
        raw = lpa.get("reconciliation_flags_json")
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed]
            except json.JSONDecodeError:
                pass
        return []

    def search(
        self,
        query: str,
        borough: str | None = None,
        funding_stream: str | None = None,
        category: str | None = None,
        status: str | None = None,
        max_clawback_months: float | None = None,
        max_hotspot_dist_m: float | None = None,
        top_k: int = 5,
        apply_inferred_status: bool = True,
    ) -> dict[str, Any]:
        inferred_unspent = bool(UNSPENT_QUERY_RE.search(query))
        active_unspent = inferred_unspent and apply_inferred_status
        inferred_unallocated = bool(re.search(r"\bunallocated\b", query, re.IGNORECASE))
        allowed_statuses = ("unallocated",) if inferred_unallocated else ("unallocated", "allocated_unspent")
        response = self._search(
            query=query, borough=borough, funding_stream=funding_stream, category=category,
            status=status, max_clawback_months=max_clawback_months,
            max_hotspot_dist_m=max_hotspot_dist_m, top_k=top_k,
            apply_inferred_status=apply_inferred_status,
        )
        response["status_filter"] = {
            "inferred_unspent": inferred_unspent,
            "inferred_unspent_active": active_unspent,
            "manual_status": status,
            "inferred_kind": "unallocated" if inferred_unallocated else "unspent" if inferred_unspent else None,
            "conflict": bool(active_unspent and status and status not in allowed_statuses),
        }
        response["match_explanation"] = (
            "Results can include broader topic matches based on related terms. "
            "Check each record's restrictions and source."
        )
        return response

    def _search(
        self,
        query: str,
        borough: str | None = None,
        funding_stream: str | None = None,
        category: str | None = None,
        status: str | None = None,
        max_clawback_months: float | None = None,
        max_hotspot_dist_m: float | None = None,
        top_k: int = 5,
        apply_inferred_status: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()

        has_explicit_borough = bool(borough and borough.strip())
        if has_explicit_borough:
            lpa = self.resolve_borough(borough)
            if lpa is None:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                b_clean = (borough or "").strip()
                return {
                    "query": query,
                    "borough_filter": b_clean,
                    "lpa_code": None,
                    "compliance_status": "unknown_borough",
                    "abstained": False,
                    "foi_recommended": False,
                    "borough_unresolved": True,
                    "message": f"Unknown borough/LPA filter: '{b_clean}'. Fail-closed: zero cross-borough results returned.",
                    "results": [],
                    "latency_ms": elapsed_ms,
                }
        else:
            lpa = self.infer_borough_from_query(query)

        lpa_code = lpa["lpa_code"] if lpa else None
        owned_planning_ref: str | None = None

        if lpa is None:
            planning_ref_index = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'planning_ref_owners'"
            ).fetchone()
            if planning_ref_index is None and PLANNING_REF_QUERY_RE.search(query):
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "query": query,
                    "borough_filter": None,
                    "lpa_code": None,
                    "compliance_status": "planning_reference_index_unavailable",
                    "abstained": True,
                    "foi_recommended": False,
                    "message": "This index cannot check planning-reference ownership across withheld records. Rebuild the search index or select an authority before reviewing the reference.",
                    "results": [],
                    "latency_ms": elapsed_ms,
                }
            ref_owners: dict[str, set[str]] = {}
            ref_labels: dict[str, str] = {}
            ref_rows = (
                self.conn.execute(
                    """
                    SELECT owners.lpa_code, owners.planning_ref
                    FROM planning_ref_owners AS owners
                    JOIN lpas ON lpas.lpa_code = owners.lpa_code
                    WHERE lpas.compliance_status NOT IN ('missing_2025_26', 'legacy_transition')
                    """
                ).fetchall()
                if planning_ref_index is not None
                else []
            )
            for row in ref_rows:
                ref = str(row["planning_ref"] or "").strip()
                normalized_ref = _normalize_planning_ref(ref)
                if len(normalized_ref) < 5:
                    continue
                ref_owners.setdefault(normalized_ref, set()).add(str(row["lpa_code"]))
                ref_labels.setdefault(normalized_ref, ref)
            query_ref_tokens = list(dict.fromkeys(PLANNING_REF_QUERY_RE.findall(query)))
            query_ref_norms = list(dict.fromkeys(_normalize_planning_ref(ref) for ref in query_ref_tokens))
            if len(query_ref_norms) > 1:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "query": query,
                    "borough_filter": None,
                    "lpa_code": None,
                    "compliance_status": "multiple_planning_references",
                    "abstained": True,
                    "foi_recommended": False,
                    "ambiguous_planning_references": query_ref_tokens,
                    "message": "This question names more than one planning reference. Search each reference separately so contributions are not assigned to the wrong development.",
                    "results": [],
                    "latency_ms": elapsed_ms,
                }
            matched_refs = sorted(
                normalized_ref
                for normalized_ref in ref_owners
                if _planning_ref_appears(ref_labels[normalized_ref], query)
            )
            if query_ref_norms:
                requested_ref_norm = query_ref_norms[0]
                matched_refs = [ref for ref in matched_refs if ref == requested_ref_norm]
                if not matched_refs:
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    return {
                        "query": query,
                        "borough_filter": None,
                        "lpa_code": None,
                        "compliance_status": "unresolved_planning_reference",
                        "abstained": True,
                        "foi_recommended": False,
                        "requested_planning_reference": query_ref_tokens[0],
                        "message": "No indexed record verifies this planning reference. No unrelated funding records were returned.",
                        "results": [],
                        "latency_ms": elapsed_ms,
                    }
            elif len(matched_refs) > 1:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                requested_refs = [ref_labels[ref] for ref in matched_refs]
                return {
                    "query": query,
                    "borough_filter": None,
                    "lpa_code": None,
                    "compliance_status": "multiple_planning_references",
                    "abstained": True,
                    "foi_recommended": False,
                    "ambiguous_planning_references": requested_refs,
                    "message": "This question names more than one planning reference. Search each reference separately so contributions are not assigned to the wrong development.",
                    "results": [],
                    "latency_ms": elapsed_ms,
                }
            ambiguous_refs = sorted(
                normalized_ref
                for normalized_ref in matched_refs
                if len(ref_owners[normalized_ref]) > 1
            )
            if ambiguous_refs:
                matching_lpas = set().union(*(ref_owners[ref] for ref in ambiguous_refs))
                requested_refs = [ref_labels[ref] for ref in ambiguous_refs]
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "query": query,
                    "borough_filter": None,
                    "lpa_code": None,
                    "compliance_status": "ambiguous_planning_reference",
                    "abstained": True,
                    "foi_recommended": False,
                    "ambiguous_planning_reference": requested_refs[0],
                    "ambiguous_planning_references": requested_refs,
                    "matching_lpa_codes": sorted(matching_lpas),
                    "message": "This planning reference appears in more than one authority. Select an LPA to review each cited record without assigning the contribution automatically.",
                    "results": [],
                    "latency_ms": elapsed_ms,
                }
            if len(matched_refs) == 1:
                owned_planning_ref = ref_labels[matched_refs[0]]

        # Safe abstention if target borough is missing its 2025/26 IFS
        if lpa and lpa["compliance_status"] in ("missing_2025_26", "legacy_transition"):
            legacy = lpa["compliance_status"] == "legacy_transition"
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "query": query,
                "borough_filter": lpa["lpa_name"],
                "lpa_code": lpa_code,
                "compliance_status": lpa["compliance_status"],
                "abstained": True,
                "foi_recommended": True,
                "message": (
                    f"{lpa['lpa_name']} is in legacy transition and has no verified 2025/26 line-item data. "
                    f"No figures returned; check which current authority holds the relevant information."
                    if legacy
                    else f"The tracker has not verified a 2025/26 Infrastructure Funding Statement for "
                    f"{lpa['lpa_name']}. Publication status and figures are unknown; ask the authority for the evidence."
                ),
                "results": [],
                "latency_ms": elapsed_ms,
            }

        # Human review permits only rows recorded in the independently audited release table.
        quarantine_streams: list[str] = []
        withheld_by_lpa: dict[str, list[str]] = {}
        audited_by_lpa: dict[str, set[str]] = {}
        if lpa:
            try:
                raw_streams = json.loads(lpa.get("quarantined_funding_streams_json") or "[]")
                quarantine_streams = raw_streams if isinstance(raw_streams, list) and all(isinstance(item, str) and item for item in raw_streams) else []
            except (TypeError, json.JSONDecodeError):
                quarantine_streams = []
            if int(lpa.get("needs_human_review") or 0) == 1:
                code = str(lpa["lpa_code"])
                audited_by_lpa[code] = self.audited_pot_ids(code)
        else:
            quarantine_column = "quarantined_funding_streams_json" if self._has_quarantine_column else "'[]' AS quarantined_funding_streams_json"
            for row in self.conn.execute(f"SELECT lpa_code, needs_human_review, {quarantine_column} FROM lpas"):
                if int(row["needs_human_review"] or 0) != 1:
                    continue
                try:
                    streams = json.loads(row["quarantined_funding_streams_json"] or "[]")
                except (TypeError, json.JSONDecodeError):
                    streams = []
                audited = self.audited_pot_ids(row["lpa_code"])
                if audited and isinstance(streams, list) and streams and all(isinstance(item, str) and item for item in streams) and "ALL_FUNDING_STREAMS" not in streams:
                    audited_by_lpa[row["lpa_code"]] = audited
                    withheld_by_lpa[row["lpa_code"]] = streams
                else:
                    withheld_by_lpa[row["lpa_code"]] = ["ALL_FUNDING_STREAMS"]
        if lpa and int(lpa.get("needs_human_review") or 0) == 1 and (
            not audited_by_lpa.get(str(lpa["lpa_code"])) or not quarantine_streams or "ALL_FUNDING_STREAMS" in quarantine_streams
        ):
            flags = self._extract_reconciliation_flags(lpa)
            flag_note = "; ".join(flags[:3]) if flags else "Statutory arithmetic/reconciliation discrepancy flagged for human review."
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "query": query,
                "borough_filter": lpa["lpa_name"],
                "lpa_code": lpa_code,
                "compliance_status": lpa["compliance_status"],
                "abstained": True,
                "quarantined": True,
                "foi_recommended": True,
                "reconciliation_flags": flags,
                "message": (
                    f"{lpa['lpa_name']}'s 2025/26 Infrastructure Funding Statement is currently quarantined pending human "
                    f"audit reconciliation and excluded from search results to prevent surfacing unverified figures. "
                    f"Reconciliation flags: {flag_note}"
                ),
                "results": [],
                "latency_ms": elapsed_ms,
            }

        if lpa and funding_stream and funding_stream in quarantine_streams:
            flags = self._extract_reconciliation_flags(lpa)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "query": query,
                "borough_filter": lpa["lpa_name"],
                "lpa_code": lpa_code,
                "compliance_status": lpa["compliance_status"],
                "abstained": True,
                "quarantined": True,
                "withheld_funding_streams": quarantine_streams,
                "foi_recommended": True,
                "reconciliation_flags": flags,
                "message": f"{lpa['lpa_name']} {funding_stream} data is withheld pending audit reconciliation.",
                "results": [],
                "latency_ms": elapsed_ms,
            }

        # Build hard SQL filter clauses (guarantees 100% borough isolation)
        clauses: list[str] = []
        params: list[Any] = []
        if lpa_code:
            clauses.append("lpa_code = ?")
            params.append(lpa_code)
            if quarantine_streams:
                clauses.append("funding_stream NOT IN (" + ",".join("?" for _ in quarantine_streams) + ")")
                params.extend(quarantine_streams)
        else:
            clauses.append(
                "lpa_code NOT IN (SELECT lpa_code FROM lpas "
                "WHERE compliance_status IN ('missing_2025_26', 'legacy_transition'))"
            )
            globally_quarantined = [code for code, streams in withheld_by_lpa.items() if "ALL_FUNDING_STREAMS" in streams]
            if globally_quarantined:
                clauses.append("lpa_code NOT IN (" + ",".join("?" for _ in globally_quarantined) + ")")
                params.extend(globally_quarantined)
            for code, streams in withheld_by_lpa.items():
                scoped_streams = [stream for stream in streams if stream != "ALL_FUNDING_STREAMS"]
                if scoped_streams:
                    clauses.append(
                        "(lpa_code != ? OR funding_stream NOT IN ("
                        + ",".join("?" for _ in scoped_streams)
                        + "))"
                    )
                    params.extend([code, *scoped_streams])
        for code, audited_ids in audited_by_lpa.items():
            placeholders = ",".join("?" for _ in audited_ids)
            clauses.append(f"(lpa_code != ? OR pot_id IN ({placeholders}))")
            params.extend([code, *sorted(audited_ids)])
        if funding_stream:
            clauses.append("funding_stream = ?")
            params.append(funding_stream)
        if category:
            clauses.append("category = ?")
            params.append(category)
        unspent_request = apply_inferred_status and bool(UNSPENT_QUERY_RE.search(query))
        if unspent_request:
            if re.search(r"\bunallocated\b", query, re.IGNORECASE):
                clauses.append("status = 'unallocated'")
            else:
                clauses.append("status IN ('unallocated', 'allocated_unspent')")
        if status:
            clauses.append("status = ?")
            params.append(status)
        elif not unspent_request:
            # Unverified flows and gross allocations are searchable only when
            # the caller explicitly requests that review queue. Reported
            # allocations also require explicit discovery wording.
            clauses.append("status != 'unverified'")
            if not REPORTED_ALLOCATION_QUERY_RE.search(query):
                clauses.append("status != 'allocation_reported'")
        if max_hotspot_dist_m is not None:
            clauses.append("nearest_hotspot_dist_m IS NOT NULL AND nearest_hotspot_dist_m <= ?")
            params.append(max_hotspot_dist_m)
        if owned_planning_ref:
            clauses.append("planning_ref = ?")
            params.append(owned_planning_ref)

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        candidates = [
            dict(r)
            for r in self.conn.execute(f"SELECT * FROM pots {where_sql}", params).fetchall()
        ]

        if not candidates:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            response: dict[str, Any] = {
                "query": query,
                "borough_filter": lpa["lpa_name"] if lpa else None,
                "lpa_code": lpa_code,
                "compliance_status": lpa["compliance_status"] if lpa else "multi_borough",
                "abstained": False,
                "foi_recommended": False,
                "results": [],
                "deadline_coverage": _deadline_coverage([], dt.date.today()),
                "latency_ms": elapsed_ms,
            }
            if withheld_by_lpa:
                response["quarantined"] = True
                response["withheld_funding_streams_by_lpa"] = withheld_by_lpa
                response["message"] = "Results omit funding streams withheld by authority-level audit; authorities under whole-record review are excluded."
            elif quarantine_streams:
                response["quarantined"] = True
                response["withheld_funding_streams"] = quarantine_streams
                response["message"] = (
                    f"{lpa['lpa_name'] if lpa else 'This LPA'} results exclude these funding streams pending audit reconciliation: "
                    + ", ".join(quarantine_streams)
                )
            return response

        cand_by_id = {c["pot_id"]: c for c in candidates}

        # 1. Lexical BM25 rank via SQLite FTS5
        exp_tokens = expand_query_tokens(query)
        bm25_ranks: dict[str, int] = {}
        if exp_tokens:
            fts_query = " OR ".join(f'"{t}"' for t in dict.fromkeys(exp_tokens))
            fts_sql = "SELECT pot_id, bm25(pots_fts) AS score FROM pots_fts WHERE pots_fts MATCH ?"
            fts_params: list[Any] = [fts_query]
            if lpa_code:
                fts_sql += " AND lpa_code = ?"
                fts_params.append(lpa_code)
            fts_sql += " ORDER BY score ASC LIMIT 50"
            try:
                fts_rows = self.conn.execute(fts_sql, fts_params).fetchall()
                rank = 1
                for r in fts_rows:
                    if r["pot_id"] in cand_by_id:
                        bm25_ranks[r["pot_id"]] = rank
                        rank += 1
            except sqlite3.OperationalError:
                pass

        # 2. Semantic TF-IDF cosine similarity rank
        q_tf = Counter(exp_tokens)
        q_vec = {t: (cnt / max(len(exp_tokens), 1)) * self.idf.get(t, 1.0) for t, cnt in q_tf.items()}
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        q_vec = {t: v / q_norm for t, v in q_vec.items()}

        sem_scores: list[tuple[str, float]] = []
        for pid, c in cand_by_id.items():
            d_vec = json.loads(c["tfidf_vec_json"])
            dot = sum(q_vec[t] * d_vec.get(t, 0.0) for t in q_vec)
            sem_scores.append((pid, dot))
        sem_scores.sort(key=lambda x: x[1], reverse=True)
        sem_ranks = {pid: idx + 1 for idx, (pid, sc) in enumerate(sem_scores) if sc > 0}

        # 3. Reciprocal Rank Fusion (RRF, k=60) + domain-aware urgency/hotspot boost
        q_low = query.lower()
        wants_urgent = any(w in q_low for w in ("clawback", "expir", "deadline", "urgent", "2027", "2028"))
        wants_hotspot = any(w in q_low for w in ("hotspot", "dangerous", "junction", "collision", "crash", "ksi"))

        fused: list[tuple[float, dict[str, Any]]] = []
        today = dt.date.today()
        k = 60.0
        for pid, c in cand_by_id.items():
            rrf = 0.0
            if pid in bm25_ranks:
                rrf += 1.0 / (k + bm25_ranks[pid])
            if pid in sem_ranks:
                rrf += 1.0 / (k + sem_ranks[pid])

            # Small tie-breaking boosts for unspent cash, approaching clawback, and hotspot proximity
            if c["status"] in ("unallocated", "allocated_unspent"):
                rrf += 0.0025
            expiry = _expiry_date(c["clawback_expiry_date"])
            if wants_urgent and expiry is not None and today <= expiry <= _window_end(today, 24):
                rrf += 0.010
            if wants_hotspot and c["nearest_hotspot_dist_m"] is not None and c["nearest_hotspot_dist_m"] <= 1000:
                rrf += 0.010

            if rrf > 0 or not exp_tokens:
                fused.append((rrf, c))

        # Coverage is measured over the full ranked scope, before the deadline
        # window and result limit. Unknown and expired dates never count as
        # upcoming deadlines, and stored index-age month offsets are not used.
        deadline_coverage = _deadline_coverage([row for _, row in fused], today)
        if max_clawback_months is not None:
            end = _window_end(today, max_clawback_months)
            fused = [(score, row) for score, row in fused
                     if (expiry := _expiry_date(row["clawback_expiry_date"])) is not None
                     and today <= expiry <= end]
        fused.sort(key=lambda x: (x[0], x[1]["amount_gbp"]), reverse=True)

        results = []
        for score, c in fused[:top_k]:
            results.append(
                {
                    "pot_id": c["pot_id"],
                    "score": round(score, 5),
                    "lpa_code": c["lpa_code"],
                    "lpa_name": c["lpa_name"],
                    "reporting_year": c.get("reporting_year"),
                    "funding_stream": c["funding_stream"],
                    "category": c["category"],
                    "status": c["status"],
                    "amount_gbp": c["amount_gbp"],
                    "planning_ref": c["planning_ref"],
                    "site_address": c["site_address"],
                    "postcode": c["postcode"],
                    "ward": c["ward"],
                    "clawback_expiry_date": c["clawback_expiry_date"],
                    "clawback_months_left": months_until(c["clawback_expiry_date"], today),
                    "clawback_state": _deadline_state(c["clawback_expiry_date"], today),
                    "nearest_hotspot": (
                        {
                            "id": c["nearest_hotspot_id"],
                            "name": c["nearest_hotspot_name"],
                            "distance_m": c["nearest_hotspot_dist_m"],
                        }
                        if c["nearest_hotspot_id"]
                        else None
                    ),
                    "description": c["description"],
                    "citation": {
                        "source_url": c["source_url"],
                        "page_number": c["page_number"],
                        "table_ref": c["table_ref"],
                        "verbatim_row_label": c["verbatim_row_label"],
                    },
                }
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        response = {
            "query": query,
            "borough_filter": lpa["lpa_name"] if lpa else None,
            "lpa_code": lpa_code,
            "compliance_status": lpa["compliance_status"] if lpa else "multi_borough",
            "abstained": False,
            "foi_recommended": False,
            "results": results,
            "deadline_coverage": deadline_coverage,
            "latency_ms": elapsed_ms,
        }
        if quarantine_streams:
            response["quarantined"] = True
            response["withheld_funding_streams"] = quarantine_streams
            response["message"] = (
                f"{lpa['lpa_name'] if lpa else 'Some LPAs'} has withheld funding streams pending audit reconciliation: "
                + ", ".join(quarantine_streams)
            )
        if withheld_by_lpa:
            response["quarantined"] = True
            response["withheld_funding_streams_by_lpa"] = withheld_by_lpa
            response["message"] = "Results omit funding streams withheld by authority-level audit; authorities under whole-record review are excluded."
        return response


def main() -> int:
    parser = argparse.ArgumentParser(description="LCC Borough Hybrid Search Engine CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="Build SQLite hybrid FTS5 + semantic index")
    p_build.add_argument("--parsed-dir", required=True, type=Path)
    p_build.add_argument("--lpas", required=True, type=Path)
    p_build.add_argument("--hotspots", required=True, type=Path)
    p_build.add_argument("--db", required=True, type=Path)
    p_build.add_argument("--lease", type=Path, default=None, help=argparse.SUPPRESS)

    p_query = sub.add_parser("query", help="Run an intelligent borough search query")
    p_query.add_argument("--db", required=True, type=Path)
    p_query.add_argument("--q", required=True, type=str)
    p_query.add_argument("--borough", default=None, type=str)
    p_query.add_argument("--stream", default=None, type=str)
    p_query.add_argument("--top-k", default=5, type=int)

    args = parser.parse_args()
    if args.cmd == "build":
        if args.lease:
            from daily_sync import _exclusive_refresh_lock
            with _exclusive_refresh_lock(args.lease):
                summary = build_index(args.parsed_dir, args.lpas, args.hotspots, args.db)
        else:
            summary = build_index(args.parsed_dir, args.lpas, args.hotspots, args.db)
        print(json.dumps(summary, indent=2))
        return 0
    if args.cmd == "query":
        eng = LCCRetrievalEngine(args.db)
        try:
            out = eng.search(args.q, borough=args.borough, funding_stream=args.stream, top_k=args.top_k)
            print(json.dumps(out, indent=2))
        finally:
            eng.close()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
