"""Unit tests for the Cloud Run OpenAI adversarial PR review agent."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json as jsonlib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from review_agent import app as review_app

SECRET = "test-hmac-secret-123"
REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_SHA = "b" * 40
HEAD_SHA = "a" * 40
CLEAN_ANALYSIS = jsonlib.dumps({"findings": []})


def _git_modified(path: str, old_line: str = "old", new_line: str = "new") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,1 +1,1 @@\n"
        f"-{old_line}\n"
        f"+{new_line}\n"
    )


def _git_added(path: str, line: str = "fixture change") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"new file mode 100644\n"
        f"index 0000000..1111111\n"
        f"--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1 @@\n"
        f"+{line}\n"
    )


def _git_deleted(path: str, line: str = "removed") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"deleted file mode 100644\n"
        f"index 1111111..0000000\n"
        f"--- a/{path}\n"
        f"+++ /dev/null\n"
        f"@@ -1,1 +0,0 @@\n"
        f"-{line}\n"
    )


def _git_rename_only(old_path: str, new_path: str) -> str:
    return (
        f"diff --git a/{old_path} b/{new_path}\n"
        f"similarity index 100%\n"
        f"rename from {old_path}\n"
        f"rename to {new_path}\n"
    )


def _git_mode_only(path: str, old_mode: str = "100644", new_mode: str = "100755") -> str:
    return f"diff --git a/{path} b/{path}\nold mode {old_mode}\nnew mode {new_mode}\n"


def _responses_envelope(text: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "completed",
        "incomplete_details": None,
        "error": None,
        "output_text": text,
        "output": [
            {"type": "reasoning", "status": "completed"},
            {"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text}]},
        ],
        "usage": {"input_tokens": 100, "output_tokens": 25},
    }
    payload.update(extra)
    return payload


SAMPLE_PAYLOAD: dict[str, Any] = {
    "repo": "ronit-bhattacharyya/london-ifs-tracker",
    "pr_number": 42,
    "pr_title": "Update Southwark S106 pot",
    "pr_body": "Verify Mandela Way row.",
    "base_sha": BASE_SHA,
    "head_sha": HEAD_SHA,
    "changed_files": ["parsed/E09000028.json"],
    "diff": _git_modified("parsed/E09000028.json", '"amount_gbp": 249800', '"amount_gbp": 249900'),
    "diff_truncated": False,
    "sandbox_checks": [
        {"name": "lint-typecheck-test", "exit_code": 0, "output_tail": "passed"},
        {"name": "docker-build", "exit_code": 0, "output_tail": "ok"},
        {"name": "stage2-validate-index-and-eval", "exit_code": 0, "output_tail": "7/7"},
    ],
}


def _sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _finding(severity: str, path: str = "parsed/E09000028.json") -> dict[str, str]:
    return {"severity": severity, "path": path, "title": "Fixture finding", "evidence": "Changed value", "reason": "The source cannot be verified."}


def _mock_openai(monkeypatch: pytest.MonkeyPatch, status_code: int, body: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            calls.append({"url": url, "json": json, "timeout": kwargs.get("timeout")})
            return httpx.Response(status_code, json=body)

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _FakeAsyncClient)
    return calls


@pytest.mark.parametrize(
    ("patch", "expected_paths"),
    [
        (_git_modified("parsed/a.json") + "\\ No newline at end of file\n", {"parsed/a.json"}),
        (_git_modified("parsed/a.json", "a\u2028b", "c\u2028d"), {"parsed/a.json"}),
        (_git_added("docs/new.md"), {"docs/new.md"}),
        (_git_deleted("docs/old.md"), {"docs/old.md"}),
        (_git_rename_only("docs/old.md", "docs/new.md"), {"docs/old.md", "docs/new.md"}),
        (_git_mode_only("scripts/run.sh"), {"scripts/run.sh"}),
        (
            'diff --git "a/folder/name\\040with\\040spaces.txt" "b/folder/name\\040with\\040spaces.txt"\n'
            'new file mode 100644\n--- /dev/null\n+++ "b/folder/name\\040with\\040spaces.txt"\t\n@@ -0,0 +1 @@\n+new\n',
            {"folder/name with spaces.txt"},
        ),
        (
            "diff --git a/folder/name with spaces.txt b/folder/name with spaces.txt\n"
            "new file mode 100644\n--- /dev/null\n+++ b/folder/name with spaces.txt\t\n@@ -0,0 +1 @@\n+new\n",
            {"folder/name with spaces.txt"},
        ),
    ],
)
def test_validate_diff_accepts_real_git_formats(patch: str, expected_paths: set[str]) -> None:
    paths, err = review_app._validate_diff(patch, expected_paths)
    assert err is None
    assert paths == expected_paths


@pytest.mark.parametrize(
    ("patch", "expected_paths"),
    [
        ("diff --git a/a.txt b/a.txt\n@@ -0,0 +1 @@\n+missing file headers\n", {"a.txt"}),
        ("diff --git a/a.txt b/a.txt\n--- a/other.txt\n+++ b/a.txt\n@@ -1,1 +1,1 @@\n-old\n+new\n", {"a.txt"}),
        ("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1,1 +1,1 @@\n-old\n+new\njunk line\n", {"a.txt"}),
        ("diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n", {"img.png"}),
        ("diff --git a/img.png b/img.png\nGIT binary patch\nliteral 0\n", {"img.png"}),
        ("diff --git a/a.txt b/a.txt\n", {"a.txt"}),
        ("diff --git a/a.txt b/a.txt\nunknown header foo\n", {"a.txt"}),
        (_git_rename_only("a.txt", "b.txt") + "index 1111111..2222222 100644\n", {"a.txt", "b.txt"}),
        ("diff --git a/a.txt b/b.txt\nsimilarity index 90%\nrename from a.txt\nrename to b.txt\n", {"a.txt", "b.txt"}),
        (_git_mode_only("a.sh") + "index 1111111..2222222\n", {"a.sh"}),
        ('diff --git "a/bad\\400.txt" "b/bad\\400.txt"\nnew file mode 100644\n--- /dev/null\n+++ "b/bad\\400.txt"\n@@ -0,0 +1 @@\n+x\n', {"bad.txt"}),
        ("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1," + "9" * 20 + " +1,1 @@\n-old\n+new\n", {"a.txt"}),
        (_git_modified("a/b.txt"), {"a/b.txt", "a\\b.txt"}),
    ],
)
def test_validate_diff_rejects_malformed_or_binary_patches(patch: str, expected_paths: set[str]) -> None:
    paths, err = review_app._validate_diff(patch, expected_paths)
    assert paths is None or paths != expected_paths or err is not None


def test_health_unconfigured_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", review_app.PLACEHOLDER_KEY)
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    resp = TestClient(review_app.app).get("/health")
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("cache-control") == "no-store"
    data = resp.json()
    assert data["model"] == "gpt-6.2-sol"
    assert data["reasoning_effort"] == "medium"
    assert data["tiered_review_enabled"] is True
    assert data["fast_model"] == "gpt-6-luna"
    assert data["escalation_model"] == "gpt-6.2-sol"
    assert data["verdict_policy"] == "block_on_findings_or_incomplete_evidence"
    assert data["never_commits_fixes"] is True
    assert data["required_checks"] == list(review_app.REQUIRED_CHECKS)
    assert data["openai_key_configured"] is False
    assert data["raw_mount_required"] is False

    # RAW_REQUIRE_MOUNT=true fails closed with HTTP 503 when RAW_DIR is missing
    monkeypatch.setenv("RAW_REQUIRE_MOUNT", "true")
    monkeypatch.delenv("RAW_DIR", raising=False)
    resp_unmounted = TestClient(review_app.app).get("/health")
    assert resp_unmounted.status_code == 503
    assert resp_unmounted.json()["status"] == "degraded"
    assert resp_unmounted.json()["raw_mount_required"] is True


def test_review_rejects_missing_and_invalid_hmac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    client = TestClient(review_app.app)
    raw = jsonlib.dumps(SAMPLE_PAYLOAD).encode("utf-8")
    assert client.post("/review", content=raw, headers={"Content-Type": "application/json"}).status_code == 401
    assert client.post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": "sha256=deadbeef"}).status_code == 401


def test_review_returns_503_when_key_is_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", review_app.PLACEHOLDER_KEY)
    raw = jsonlib.dumps(SAMPLE_PAYLOAD).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp.status_code == 503


@pytest.mark.parametrize(
    ("overrides", "max_diff", "expected_note"),
    [
        ({"diff_truncated": True}, 500, "incomplete"),
        ({"diff": "x" * 200}, 120, "incomplete"),
        ({"sandbox_checks": []}, 500, "Missing required checks"),
        ({"diff": "diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n", "changed_files": ["img.png"]}, 500, "binary"),
    ],
)
def test_prechecks_short_circuit_before_openai(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
    max_diff: int,
    expected_note: str,
) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    monkeypatch.setenv("MAX_DIFF_CHARS", str(max_diff))
    calls = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    raw = jsonlib.dumps({**SAMPLE_PAYLOAD, **overrides}).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp.status_code == 200
    data = resp.json()
    assert calls == []
    assert data["verdict"] == "DO_NOT_MERGE"
    assert data["review_event"] == "REQUEST_CHANGES"
    assert data["blocking"] is True
    assert any(expected_note in n for n in data["guardrail_notes"])
    assert "Blocking decision: policy or verification guardrails failed" in data["markdown"]
    assert "No material blockers were identified" not in data["markdown"]


def test_review_calls_openai_with_strict_schema_on_valid_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    calls = _mock_openai(monkeypatch, 200, _responses_envelope(jsonlib.dumps({"findings": [_finding("P1")]})))
    raw = jsonlib.dumps(SAMPLE_PAYLOAD).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp.status_code == 200
    data = resp.json()
    assert len(calls) == 1
    assert calls[0]["url"] == review_app.OPENAI_RESPONSES_URL
    assert calls[0]["json"]["model"] == "gpt-6.2-sol"
    assert calls[0]["json"]["store"] is False
    assert calls[0]["json"]["reasoning"] == {"effort": "medium"}
    assert calls[0]["timeout"] is not None and 1.0 <= calls[0]["timeout"] <= 100.0
    assert calls[0]["json"]["text"]["format"]["strict"] is True
    assert calls[0]["json"]["text"]["format"]["schema"] == review_app.REVIEW_OUTPUT_SCHEMA
    assert data["review_event"] == "REQUEST_CHANGES"
    assert data["blocking"] is True
    assert "model reported P0/P1 findings" in data["markdown"]


@pytest.mark.parametrize(
    ("status_code", "payload_body"),
    [
        (200, _responses_envelope(CLEAN_ANALYSIS, status="incomplete")),
        (200, _responses_envelope(CLEAN_ANALYSIS, incomplete_details={"reason": "max_output_tokens"})),
        (200, _responses_envelope(CLEAN_ANALYSIS, incomplete_details={})),
        (200, _responses_envelope(CLEAN_ANALYSIS, error={"code": "boom"})),
        (200, {"status": "completed", "incomplete_details": None, "output_text": CLEAN_ANALYSIS}),
        (200, {"status": "completed", "incomplete_details": None, "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "refusal", "refusal": "nope"}]}]}),
        (200, {"status": "completed", "incomplete_details": None, "output": [{"type": "message", "role": "assistant", "status": "in_progress", "content": [{"type": "output_text", "text": CLEAN_ANALYSIS}]}]}),
        (200, {"status": "completed", "incomplete_details": None, "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": CLEAN_ANALYSIS}, {"type": "output_text", "text": CLEAN_ANALYSIS}]}]}),
        (200, _responses_envelope(CLEAN_ANALYSIS, output_text=jsonlib.dumps({"findings": [_finding("P1")]}))),
        (200, _responses_envelope("{}")),
        (200, _responses_envelope('{"findings":[],"extra":"rejected"}')),
        (200, _responses_envelope(jsonlib.dumps({"findings": [{**_finding("P1"), "unexpected": True}]}))),
        (500, {"error": {"type": "server_error", "message": "secret-upstream-detail"}}),
    ],
)
def test_review_rejects_invalid_or_incomplete_openai_response(monkeypatch: pytest.MonkeyPatch, status_code: int, payload_body: dict[str, Any]) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    _mock_openai(monkeypatch, status_code, payload_body)
    raw = jsonlib.dumps(SAMPLE_PAYLOAD).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp.status_code == 502
    assert "secret-upstream-detail" not in resp.text


@pytest.mark.parametrize(
    ("findings", "changed_files", "diff", "blocked", "expect_protected_note"),
    [
        ([], ["parsed/E09000028.json"], _git_added("parsed/E09000028.json", '"source_url": "https://www.southwark.gov.uk/ifs", "page_number": 1'), False, False),
        ([_finding("P2")], ["parsed/E09000028.json"], _git_added("parsed/E09000028.json", '"source_url": "https://www.southwark.gov.uk/ifs", "page_number": 1'), False, False),
        ([_finding("P0")], ["parsed/E09000028.json"], _git_added("parsed/E09000028.json", '"source_url": "https://www.southwark.gov.uk/ifs", "page_number": 1'), True, False),
        ([_finding("P1")], ["parsed/E09000028.json"], _git_added("parsed/E09000028.json", '"source_url": "https://www.southwark.gov.uk/ifs", "page_number": 1'), True, False),
        ([], ["review_agent/app.py"], _git_modified("review_agent/app.py"), True, True),
        ([], ["docs/moved.json", "eval/golden_queries.json"], _git_rename_only("eval/golden_queries.json", "docs/moved.json"), True, True),
        ([], ["scripts/run.sh"], _git_mode_only("scripts/run.sh"), False, False),
        ([_finding("P1", "review_agent/app.py")], ["review_agent/app.py"], _git_modified("review_agent/app.py"), True, True),
    ],
)
def test_structured_review_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    findings: list[dict[str, str]],
    changed_files: list[str],
    diff: str,
    blocked: bool,
    expect_protected_note: bool,
) -> None:
    from review_agent import raw_reader

    raw_reader.clear_cache()
    raw_root = tmp_path / "raw"
    (raw_root / "E09000028").mkdir(parents=True)
    src = raw_root / "E09000028" / "ifs_2025_26.html"
    src.write_text("<main><h2>Southwark</h2><p>£249,900</p></main>", encoding="utf-8")
    manifest = {
        "E09000028": {
            "lpa_name": "Southwark",
            "status": "downloaded",
            "file_type": "html",
            "local_path": "raw/E09000028/ifs_2025_26.html",
            "sha256": hashlib.sha256(src.read_bytes()).hexdigest(),
            "url": "https://www.southwark.gov.uk/ifs",
        }
    }
    monkeypatch.setenv("RAW_DIR", str(raw_root))
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    _mock_openai(monkeypatch, 200, _responses_envelope(jsonlib.dumps({"findings": findings})))
    payload = {
        **SAMPLE_PAYLOAD,
        "changed_files": changed_files,
        "diff": diff,
        "raw_manifest": manifest,
        "raw_manifest_status": "trusted_main",
    }
    raw = jsonlib.dumps(payload).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["blocking"] is blocked
    assert data["review_event"] == ("REQUEST_CHANGES" if blocked else "COMMENT")
    assert data["verdict"] == ("DO_NOT_MERGE" if blocked else "PASS_WITH_NO_BLOCKERS")
    assert any("independent human review" in n for n in data["guardrail_notes"]) is expect_protected_note


def test_parsed_data_fails_closed_when_raw_unmounted_or_manifest_fetch_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from review_agent import raw_reader

    raw_reader.clear_cache()
    monkeypatch.delenv("RAW_DIR", raising=False)
    monkeypatch.delenv("RAW_REQUIRE_MOUNT", raising=False)
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    payload = {**SAMPLE_PAYLOAD, "raw_manifest": None, "raw_manifest_status": "fetch_failed"}
    raw = jsonlib.dumps(payload).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["blocking"] is True
    assert data["review_event"] == "REQUEST_CHANGES"
    assert any("fetch trusted raw/manifest.json" in n for n in data["guardrail_notes"])

    # Geocode-only PR touching an LPA fails closed when /raw is unmounted
    geo_payload = {
        **SAMPLE_PAYLOAD,
        "changed_files": ["data/geocode_cache.json"],
        "diff": _git_modified("data/geocode_cache.json", '"nom:E09000028:old": {}', '"nom:E09000028:new": {}'),
        "raw_manifest": {"E09000028": {"status": "downloaded", "sha256": "a" * 64, "local_path": "raw/E09000028/ifs.pdf"}},
        "raw_manifest_status": "trusted_main",
    }
    raw_geo = jsonlib.dumps(geo_payload).encode("utf-8")
    resp_geo = TestClient(review_app.app).post("/review", content=raw_geo, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_geo)})
    assert resp_geo.status_code == 200
    assert resp_geo.json()["blocking"] is True

    # Parsed JSON with valid digest but NO inspected page (no upfront citation + 0 tool calls) fails closed
    raw_root = tmp_path / "raw"
    (raw_root / "E09000028").mkdir(parents=True)
    src = raw_root / "E09000028" / "ifs_2025_26.html"
    src.write_text("<main><h2>Southwark</h2><p>£249,900</p></main>", encoding="utf-8")
    manifest = {
        "E09000028": {
            "lpa_name": "Southwark",
            "status": "downloaded",
            "file_type": "html",
            "local_path": "raw/E09000028/ifs_2025_26.html",
            "sha256": hashlib.sha256(src.read_bytes()).hexdigest(),
            "url": "https://www.southwark.gov.uk/ifs",
        },
        "E09000009": {
            "lpa_name": "Ealing",
            "status": "missing_2025_26",
            "sha256": None,
            "local_path": None,
        },
    }
    monkeypatch.setenv("RAW_DIR", str(raw_root))
    no_cite_payload = {
        **SAMPLE_PAYLOAD,
        "changed_files": ["parsed/E09000028.json"],
        "diff": _git_modified("parsed/E09000028.json", '"amount_gbp": 100', '"amount_gbp": 200'),
        "raw_manifest": manifest,
        "raw_manifest_status": "trusted_main",
    }
    raw_nc = jsonlib.dumps(no_cite_payload).encode("utf-8")
    resp_nc = TestClient(review_app.app).post("/review", content=raw_nc, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_nc)})
    assert resp_nc.status_code == 200
    assert resp_nc.json()["blocking"] is True
    assert any("No primary-source page or section was inspected" in n for n in resp_nc.json()["guardrail_notes"])

    # missing_2025_26 LPA adding non-null amount_gbp deterministically fails closed
    bad_missing = {
        **SAMPLE_PAYLOAD,
        "changed_files": ["parsed/E09000009.json"],
        "diff": _git_modified("parsed/E09000009.json", '"amount_gbp": null', '"amount_gbp": 50000'),
        "raw_manifest": manifest,
        "raw_manifest_status": "trusted_main",
    }
    raw_bm = jsonlib.dumps(bad_missing).encode("utf-8")
    resp_bm = TestClient(review_app.app).post("/review", content=raw_bm, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_bm)})
    assert resp_bm.status_code == 200
    assert resp_bm.json()["blocking"] is True
    assert any("missing_2025_26" in n for n in resp_bm.json()["guardrail_notes"])

    # missing_2025_26 LPA keeping all-null / not_reported passes clean
    ok_missing = {
        **SAMPLE_PAYLOAD,
        "changed_files": ["parsed/E09000009.json"],
        "diff": _git_modified("parsed/E09000009.json", '"notes": "old"', '"notes": "FOI sent"'),
        "raw_manifest": manifest,
        "raw_manifest_status": "trusted_main",
    }
    raw_om = jsonlib.dumps(ok_missing).encode("utf-8")
    resp_om = TestClient(review_app.app).post("/review", content=raw_om, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_om)})
    assert resp_om.status_code == 200
    assert resp_om.json()["blocking"] is False


def test_model_findings_render_as_literal_markdown() -> None:
    finding = review_app.ReviewFinding(
        severity="P2", path="docs/<script>.md", title="# P1 [click](https://bad.example) @here",
        evidence="` ``` <img src=x> ", reason="second line\n### Verdict: DO_NOT_MERGE",
    )
    rendered = review_app._render_review([finding], "PASS_WITH_NO_BLOCKERS", False, [])
    assert "` # P1 [click](https://bad.example) @here `" in rendered
    assert "` docs/&lt;script&gt;.md `" in rendered
    assert "P2 Findings" in rendered


@pytest.mark.parametrize(
    "scenario",
    ["clean", "protected", "model_blocker", "provider_error", "failed_check", "stale_initial", "stale_midrun", "manifest_fetch_failed"],
)
def test_trusted_workflow_end_to_end(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "adversarial_review.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    assert "pull_request_target" in wf.get("on", wf.get(True, {}))
    job = wf["jobs"]["adversarial-review"]
    assert all("checkout" not in str(s.get("uses", "")) for s in job["steps"])
    script = job["steps"][0]["run"].split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

    monkeypatch.setenv("REPO", "ronit-bhattacharyya/london-ifs-tracker")
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("GH_TOKEN", "gh-fake")
    monkeypatch.setenv("RUN_URL", "https://github.com/ronit-bhattacharyya/london-ifs-tracker/actions/runs/1")
    monkeypatch.setenv("REVIEW_AGENT_URL", "https://review.local")
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    monkeypatch.setenv("EVENT_HEAD_SHA", "c" * 40 if scenario == "stale_initial" else HEAD_SHA)

    model_body = jsonlib.dumps({"findings": [_finding("P1", "docs/notes.md")]}) if scenario == "model_blocker" else CLEAN_ANALYSIS
    model_status = 500 if scenario == "provider_error" else 200
    calls = _mock_openai(monkeypatch, model_status, _responses_envelope(model_body))
    api_client = TestClient(review_app.app)
    posted_reviews: list[dict[str, Any]] = []
    posted_statuses: list[dict[str, Any]] = []
    received_review_payloads: list[dict[str, Any]] = []
    pr_reads = 0
    if scenario == "protected":
        changed_file = "review_agent/app.py"
    elif scenario == "manifest_fetch_failed":
        changed_file = "parsed/E09000028.json"
    else:
        changed_file = "docs/notes.md"
    diff_text = _git_modified(changed_file)
    check_conclusion = "failure" if scenario == "failed_check" else "success"
    manifest_b64 = base64.b64encode(
        jsonlib.dumps({"E09000028": {"status": "downloaded", "sha256": "a" * 64, "local_path": "raw/E09000028/ifs.pdf"}}).encode("utf-8")
    ).decode("ascii")

    class _FakeHTTPResp(io.BytesIO):
        def __enter__(self) -> _FakeHTTPResp:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    def fake_urlopen(req: urllib.request.Request, timeout: int = 30) -> _FakeHTTPResp:
        nonlocal pr_reads
        url = req.full_url
        if url == "https://review.local/review":
            sig = req.get_header("X-review-signature") or ""
            received_review_payloads.append(jsonlib.loads((req.data or b"{}").decode("utf-8")))
            resp = api_client.post("/review", content=req.data or b"", headers={"Content-Type": "application/json", "X-Review-Signature": sig})
            if resp.status_code >= 400:
                raise urllib.error.HTTPError(url, resp.status_code, "Error", {}, io.BytesIO(resp.content))  # type: ignore[arg-type]
            return _FakeHTTPResp(resp.content)
        if url.endswith("/pulls/42") and req.get_header("Accept") == "application/vnd.github.v3.diff":
            return _FakeHTTPResp(diff_text.encode("utf-8"))
        if url.endswith("/pulls/42"):
            pr_reads += 1
            cur_head = "d" * 40 if (scenario == "stale_midrun" and pr_reads >= 2) else HEAD_SHA
            return _FakeHTTPResp(jsonlib.dumps({"base": {"sha": BASE_SHA, "ref": "main"}, "head": {"sha": cur_head}, "title": "T", "body": "B", "changed_files": 1}).encode("utf-8"))
        if "/pulls/42/files?" in url:
            return _FakeHTTPResp(jsonlib.dumps([{"filename": changed_file}]).encode("utf-8"))
        if "/check-runs?" in url:
            runs = [{"name": n, "id": i + 1, "status": "completed", "conclusion": check_conclusion} for i, n in enumerate(review_app.REQUIRED_CHECKS)]
            return _FakeHTTPResp(jsonlib.dumps({"check_runs": runs}).encode("utf-8"))
        if "/contents/raw/manifest.json?ref=main" in url:
            if scenario == "manifest_fetch_failed":
                raise urllib.error.HTTPError(url, 500, "Server Error", {}, io.BytesIO(b"error"))  # type: ignore[arg-type]
            return _FakeHTTPResp(jsonlib.dumps({"encoding": "base64", "content": manifest_b64}).encode("utf-8"))
        if "/reviews" in url:
            posted_reviews.append(jsonlib.loads((req.data or b"{}").decode("utf-8")))
            return _FakeHTTPResp(b"{}")
        if "/statuses/" in url:
            posted_statuses.append(jsonlib.loads((req.data or b"{}").decode("utf-8")))
            return _FakeHTTPResp(b"{}")
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    if scenario == "clean":
        exec(compile(script, "<adversarial_review.yml>", "exec"), {"__name__": "__main__"})
        assert len(calls) == 1
        assert received_review_payloads[0]["raw_manifest_status"] == "trusted_main"
        assert "E09000028" in received_review_payloads[0]["raw_manifest"]
        assert len(posted_reviews) == 1 and posted_reviews[0]["event"] == "COMMENT"
        assert posted_statuses[-1]["state"] == "success"
    elif scenario in ("protected", "model_blocker", "failed_check", "manifest_fetch_failed"):
        with pytest.raises(SystemExit) as exc:
            exec(compile(script, "<adversarial_review.yml>", "exec"), {"__name__": "__main__"})
        assert exc.value.code == 1
        assert (len(calls) == 0) is (scenario == "failed_check")
        if scenario == "manifest_fetch_failed":
            assert received_review_payloads[0]["raw_manifest_status"] == "fetch_failed"
            assert received_review_payloads[0]["raw_manifest"] is None
        assert posted_reviews[0]["event"] == "REQUEST_CHANGES"
        assert posted_statuses[-1]["state"] == "failure"
    elif scenario == "provider_error":
        with pytest.raises(SystemExit) as exc:
            exec(compile(script, "<adversarial_review.yml>", "exec"), {"__name__": "__main__"})
        assert exc.value.code == 1
        assert posted_reviews == []
        assert posted_statuses[-1]["state"] == "error"
    else:
        with pytest.raises(SystemExit):
            exec(compile(script, "<adversarial_review.yml>", "exec"), {"__name__": "__main__"})
        assert posted_reviews == []


def test_raw_reader_html_docx_pagination_and_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import zipfile

    from review_agent import raw_reader

    raw_reader.clear_cache()
    raw_root = tmp_path / "raw"
    html_dir = raw_root / "E09000004"
    docx_dir = raw_root / "E09000006"
    html_dir.mkdir(parents=True)
    docx_dir.mkdir(parents=True)

    html_file = html_dir / "ifs_2025_26.html"
    html_file.write_text(
        "<html><body><main><h2>Table 8 Expenditure</h2>"
        "<table><tr><th>Item</th><th>Amount</th></tr>"
        "<tr><td>Traffic Sensors (Vivacity Labs)</td><td>£24,994</td></tr></table>"
        "</main></body></html>",
        encoding="utf-8",
    )
    docx_file = docx_dir / "ifs_2025_26.docx"
    wns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    # Intra-cell page break splits "Before Break Cell" (p.1) from "After Break Cell" (p.2)
    doc_xml = (
        f'<w:document xmlns:w="{wns}"><w:body>'
        "<w:p><w:r><w:t>Page one intro</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Before Break Cell</w:t></w:r>"
        '<w:r><w:lastRenderedPageBreak/></w:r><w:r><w:t>After Break Cell</w:t></w:r></w:p></w:tc></w:tr>'
        "<w:tr><w:tc><w:p><w:r><w:t>£476,382.28 NCIL</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(docx_file, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)

    manifest = {
        "E09000004": {
            "lpa_name": "Bexley",
            "status": "downloaded",
            "file_type": "html",
            "local_path": "raw/E09000004/ifs_2025_26.html",
            "sha256": hashlib.sha256(html_file.read_bytes()).hexdigest(),
            "last_modified": "Fri, 18 Dec 2026 10:00:00 GMT",
            "fetched_at_utc": "2026-12-30T15:00:00+00:00",
            "final_url": "https://www.bexley.gov.uk/ifs",
        },
        "E09000006": {
            "lpa_name": "Bromley",
            "status": "downloaded",
            "file_type": "docx",
            "local_path": "raw/E09000006/ifs_2025_26.docx",
            "sha256": hashlib.sha256(docx_file.read_bytes()).hexdigest(),
            "last_modified": "Fri, 18 Dec 2026 10:00:00 GMT",
            "fetched_at_utc": "2026-12-30T15:00:00+00:00",
            "final_url": "https://www.bromley.gov.uk/ifs.docx",
        },
        "E09000099": {
            "lpa_name": "Traversal",
            "status": "downloaded",
            "file_type": "html",
            "local_path": "raw/E09000099/../../secret.txt",
            "sha256": "0" * 64,
        },
    }
    monkeypatch.setenv("RAW_DIR", str(raw_root))

    status = raw_reader.get_corpus_status(raw_manifest=manifest, verify_digests=True)
    assert status["raw_corpus_available"] is True
    assert status["raw_lpas_available"] == 2
    assert status["raw_lpas_verified"] == 2
    assert status["raw_manifest_source"] == "trusted_main"

    # HTML search + read
    search_res = raw_reader.search_raw_text_tool("E09000004", "Vivacity", raw_manifest=manifest)
    assert search_res["ok"] is True and search_res["matches"][0]["page"] == 1
    read_res = raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest=manifest)
    assert read_res["ok"] is True and "£24,994" in read_res["content"]

    # DOCX intra-cell page break splits Before Break Cell (p.1) and After Break Cell + £476,382.28 (p.2)
    p1 = raw_reader.read_raw_page_tool("E09000006", 1, raw_manifest=manifest)
    p2 = raw_reader.read_raw_page_tool("E09000006", 2, raw_manifest=manifest)
    assert p1["ok"] is True and p1["approx_pagination"] is True
    assert "Before Break Cell" in p1["content"] and "After Break Cell" not in p1["content"]
    assert p2["ok"] is True and p2["total_pages"] == 2 and "After Break Cell" in p2["content"] and "£476,382.28" in p2["content"]

    # Consecutive explicit DOCX page breaks preserve intervening blank page
    explicit_docx = io.BytesIO()
    explicit_xml = (
        f'<w:document xmlns:w="{wns}"><w:body>'
        '<w:p><w:r><w:t>P1</w:t><w:br w:type="page"/><w:br w:type="page"/><w:t>P3</w:t></w:r></w:p>'
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(explicit_docx, "w") as zf:
        zf.writestr("word/document.xml", explicit_xml)
    epages, eapprox = raw_reader._extract_docx_pages(explicit_docx.getvalue())
    assert eapprox is True and len(epages) == 3 and epages[0] == "P1" and epages[1] == "" and epages[2] == "P3"

    # Replacing a cached file on disk invalidates health verification (no stale 200)
    html_file.write_text("<main><h2>Tampered</h2></main>", encoding="utf-8")
    stale_status = raw_reader.get_corpus_status(raw_manifest=manifest, verify_digests=True)
    assert stale_status["raw_lpas_verified"] == 1
    html_file.write_text(
        "<html><body><main><h2>Table 8 Expenditure</h2>"
        "<table><tr><th>Item</th><th>Amount</th></tr>"
        "<tr><td>Traffic Sensors (Vivacity Labs)</td><td>£24,994</td></tr></table>"
        "</main></body></html>",
        encoding="utf-8",
    )

    # Shared-hostname unmapped HTML URL is NOT treated as verified
    html_subpage_diff = _git_modified(
        "parsed/E09000004.json",
        '"source_url": "https://www.bexley.gov.uk/ifs"',
        '"source_url": "https://www.bexley.gov.uk/unrelated-2023-page", "page_number": 1',
    )
    _, _, _, html_reasons = raw_reader.build_upfront_extracts(html_subpage_diff, ["parsed/E09000004.json"], raw_manifest=manifest)
    assert any("not in trusted raw/manifest.json" in r for r in html_reasons)

    # PR scope enforcement rejects out-of-scope LPA
    scoped_err = raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest=manifest, allowed_lpas={"E09000006"})
    assert scoped_err["ok"] is False and "outside the PR scope" in scoped_err["error"]

    # Path traversal and invalid LPA rejected
    assert raw_reader.read_raw_page_tool("E09000099", 1, raw_manifest=manifest)["ok"] is False
    assert raw_reader.read_raw_page_tool("../etc", 1, raw_manifest=manifest)["ok"] is False

    # SHA-256 mismatch fails closed
    bad_manifest = {"E09000004": {**manifest["E09000004"], "sha256": "f" * 64}}
    bad_res = raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest=bad_manifest)
    assert bad_res["ok"] is False and "SHA-256 verification FAILED" in bad_res["error"]

    # UTC date injection + upfront cited extracts + SOURCE_URL_MISMATCH disclosure (even after valid earlier citation on same page)
    diff_text = _git_modified(
        "parsed/E09000006.json",
        '"page_number": 2',
        '"source_url": "https://www.bromley.gov.uk/ifs.docx", "page_number": 2, "amount_gbp": 476382.28',
    )
    req = review_app.ReviewRequest(
        **{
            **SAMPLE_PAYLOAD,
            "changed_files": ["parsed/E09000006.json"],
            "diff": diff_text,
            "raw_manifest": manifest,
            "raw_manifest_status": "trusted_main",
        }
    )
    prompt, _ = review_app._build_user_prompt(req, 120000)
    assert "Review UTC Date:" in prompt
    assert "Trusted Primary Source Extracts" in prompt
    assert "£476,382.28" in prompt

    mismatch_diff = (
        "diff --git a/parsed/E09000006.json b/parsed/E09000006.json\n"
        "--- a/parsed/E09000006.json\n"
        "+++ b/parsed/E09000006.json\n"
        "@@ -1,1 +1,2 @@\n"
        ' {"source_url": "https://www.bromley.gov.uk/ifs.docx", "page_number": 2}\n'
        '+{"source_url": "https://www.bromley.gov.uk/different-appendix.pdf", "page_number": 2}\n'
    )
    md, _, _, reasons = raw_reader.build_upfront_extracts(mismatch_diff, ["parsed/E09000006.json"], raw_manifest=manifest)
    assert "SOURCE_URL_MISMATCH" in md
    assert any("not in trusted raw/manifest.json" in r for r in reasons)

    # Oversized document exceeding MAX_CACHE_BYTES is never cached
    monkeypatch.setattr(raw_reader, "MAX_CACHE_BYTES", 10)
    raw_reader.clear_cache()
    assert raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest=manifest)["ok"] is True
    assert len(raw_reader._DOC_CACHE) == 0


def test_review_tool_loop_reads_raw_and_enforces_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from review_agent import raw_reader

    raw_reader._DOC_CACHE.clear()
    raw_root = tmp_path / "raw"
    (raw_root / "E09000004").mkdir(parents=True)
    html_file = raw_root / "E09000004" / "ifs_2025_26.html"
    html_file.write_text("<main><h2>Table 10</h2><p>Traffic Sensors 39,700</p></main>", encoding="utf-8")
    manifest = {
        "E09000004": {
            "lpa_name": "Bexley",
            "status": "downloaded",
            "file_type": "html",
            "local_path": "raw/E09000004/ifs_2025_26.html",
            "sha256": hashlib.sha256(html_file.read_bytes()).hexdigest(),
        }
    }
    monkeypatch.setenv("RAW_DIR", str(raw_root))
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")

    seen_requests: list[dict[str, Any]] = []
    responses = [
        {
            "status": "completed",
            "incomplete_details": None,
            "error": None,
            "output": [
                {
                    "type": "function_call",
                    "status": "completed",
                    "call_id": "call_1",
                    "name": "search_raw_text",
                    "arguments": jsonlib.dumps({"lpa_code": "E09000004", "query": "39,700", "max_matches": 3}),
                }
            ],
            "usage": {"input_tokens": 50, "output_tokens": 10},
        },
        _responses_envelope(CLEAN_ANALYSIS),
    ]

    class _LoopClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _LoopClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            seen_requests.append(json)
            return httpx.Response(200, json=responses[len(seen_requests) - 1])

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _LoopClient)
    payload = {
        **SAMPLE_PAYLOAD,
        "changed_files": ["parsed/E09000004.json"],
        "diff": _git_modified("parsed/E09000004.json"),
        "raw_manifest": manifest,
        "raw_manifest_status": "trusted_main",
    }
    raw = jsonlib.dumps(payload).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["raw_tool_calls"] == 1
    assert data["blocking"] is False
    assert len(seen_requests) == 2
    assert seen_requests[0]["store"] is False
    assert seen_requests[0]["tools"] == raw_reader.RAW_TOOLS
    tool_outputs = [item for item in seen_requests[1]["input"] if item.get("type") == "function_call_output"]
    assert len(tool_outputs) == 1 and "39,700" in tool_outputs[0]["output"]

    # Budget exhaustion finalizes without tools AND fails closed (blocking=True) for incomplete verification
    seen_requests.clear()
    monkeypatch.setenv("MAX_TOOL_ROUNDS", "0")
    resp_budget = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp_budget.status_code == 200
    budget_data = resp_budget.json()
    assert budget_data["raw_tool_calls"] == 0
    assert budget_data["blocking"] is True
    assert any("tool budget exhausted" in n.lower() for n in budget_data["guardrail_notes"])
    assert "tools" not in seen_requests[1]

    # Unrelated docs PR never gets /raw tools even when RAW_DIR is mounted
    monkeypatch.delenv("MAX_TOOL_ROUNDS", raising=False)
    docs_calls = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    docs_raw = jsonlib.dumps({**payload, "changed_files": ["docs/notes.md"], "diff": _git_modified("docs/notes.md")}).encode("utf-8")
    resp_docs = TestClient(review_app.app).post("/review", content=docs_raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(docs_raw)})
    assert resp_docs.status_code == 200
    assert "tools" not in docs_calls[0]["json"]

    # Repeated tool calls after tools are disabled still fail closed with HTTP 502
    monkeypatch.setattr(review_app.httpx, "AsyncClient", _LoopClient)
    monkeypatch.setenv("MAX_TOOL_ROUNDS", "0")
    seen_requests.clear()
    responses[1] = responses[0]
    resp_fail = TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})
    assert resp_fail.status_code == 502


def test_tiered_routing_luna_fast_escalate_and_direct_sol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    monkeypatch.delenv("TIERED_REVIEW_ENABLED", raising=False)
    monkeypatch.delenv("OPENAI_FAST_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_ESCALATION_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_FAST_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("OPENAI_ESCALATION_REASONING_EFFORT", raising=False)

    # 1. Routine docs PR with clean luna pass -> stops after 1 luna call
    calls = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    docs_payload = {**SAMPLE_PAYLOAD, "changed_files": ["docs/notes.md"], "diff": _git_modified("docs/notes.md")}
    raw_docs = jsonlib.dumps(docs_payload).encode("utf-8")
    resp = TestClient(review_app.app).post("/review", content=raw_docs, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_docs)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["model"] == "gpt-6-luna"
    assert data["review_tier"] == "fast"
    assert data["models_invoked"] == ["gpt-6-luna"]
    assert data["blocking"] is False
    assert [c["json"]["model"] for c in calls] == ["gpt-6-luna"]

    # 2. Routine docs PR where luna raises P1 -> escalates to sol with luna findings; if sol doesn't confirm, stays blocking for human adjudication
    seq_calls: list[dict[str, Any]] = []
    seq_resps = [_responses_envelope(jsonlib.dumps({"findings": [_finding("P1", "docs/notes.md")]})), _responses_envelope(CLEAN_ANALYSIS)]

    class _SeqClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _SeqClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            seq_calls.append(json)
            return httpx.Response(200, json=seq_resps[len(seq_calls) - 1])

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _SeqClient)
    resp_esc = TestClient(review_app.app).post("/review", content=raw_docs, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_docs)})
    assert resp_esc.status_code == 200
    esc_data = resp_esc.json()
    assert esc_data["model"] == "gpt-6.2-sol"
    assert esc_data["review_tier"] == "escalated_on_blocker"
    assert esc_data["models_invoked"] == ["gpt-6-luna", "gpt-6.2-sol"]
    assert esc_data["blocking"] is True
    assert "unconfirmed" in esc_data["routing_reason"]
    assert any("human adjudication" in n for n in esc_data["guardrail_notes"])
    assert "First-Pass Review Findings To Adjudicate" in seq_calls[1]["input"][1]["content"]
    assert "Fixture finding" in seq_calls[1]["input"][1]["content"]
    assert "[Unconfirmed fast-pass (gpt-6-luna)]" in esc_data["markdown"]
    assert [c["model"] for c in seq_calls] == ["gpt-6-luna", "gpt-6.2-sol"]
    assert [c["reasoning"] for c in seq_calls] == [{"effort": "high"}, {"effort": "medium"}]

    # 2b. Escalation reporting a different P1 on another file does NOT drop fast-pass P0 or claim full confirmation
    seq_calls.clear()
    seq_resps[:] = [
        _responses_envelope(jsonlib.dumps({"findings": [_finding("P0", "docs/notes.md")]})),
        _responses_envelope(jsonlib.dumps({"findings": [_finding("P1", "docs/other.md")]})),
    ]
    resp_partial = TestClient(review_app.app).post("/review", content=raw_docs, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_docs)})
    assert resp_partial.status_code == 200
    partial_data = resp_partial.json()
    assert partial_data["blocking"] is True
    assert "partial_unconfirmed" in partial_data["routing_reason"]
    assert "[Unconfirmed fast-pass (gpt-6-luna)]" in partial_data["markdown"]
    assert "docs/other.md" in partial_data["markdown"]

    # 3. High-stakes data / security / legal paths go directly to sol (medium)
    for hs_path in ("parsed/E09000028.json", "data/foi_drafts/E09000007_foi_draft.txt", "SECURITY.md", "docs/privacy-policy.md", "api/main.py"):
        calls3 = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
        hs_payload = {**SAMPLE_PAYLOAD, "changed_files": [hs_path], "diff": _git_modified(hs_path)}
        raw_hs = jsonlib.dumps(hs_payload).encode("utf-8")
        resp_dir = TestClient(review_app.app).post("/review", content=raw_hs, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_hs)})
        assert resp_dir.status_code == 200
        dir_data = resp_dir.json()
        assert dir_data["review_tier"] == "escalated_direct", f"Expected direct escalation for {hs_path}"
        assert dir_data["models_invoked"] == ["gpt-6.2-sol"]
        assert [c["json"]["model"] for c in calls3] == ["gpt-6.2-sol"]
        assert [c["json"]["reasoning"] for c in calls3] == [{"effort": "medium"}]

    # 4. Disabling tiered routing honors OPENAI_MODEL / OPENAI_REASONING_EFFORT
    monkeypatch.setenv("TIERED_REVIEW_ENABLED", "false")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "high")
    calls4 = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    resp_single = TestClient(review_app.app).post("/review", content=raw_docs, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw_docs)})
    assert resp_single.status_code == 200
    assert resp_single.json()["review_tier"] == "single"
    assert calls4[0]["json"]["model"] == "gpt-6.2-sol"
    assert calls4[0]["json"]["reasoning"] == {"effort": "high"}
