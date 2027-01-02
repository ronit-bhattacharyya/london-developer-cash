#!/usr/bin/env python3
"""Hydrate pinned publication sources from the read-only GCS source bucket."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

if __package__:
    from .publication_provenance import RAW_PATH_RE
else:
    from publication_provenance import RAW_PATH_RE

PINNED_FIELDS = (
    "status",
    "bytes_written",
    "url",
    "final_url",
    "sha256",
    "local_path",
    "file_type",
    "source_page",
    "subpage_urls",
)
BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")


def _read_manifest(path: Path, description: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not read {description} as a JSON manifest.") from error
    if not isinstance(value, dict):
        raise ValueError(f"{description} must contain a JSON object.")
    return value


def _manifest_identity(entry: Any) -> tuple[Any, ...] | None:
    if not isinstance(entry, dict):
        return None
    return tuple(entry.get(field) for field in PINNED_FIELDS)


def _inside_raw_dir(raw_dir: Path, target: Path) -> bool:
    root = raw_dir.resolve()
    parent = target.parent.resolve()
    try:
        parent.relative_to(root)
    except ValueError:
        return False
    return True


def sync_publication_sources_from_gcs(raw_dir: Path, bucket: str) -> tuple[int, int, int]:
    """Copy only bucket objects matching the repository's pinned source manifest.

    Return counts for copied files, already-valid files, and bucket entries that
    differ from the repository manifest. A differing bucket entry is left for
    the regular source fetcher to retrieve from its pinned council URL.
    """
    if not BUCKET_NAME_RE.fullmatch(bucket):
        raise ValueError("GCS bucket must be a plain bucket name without a URI or path.")
    manifest_path = raw_dir / "manifest.json"
    repository_manifest = _read_manifest(manifest_path, "repository source")
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        raise RuntimeError("The gcloud CLI is required to fetch publication sources from GCS.")
    remote_result = subprocess.run(
        [gcloud, "storage", "cat", f"gs://{bucket}/manifest.json"],
        check=True,
        capture_output=True,
    )
    try:
        bucket_manifest = json.loads(remote_result.stdout)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("The GCS source manifest is not valid JSON.") from error
    if not isinstance(bucket_manifest, dict):
        raise ValueError("The GCS source manifest must contain a JSON object.")

    copied = 0
    already_valid = 0
    skipped_mismatch = 0
    for code, pinned_entry in sorted(repository_manifest.items()):
        if not isinstance(pinned_entry, dict) or pinned_entry.get("status") not in (
            "downloaded",
            "downloaded_manual",
        ):
            continue
        if _manifest_identity(pinned_entry) != _manifest_identity(bucket_manifest.get(code)):
            skipped_mismatch += 1
            continue

        local_path = pinned_entry.get("local_path")
        if (
            not isinstance(local_path, str)
            or not RAW_PATH_RE.fullmatch(local_path)
            or not local_path.startswith(f"raw/{code}/")
        ):
            raise ValueError(f"{code}: repository source manifest has an unsafe local_path.")
        digest = pinned_entry.get("sha256")
        expected_size = pinned_entry.get("bytes_written")
        if (
            not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
            or not isinstance(expected_size, int)
            or expected_size <= 0
        ):
            raise ValueError(f"{code}: repository source manifest has invalid checksum metadata.")

        relative_path = Path(*local_path.split("/")[1:])
        target = raw_dir / relative_path
        if target.is_symlink() or not _inside_raw_dir(raw_dir, target):
            raise ValueError(f"{code}: GCS source path escapes the raw directory or is a symlink.")
        if target.is_file():
            source_bytes = target.read_bytes()
            if len(source_bytes) == expected_size and hashlib.sha256(source_bytes).hexdigest() == digest.lower():
                already_valid += 1
                continue

        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or not _inside_raw_dir(raw_dir, target):
            raise ValueError(f"{code}: GCS source destination changed outside the raw directory.")
        object_name = local_path.removeprefix("raw/")
        subprocess.run(
            [gcloud, "storage", "cp", f"gs://{bucket}/{object_name}", str(target)],
            check=True,
        )
        source_bytes = target.read_bytes()
        if len(source_bytes) != expected_size or hashlib.sha256(source_bytes).hexdigest() != digest.lower():
            raise ValueError(f"{code}: GCS object did not match the repository-pinned source checksum.")
        copied += 1

    return copied, already_valid, skipped_mismatch


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, default=Path("raw"))
    parser.add_argument("--bucket", required=True)
    args = parser.parse_args()
    copied, already_valid, skipped_mismatch = sync_publication_sources_from_gcs(args.raw_dir, args.bucket)
    print(
        "GCS publication sources: "
        f"copied={copied}, already_valid={already_valid}, manifest_mismatch_skipped={skipped_mismatch}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
