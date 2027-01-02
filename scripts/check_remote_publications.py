#!/usr/bin/env python3
"""Check seeded council IFS URLs and emit a Markdown report for updates and errors."""

from __future__ import annotations

import argparse
import html
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

try:
    from .daily_sync import check_remote_headers
except ImportError:
    from daily_sync import check_remote_headers

ALERT_MARKER = "<!-- ifs-remote-publication-alert -->"
ALERT_EVENTS = frozenset({"document_discovered", "document_updated"})


def _cell(value: Any) -> str:
    raw = str(value or "—").replace("\r", " ").replace("\n", " ").replace("`", "")
    escaped = html.escape(raw, quote=True)
    for src, dst in (("|", "\\|"), ("[", "&#91;"), ("]", "&#93;"), ("(", "&#40;"), (")", "&#41;"), ("@", "&#64;")):
        escaped = escaped.replace(src, dst)
    return escaped.strip() or "—"


def format_alert_markdown(alerts: list[dict[str, Any]], errors: list[dict[str, Any]]) -> str:
    lines = [ALERT_MARKER]
    if alerts:
        lines += [
            "Detected new or updated London 2025/26 IFS publication metadata via HTTP `HEAD` check.",
            "",
            "> **Audit rule:** Do not auto-ingest unreviewed files. Download, verify SHA-256 provenance, "
            "and update `parsed/*.json` via a reviewed PR.",
            "",
            "| LPA | Name | Event | URL | ETag | Last-Modified |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for ev in alerts:
            row = [ev.get(k) for k in ("lpa_code", "lpa_name", "event", "url", "etag", "last_modified")]
            lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
        lines.append("")
    if errors:
        lines += [
            "### Failed HEAD checks",
            "",
            "| LPA | Name | URL | Error |",
            "| --- | --- | --- | --- |",
        ]
        for ev in errors:
            row = [ev.get(k) for k in ("lpa_code", "lpa_name", "url", "error")]
            lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def run_check(lpas_csv: Path, manifest_path: Path, out_path: Path | None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_manifest = Path(tmp_dir) / "manifest.json"
        if manifest_path.exists():
            shutil.copy2(manifest_path, tmp_manifest)
        events = check_remote_headers(lpas_csv, tmp_manifest)

    alerts = [ev for ev in events if ev.get("event") in ALERT_EVENTS]
    errors = [ev for ev in events if ev.get("event") == "head_check_error"]
    if out_path is not None and (alerts or errors):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(format_alert_markdown(alerts, errors), encoding="utf-8")
    elif out_path is not None and out_path.exists():
        out_path.unlink()

    failed_urls = [str(ev.get("url") or "") for ev in errors if ev.get("url")]
    return {"alerts": len(alerts), "errors": len(errors), "failed_urls": failed_urls, "checked_events": len(events)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Check council IFS URLs for new/updated publications.")
    parser.add_argument("--lpas", default="config/london_lpas.csv", type=Path)
    parser.add_argument("--manifest", default="raw/manifest.json", type=Path)
    parser.add_argument("--out", default=None, type=Path)
    args = parser.parse_args()
    summary = run_check(args.lpas, args.manifest, args.out)
    print(json.dumps(summary))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
