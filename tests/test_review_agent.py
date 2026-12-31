"""Unit tests for the Cloud Run OpenAI adversarial PR review agent."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from review_agent import app as review_app

SECRET = "test-hmac-secret-123"
SAMPLE_PAYLOAD: dict[str, Any] = {
    "repo": "ronit-bhattacharyya/london-developer-cash",
    "pr_number": 42,
    "pr_title": "Update Southwark S106 pot",
    "pr_body": "Verify Mandela Way row.",
    "base_sha": "abc123",
    "head_sha": "def456",
    "changed_files": ["parsed/E09000028.json"],
    "diff": "+ amount_gbp: 249900\n",
    "sandbox_checks": [{"name": "pytest", "exit_code": 0, "output_tail": "9 passed"}],
}


def _sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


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
    assert data["comment_only"] is True
    assert data["openai_key_configured"] is False


def test_review_rejects_missing_and_invalid_hmac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    client = TestClient(review_app.app)
    raw = json.dumps(SAMPLE_PAYLOAD).encode("utf-8")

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
    raw = json.dumps(SAMPLE_PAYLOAD).encode("utf-8")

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
                    "output_text": "Verdict: CONCERNS_FOUND\n\n- **P1:** Missing citation check.",
                    "usage": {"input_tokens": 100, "output_tokens": 25},
                },
            )

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _FakeAsyncClient)

    big_payload = dict(SAMPLE_PAYLOAD)
    big_payload["diff"] = "x" * 200
    raw = json.dumps(big_payload).encode("utf-8")
    client = TestClient(review_app.app)
    resp = client.post(
        "/review",
        content=raw,
        headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["review_event"] == "COMMENT"
    assert data["model"] == "gpt-6.2-sol"
    assert data["diff_truncated"] is True
    assert "CONCERNS_FOUND" in data["markdown"]
    assert captured["url"] == review_app.OPENAI_RESPONSES_URL
    assert captured["json"]["model"] == "gpt-6.2-sol"
    assert captured["json"]["reasoning"] == {"effort": "high"}
    assert "DIFF TRUNCATED" in captured["json"]["input"][1]["content"]
