#!/usr/bin/env python3
"""Check seeded council IFS URLs and emit a Markdown alert for new/updated publications."""

from __future__ import annotations

import argparse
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
    text = str(value or "—").replace("\r", " ").replace("\n", " ").replace("|", "\\|").replace("`", "")
    return text.strip() or "—"


def format_alert_markdown(events: list[dict[str, Any]]) -> str:
    lines = [
        ALERT_MARKER,
        "Detected new or updated London 2025/26 IFS publication metadata via HTTP `HEAD` check.",
        "",
        "> **Audit rule:** Do not auto-ingest unreviewed files. Download, verify SHA-256 provenance, "
        "and update `parsed/*.json` via a reviewed PR.",
        "",
        "| LPA | Name | Event | URL | ETag | Last-Modified |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for ev in events:
        lines.append(
            "| "
            + " | ".join(
                [
                    _cell(ev.get("lpa_code")),
                    _cell(ev.get("lpa_name")),
                    _cell(ev.get("event")),
                    _cell(ev.get("url")),
                    _cell(ev.get("etag")),
                    _cell(ev.get("last_modified")),
                ]
            )
            + " |"
        )
    return "\n".join(lines) + "\n"


def run_check(lpas_csv: Path, manifest_path: Path, out_path: Path | None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_manifest = Path(tmp_dir) / "manifest.json"
        if manifest_path.exists():
            shutil.copy2(manifest_path, tmp_manifest)
        events = check_remote_headers(lpas_csv, tmp_manifest)

    alerts = [ev for ev in events if ev.get("event") in ALERT_EVENTS]
    errors = [ev for ev in events if ev.get("event") == "head_check_error"]
    if out_path is not None and alerts:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(format_alert_markdown(alerts), encoding="utf-8")
    elif out_path is not None and out_path.exists():
        out_path.unlink()

    return {"alerts": len(alerts), "errors": len(errors), "checked_events": len(events)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Check council IFS URLs for new/updated publications.")
    parser.add_argument("--lpas", default="config/london_lpas.csv", type=Path)
    parser.add_argument("--manifest", default="raw/manifest.json", type=Path)
    parser.add_argument("--out", default=None, type=Path)
    args = parser.parse_args()
    summary = run_check(args.lpas, args.manifest, args.out)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
