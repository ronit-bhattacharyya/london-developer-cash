"""Unit tests for the Cloud Run OpenAI adversarial PR review agent."""

from __future__ import annotations

import hashlib
import hmac
import json as jsonlib
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from review_agent import app as review_app

SECRET = "test-hmac-secret-123"
REPO_ROOT = Path(__file__).resolve().parents[1]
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


def _fixture_analysis(review_text: str) -> dict[str, Any]:
    """Translate legacy table cases into the provider's structured finding schema."""
    lines = review_text.splitlines()
    first = next((line for line in lines if line.strip()), "")
    body = "\n".join(lines[lines.index(first) + 1 :]) if first in lines else ""
    has_finding = (
        first != "Verdict: PASS_WITH_NO_BLOCKERS"
        or re.search(r"\bP[01]\b|Verdict:\s*(?:CONCERNS_FOUND|DO_NOT_MERGE)", body, re.IGNORECASE) is not None
    )
    findings = []
    if has_finding:
        findings.append({"severity": "P1", "path": "reviewed/change.py", "title": "Fixture finding", "evidence": "Fixture evidence", "reason": "Fixture reason"})
    return {"findings": findings}


def _diff_for_paths(paths: list[str]) -> str:
    return "".join(f"diff --git a/{path} b/{path}\n@@ -0,0 +1 @@\n+fixture change\n" for path in paths)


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
                    "output_text": jsonlib.dumps(_fixture_analysis("Verdict: CONCERNS_FOUND\n\n- **P1:** Missing citation check.")),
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
    assert "P1 —" in data["markdown"]
    assert captured["url"] == review_app.OPENAI_RESPONSES_URL
    assert captured["json"]["model"] == "gpt-6.2-sol"
    assert captured["json"]["reasoning"] == {"effort": "high"}
    assert captured["json"]["text"]["format"]["strict"] is True
    assert captured["json"]["text"]["format"]["schema"] == review_app.REVIEW_OUTPUT_SCHEMA
    assert "DIFF TRUNCATED" in captured["json"]["input"][1]["content"]


@pytest.mark.parametrize(
    ("status_code", "payload_body"),
    [
        (200, {"status": "incomplete", "output_text": "Verdict: PASS_WITH_NO_BLOCKERS"}),
        (200, {"status": "completed", "incomplete_details": {"reason": "max_output_tokens"}, "output_text": "Verdict: PASS_WITH_NO_BLOCKERS"}),
        (200, {"status": "completed", "incomplete_details": {}, "output_text": "Verdict: PASS_WITH_NO_BLOCKERS"}),
        (200, {"status": "completed", "output_text": "{}"}),
        (200, {"status": "completed", "output_text": '{"findings":[],"extra":"rejected"}'}),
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


@pytest.mark.parametrize(
    ("output", "overrides", "max_diff", "exp_verdict", "exp_event", "exp_block", "exp_notes"),
    [
        ("Verdict: PASS_WITH_NO_BLOCKERS\nClean.", {}, 120000, "PASS_WITH_NO_BLOCKERS", "COMMENT", False, False),
        ("\nVerdict: PASS_WITH_NO_BLOCKERS\nClean.", {}, 120000, "PASS_WITH_NO_BLOCKERS", "COMMENT", False, False),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nTrunc.", {"diff": "x" * 200}, 50, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nUpTrunc.", {"diff_truncated": True}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nNoChecks.", {"sandbox_checks": []}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nPartial.", {"sandbox_checks": [{"name": "lint-typecheck-test", "exit_code": 0}]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nFail.", {"sandbox_checks": [{**c, "exit_code": 1} if c["name"] == "stage2-validate-index-and-eval" else c for c in SAMPLE_PAYLOAD["sandbox_checks"]]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: CONCERNS_FOUND\nFail.", {"sandbox_checks": [{**c, "exit_code": 1} if c["name"] == "docker-build" else c for c in SAMPLE_PAYLOAD["sandbox_checks"]]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nWF.", {"changed_files": [".github/workflows/ci.yml"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nDotWF.", {"changed_files": ["./.github/workflows/ci.yml"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nAct.", {"changed_files": [".github/actions/x/action.yml"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nEval.", {"changed_files": ["eval/eval_retrieval.py"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nGolden.", {"changed_files": ["eval/golden_queries.json"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nSchema.", {"changed_files": ["config/ifs_schema.json"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nTrav.", {"changed_files": ["../review_agent/app.py"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nAgent.", {"changed_files": ["review_agent/app.py"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: CONCERNS_FOUND\n- P1.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: DO_NOT_MERGE\n- P0 MCIL.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("**Verdict: PASS_WITH_NO_BLOCKERS**\nBold.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("`Verdict: PASS_WITH_NO_BLOCKERS`\nTick.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Looks great, ship it!", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS but P0", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: MAYBE_OK", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Intro first\nVerdict: PASS_WITH_NO_BLOCKERS", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nMismatchedManifest.", {"changed_files": ["parsed/another.json"]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nMissingHunk.", {"diff": "diff --git a/parsed/E09000028.json b/parsed/E09000028.json\n"}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\nBlankFile.", {"changed_files": ["parsed/E09000028.json", "   "]}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\n### P1 (Material)\n1. Bug.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\n### **P1 (Material)**\n1. Bug.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\n**Verdict: DO_NOT_MERGE**", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\n- **P0:** MCIL.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\nNo blocking findings.", {}, 120000, "PASS_WITH_NO_BLOCKERS", "COMMENT", False, False),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\nP1 - Inline blocker.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\n| Severity | Finding |\n| --- | --- |\n| P1 | Nested table finding |", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("Verdict: PASS_WITH_NO_BLOCKERS\n\n| Verdict: DO_NOT_MERGE |", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("    Verdict: PASS_WITH_NO_BLOCKERS\nClean.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
        ("\tVerdict: PASS_WITH_NO_BLOCKERS\nClean.", {}, 120000, "DO_NOT_MERGE", "REQUEST_CHANGES", True, True),
    ],
)
def test_review_verdict_policy(
    monkeypatch: pytest.MonkeyPatch,
    output: str,
    overrides: dict[str, Any],
    max_diff: int,
    exp_verdict: str,
    exp_event: str,
    exp_block: bool,
    exp_notes: bool,
) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    monkeypatch.setenv("MAX_DIFF_CHARS", str(max_diff))

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"status": "completed", "incomplete_details": None, "output_text": jsonlib.dumps(_fixture_analysis(output)), "usage": {}})

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _FakeAsyncClient)
    test_payload = {**SAMPLE_PAYLOAD, **overrides}
    if "changed_files" in overrides and overrides["changed_files"] and "MismatchedManifest" not in output:
        test_payload["diff"] = _diff_for_paths(overrides["changed_files"])
    raw = jsonlib.dumps(test_payload).encode("utf-8")
    resp = TestClient(review_app.app).post(
        "/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert (data["verdict"], data["review_event"], data["blocking"], bool(data["guardrail_notes"])) == (
        exp_verdict, exp_event, exp_block, exp_notes
    )
    if any(review_app._is_sensitive_path(path) for path in test_payload["changed_files"]):
        assert any("requires independent review" in note for note in data["guardrail_notes"])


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
