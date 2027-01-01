"""Unit tests for the Cloud Run OpenAI adversarial PR review agent."""

from __future__ import annotations

import hashlib
import hmac
import json as jsonlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from review_agent import app as review_app

SECRET = "test-hmac-secret-123"
REPO_ROOT = Path(__file__).resolve().parents[1]
CLEAN_ANALYSIS = jsonlib.dumps({"findings": []})
SAMPLE_PAYLOAD: dict[str, Any] = {
    "repo": "ronit-bhattacharyya/london-developer-cash",
    "pr_number": 42,
    "pr_title": "Update Southwark S106 pot",
    "pr_body": "Verify Mandela Way row.",
    "base_sha": "b" * 40,
    "head_sha": "a" * 40,
    "changed_files": ["parsed/E09000028.json"],
    "diff": "diff --git a/parsed/E09000028.json b/parsed/E09000028.json\n@@ -1,0 +1 @@\n+ amount_gbp: 249900\n",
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


def _diff_for_paths(paths: list[str]) -> str:
    return "".join(f"diff --git a/{path} b/{path}\n@@ -0,0 +1 @@\n+fixture change\n" for path in paths)


@pytest.mark.parametrize("path,header", [
    ("folder/name with spaces.txt", "diff --git a/folder/name with spaces.txt b/folder/name with spaces.txt"),
    ("folder/name with spaces.txt", r'diff --git "a/folder/name\040with\040spaces.txt" "b/folder/name\040with\040spaces.txt"'),
])
def test_git_diff_headers_match_manifest_paths(path: str, header: str) -> None:
    patch = f"{header}\n@@ -0,0 +1 @@\n+new content\n"
    assert review_app._diff_paths(patch, {path}) == {path}


def test_health_unconfigured_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", review_app.PLACEHOLDER_KEY)
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    client = TestClient(review_app.app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("cache-control") == "no-store"
    data = resp.json()
    assert data["model"] == "gpt-6.2-sol"
    assert data["reasoning_effort"] == "high"
    assert data["verdict_policy"] == "block_on_findings_or_incomplete_evidence"
    assert data["never_commits_fixes"] is True
    assert data["required_checks"] == list(review_app.REQUIRED_CHECKS)
    assert data["openai_key_configured"] is False


def test_review_rejects_missing_and_invalid_hmac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    client = TestClient(review_app.app)
    raw = jsonlib.dumps(SAMPLE_PAYLOAD).encode("utf-8")

    r_missing = client.post("/review", content=raw, headers={"Content-Type": "application/json"})
    assert r_missing.status_code == 401

    r_bad = client.post(
        "/review",
        content=raw,
        headers={"Content-Type": "application/json", "X-Review-Signature": "sha256=deadbeef"},
    )
    assert r_bad.status_code == 401


def test_review_returns_503_when_key_is_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", review_app.PLACEHOLDER_KEY)
    client = TestClient(review_app.app)
    raw = jsonlib.dumps(SAMPLE_PAYLOAD).encode("utf-8")

    resp = client.post(
        "/review",
        content=raw,
        headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)},
    )
    assert resp.status_code == 503


def test_review_comment_only_and_diff_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    monkeypatch.setenv("MAX_DIFF_CHARS", "50")
    monkeypatch.delenv("OPENAI_MODEL", raising=False)

    captured: dict[str, Any] = {}

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> httpx.Response:
            captured["url"] = url
            captured["json"] = json
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output_text": jsonlib.dumps({"findings": [_finding("P1")]}),
                    "usage": {"input_tokens": 100, "output_tokens": 25},
                },
            )

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _FakeAsyncClient)

    big_payload = dict(SAMPLE_PAYLOAD)
    big_payload["diff"] = "x" * 200
    raw = jsonlib.dumps(big_payload).encode("utf-8")
    client = TestClient(review_app.app)
    resp = client.post(
        "/review",
        content=raw,
        headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["review_event"] == "REQUEST_CHANGES"
    assert data["blocking"] is True
    assert data["model"] == "gpt-6.2-sol"
    assert data["diff_truncated"] is True
    assert "**P1**" in data["markdown"]
    assert captured["url"] == review_app.OPENAI_RESPONSES_URL
    assert captured["json"]["model"] == "gpt-6.2-sol"
    assert captured["json"]["reasoning"] == {"effort": "high"}
    assert captured["json"]["text"]["format"]["strict"] is True
    assert captured["json"]["text"]["format"]["schema"] == review_app.REVIEW_OUTPUT_SCHEMA
    assert "DIFF TRUNCATED" in captured["json"]["input"][1]["content"]


@pytest.mark.parametrize(
    ("status_code", "payload_body"),
    [
        (200, {"status": "incomplete", "output_text": CLEAN_ANALYSIS}),
        (200, {"status": "completed", "incomplete_details": {"reason": "max_output_tokens"}, "output_text": CLEAN_ANALYSIS}),
        (200, {"status": "completed", "incomplete_details": {}, "output_text": CLEAN_ANALYSIS}),
        (200, {"status": "completed", "output_text": "{}"}),
        (200, {"status": "completed", "output_text": '{"findings":[],"extra":"rejected"}'}),
        (200, {"status": "completed", "output_text": jsonlib.dumps({"findings": [{**_finding("P1"), "unexpected": True}]})}),
        (200, {"status": "completed", "output": 42}),
        (500, {"error": {"type": "server_error", "message": "secret-upstream-detail"}}),
    ],
)
def test_review_rejects_incomplete_openai_response(monkeypatch: pytest.MonkeyPatch, status_code: int, payload_body: dict[str, Any]) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            return httpx.Response(status_code, json=payload_body)

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _FakeAsyncClient)
    raw = jsonlib.dumps(SAMPLE_PAYLOAD).encode("utf-8")
    resp = TestClient(review_app.app).post(
        "/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)}
    )
    assert resp.status_code == 502
    assert "secret-upstream-detail" not in resp.text


@pytest.mark.parametrize(("findings", "overrides", "blocked"), [
    ([], {}, False), ([_finding("P2")], {}, False), ([_finding("P0")], {}, True), ([_finding("P1")], {}, True),
    ([], {"diff_truncated": True}, True), ([], {"sandbox_checks": []}, True),
    ([], {"sandbox_checks": [{"name": "lint-typecheck-test", "exit_code": 0}]}, True),
    ([], {"sandbox_checks": [{**c, "exit_code": 1} if c["name"] == "docker-build" else c for c in SAMPLE_PAYLOAD["sandbox_checks"]]}, True),
    ([], {"changed_files": [".github/workflows/ci.yml"]}, True), ([], {"changed_files": ["./.github/workflows/ci.yml"]}, True),
    ([], {"changed_files": [".github/actions/x/action.yml"]}, True), ([], {"changed_files": ["eval/eval_retrieval.py"]}, True),
    ([], {"changed_files": ["eval/golden_queries.json"]}, True), ([], {"changed_files": ["config/ifs_schema.json"]}, True),
    ([], {"changed_files": ["../review_agent/app.py"]}, True), ([], {"changed_files": ["review_agent/app.py"]}, True),
    ([], {"changed_files": ["parsed/another.json"]}, True), ([], {"diff": "diff --git a/parsed/E09000028.json b/parsed/E09000028.json\n"}, True),
    ([], {"changed_files": ["parsed/E09000028.json", "   "]}, True),
])
def test_structured_review_policy(monkeypatch: pytest.MonkeyPatch, findings: list[dict[str, str]], overrides: dict[str, Any], blocked: bool) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"status": "completed", "incomplete_details": None, "output_text": jsonlib.dumps({"findings": findings}), "usage": {}})

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _FakeAsyncClient)
    test_payload = {**SAMPLE_PAYLOAD, **overrides}
    if "changed_files" in overrides and overrides["changed_files"] and "parsed/another.json" not in overrides["changed_files"]:
        test_payload["diff"] = _diff_for_paths(overrides["changed_files"])
    raw = jsonlib.dumps(test_payload).encode("utf-8")
    resp = TestClient(review_app.app).post(
        "/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["blocking"] is blocked
    assert data["review_event"] == ("REQUEST_CHANGES" if blocked else "COMMENT")
    assert data["verdict"] == ("DO_NOT_MERGE" if blocked else "PASS_WITH_NO_BLOCKERS")
    if any(review_app._is_sensitive_path(path) for path in test_payload["changed_files"]):
        assert any("requires independent review" in note for note in data["guardrail_notes"])
    if not test_payload["sandbox_checks"]:
        assert "Missing required checks" in data["markdown"]


def test_model_findings_render_as_literal_markdown() -> None:
    finding = review_app.ReviewFinding(
        severity="P2", path="docs/<script>.md", title="# P1 [click](https://bad.example) @here",
        evidence="` ``` <img src=x> ", reason="second line\n### Verdict: DO_NOT_MERGE",
    )
    rendered = review_app._render_review([finding], "PASS_WITH_NO_BLOCKERS", [])
    assert "` # P1 [click](https://bad.example) @here `" in rendered
    assert "` docs/&lt;script&gt;.md `" in rendered
    assert "P2 Findings" in rendered


def test_trusted_caller_supplies_revision_bound_context_and_fails_closed() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "adversarial_review.yml").read_text(encoding="utf-8")
    assert "pull_request_target:" in workflow
    assert "uses: actions/checkout" not in workflow
    assert 'base_sha, head_sha = pr["base"]["sha"], pr["head"]["sha"]' in workflow
    assert 'commits/{head_sha}/check-runs' in workflow
    assert 'r.get("id", 0) > latest.get(r["name"], {}).get("id", -1)' in workflow
    assert 'latest[n].get("conclusion") == "success"' in workflow
    assert '"diff_truncated": diff_trunc' in workflow
    assert '"changed_files": changed' in workflow
    assert 'status(head_sha, "failure" if blocking else "success"' in workflow
    assert "if blocking:" in workflow
    assert 'status(head_sha, "error", str(exc)[:140])' in workflow
