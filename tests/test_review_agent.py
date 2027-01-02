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


def _post_review(payload: dict[str, Any]) -> Any:
    raw = jsonlib.dumps(payload).encode("utf-8")
    return TestClient(review_app.app).post("/review", content=raw, headers={"Content-Type": "application/json", "X-Review-Signature": _sign(raw)})


def _mk_html_corpus(tmp_path: Path, lpa: str, html_body: str, url: str = "https://www.southwark.gov.uk/ifs") -> tuple[Path, dict[str, Any]]:
    raw_root = tmp_path / "raw"
    (raw_root / lpa).mkdir(parents=True, exist_ok=True)
    src = raw_root / lpa / "ifs_2025_26.html"
    src.write_text(html_body, encoding="utf-8")
    entry = {"lpa_name": lpa, "status": "downloaded", "file_type": "html", "local_path": f"raw/{lpa}/ifs_2025_26.html", "sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "url": url, "final_url": url}
    return raw_root, {lpa: entry}


def _mock_openai_seq(monkeypatch: pytest.MonkeyPatch, bodies: list[dict[str, Any]], status_code: int = 200) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    class _SeqAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _SeqAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            calls.append({"url": url, "json": json, "timeout": kwargs.get("timeout")})
            return httpx.Response(status_code, json=bodies[min(len(calls) - 1, len(bodies) - 1)])

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _SeqAsyncClient)
    return calls


def _mock_openai(monkeypatch: pytest.MonkeyPatch, status_code: int, body: dict[str, Any]) -> list[dict[str, Any]]:
    return _mock_openai_seq(monkeypatch, [body], status_code=status_code)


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
    assert data["model"] == "gpt-6.1-terra"
    assert data["reasoning_effort"] == "medium"
    assert data["tiered_review_enabled"] is True
    assert data["fast_model"] == "gpt-6-luna"
    assert data["escalation_model"] == "gpt-6.1-terra"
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
        ({"diff": "x" * 200}, 120, "Unexpected content"),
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
    assert calls[0]["json"]["model"] == "gpt-6.1-terra"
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, findings: list[dict[str, str]],
    changed_files: list[str], diff: str, blocked: bool, expect_protected_note: bool,
) -> None:
    from review_agent import raw_reader

    raw_reader.clear_cache()
    raw_root, manifest = _mk_html_corpus(tmp_path, "E09000028", "<main><h2>Southwark</h2><p>£249,900</p></main>")
    monkeypatch.setenv("RAW_DIR", str(raw_root))
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    _mock_openai(monkeypatch, 200, _responses_envelope(jsonlib.dumps({"findings": findings})))
    resp = _post_review({**SAMPLE_PAYLOAD, "changed_files": changed_files, "diff": diff, "raw_manifest": manifest, "raw_manifest_status": "trusted_main"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["blocking"] is blocked
    assert data["review_event"] == ("REQUEST_CHANGES" if blocked else "COMMENT")
    assert data["verdict"] == ("DO_NOT_MERGE" if blocked else "PASS_WITH_NO_BLOCKERS")
    assert any("independent human review" in n for n in data["guardrail_notes"]) is expect_protected_note


def test_parsed_fails_closed_no_raw_or_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from review_agent import raw_reader

    raw_reader.clear_cache()
    monkeypatch.delenv("RAW_DIR", raising=False)
    monkeypatch.delenv("RAW_REQUIRE_MOUNT", raising=False)
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    resp = _post_review({**SAMPLE_PAYLOAD, "raw_manifest": None, "raw_manifest_status": "fetch_failed"})
    assert resp.status_code == 200 and resp.json()["blocking"] is True and resp.json()["review_event"] == "REQUEST_CHANGES"
    assert any("fetch trusted raw/manifest.json" in n for n in resp.json()["guardrail_notes"])

    # Geocode-only PR touching an LPA fails closed when /raw is unmounted
    resp_geo = _post_review({
        **SAMPLE_PAYLOAD, "changed_files": ["data/geocode_cache.json"],
        "diff": _git_modified("data/geocode_cache.json", '"nom:E09000028:old": {}', '"nom:E09000028:new": {}'),
        "raw_manifest": {"E09000028": {"status": "downloaded", "sha256": "a" * 64, "local_path": "raw/E09000028/ifs.pdf"}},
        "raw_manifest_status": "trusted_main",
    })
    assert resp_geo.status_code == 200 and resp_geo.json()["blocking"] is True

    # Parsed JSON with valid digest but NO inspected page (no upfront citation + 0 tool calls) fails closed
    raw_root, manifest = _mk_html_corpus(tmp_path, "E09000028", "<main><h2>Southwark</h2><p>£249,900</p></main>")
    manifest["E09000009"] = {"lpa_name": "Ealing", "status": "missing_2025_26", "sha256": None, "local_path": None}
    monkeypatch.setenv("RAW_DIR", str(raw_root))
    resp_nc = _post_review({**SAMPLE_PAYLOAD, "changed_files": ["parsed/E09000028.json"], "diff": _git_modified("parsed/E09000028.json", '"amount_gbp": 100', '"amount_gbp": 200'), "raw_manifest": manifest, "raw_manifest_status": "trusted_main"})
    assert resp_nc.status_code == 200 and resp_nc.json()["blocking"] is True
    assert any("No primary-source page or section was inspected" in n for n in resp_nc.json()["guardrail_notes"])

    # missing_2025_26 LPA adding non-null amount_gbp fails closed; all-null passes clean
    resp_bm = _post_review({**SAMPLE_PAYLOAD, "changed_files": ["parsed/E09000009.json"], "diff": _git_modified("parsed/E09000009.json", '"amount_gbp": null', '"amount_gbp": 50000'), "raw_manifest": manifest, "raw_manifest_status": "trusted_main"})
    assert resp_bm.status_code == 200 and resp_bm.json()["blocking"] is True
    assert any("missing_2025_26" in n for n in resp_bm.json()["guardrail_notes"])
    resp_om = _post_review({**SAMPLE_PAYLOAD, "changed_files": ["parsed/E09000009.json"], "diff": _git_modified("parsed/E09000009.json", '"notes": "old"', '"notes": "FOI sent"'), "raw_manifest": manifest, "raw_manifest_status": "trusted_main"})
    assert resp_om.status_code == 200 and resp_om.json()["blocking"] is False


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


def test_raw_reader_html_docx_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import zipfile

    from review_agent import raw_reader

    raw_reader.clear_cache()
    orig_html = "<main><h2>Table 8</h2><table><tr><td>Vivacity Labs</td><td>£24,994</td></tr></table></main>"
    raw_root, manifest = _mk_html_corpus(tmp_path, "E09000004", orig_html, "https://www.bexley.gov.uk/ifs")
    html_file = raw_root / "E09000004" / "ifs_2025_26.html"
    (raw_root / "E09000006").mkdir(parents=True)
    docx_file = raw_root / "E09000006" / "ifs_2025_26.docx"
    wns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    doc_xml = (
        f'<w:document xmlns:w="{wns}"><w:body><w:p><w:r><w:t>Page one intro</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Before Break Cell</w:t></w:r><w:r><w:lastRenderedPageBreak/></w:r><w:r><w:t>After Break Cell</w:t></w:r></w:p></w:tc></w:tr>'
        "<w:tr><w:tc><w:p><w:r><w:t>£476,382.28 NCIL</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>"
    )
    with zipfile.ZipFile(docx_file, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    manifest["E09000006"] = {"lpa_name": "Br", "status": "downloaded", "file_type": "docx", "local_path": "raw/E09000006/ifs_2025_26.docx", "sha256": hashlib.sha256(docx_file.read_bytes()).hexdigest(), "final_url": "https://www.bromley.gov.uk/ifs.docx"}
    manifest["E09000099"] = {"lpa_name": "T", "status": "downloaded", "file_type": "html", "local_path": "raw/E09000099/../../secret.txt", "sha256": "0" * 64}
    monkeypatch.setenv("RAW_DIR", str(raw_root))

    status = raw_reader.get_corpus_status(raw_manifest=manifest, verify_digests=True)
    assert status["raw_corpus_available"] is True and status["raw_lpas_available"] == 2 and status["raw_lpas_verified"] == 2 and status["raw_manifest_source"] == "trusted_main"

    assert raw_reader.search_raw_text_tool("E09000004", "Vivacity", raw_manifest=manifest)["matches"][0]["page"] == 1
    assert "£24,994" in raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest=manifest)["content"]

    p1 = raw_reader.read_raw_page_tool("E09000006", 1, raw_manifest=manifest)
    p2 = raw_reader.read_raw_page_tool("E09000006", 2, raw_manifest=manifest)
    assert p1["ok"] is True and p1["approx_pagination"] is True and "Before Break Cell" in p1["content"] and "After Break Cell" not in p1["content"]
    assert p2["ok"] is True and p2["total_pages"] == 2 and "After Break Cell" in p2["content"] and "£476,382.28" in p2["content"]

    # Consecutive explicit DOCX page breaks preserve intervening blank page
    explicit_docx = io.BytesIO()
    with zipfile.ZipFile(explicit_docx, "w") as zf:
        zf.writestr("word/document.xml", f'<w:document xmlns:w="{wns}"><w:body><w:p><w:r><w:t>P1</w:t><w:br w:type="page"/><w:br w:type="page"/><w:t>P3</w:t></w:r></w:p></w:body></w:document>')
    epages, eapprox = raw_reader._extract_docx_pages(explicit_docx.getvalue())
    assert eapprox is True and epages == ["P1", "", "P3"]

    # Cache invalidation
    html_file.write_text("<main><h2>Tampered</h2></main>", encoding="utf-8")
    assert raw_reader.get_corpus_status(raw_manifest=manifest, verify_digests=True)["raw_lpas_verified"] == 1
    html_file.write_text(orig_html, encoding="utf-8")

    # Unmapped URL rejected
    _, _, _, html_reasons = raw_reader.build_upfront_extracts(
        _git_modified("parsed/E09000004.json", '"source_url": "https://www.bexley.gov.uk/ifs"', '"source_url": "https://www.bexley.gov.uk/unrelated-2023-page", "page_number": 1'),
        ["parsed/E09000004.json"], raw_manifest=manifest,
    )
    assert any("not in trusted raw/manifest.json" in r for r in html_reasons)

    # Scope/traversal/SHA checks
    assert "outside the PR scope" in raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest=manifest, allowed_lpas={"E09000006"})["error"]
    assert raw_reader.read_raw_page_tool("E09000099", 1, raw_manifest=manifest)["ok"] is False
    assert raw_reader.read_raw_page_tool("../etc", 1, raw_manifest=manifest)["ok"] is False
    bad_res = raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest={"E09000004": {**manifest["E09000004"], "sha256": "f" * 64}})
    assert bad_res["ok"] is False and "SHA-256 verification FAILED" in bad_res["error"]

    # Upfront extracts + URL mismatch
    diff_text = _git_modified("parsed/E09000006.json", '"page_number": 2', '"source_url": "https://www.bromley.gov.uk/ifs.docx", "page_number": 2, "amount_gbp": 476382.28')
    req = review_app.ReviewRequest(**{**SAMPLE_PAYLOAD, "changed_files": ["parsed/E09000006.json"], "diff": diff_text, "raw_manifest": manifest, "raw_manifest_status": "trusted_main"})
    prompt, _ = review_app._build_user_prompt(req, 120000)
    assert "Review UTC Date:" in prompt and "Trusted Primary Source Extracts" in prompt and "£476,382.28" in prompt

    mismatch_diff = (
        "diff --git a/parsed/E09000006.json b/parsed/E09000006.json\n--- a/parsed/E09000006.json\n+++ b/parsed/E09000006.json\n@@ -1,1 +1,2 @@\n"
        ' {"source_url": "https://www.bromley.gov.uk/ifs.docx", "page_number": 2}\n'
        '+{"source_url": "https://www.bromley.gov.uk/different-appendix.pdf", "page_number": 2}\n'
    )
    md, _, _, reasons = raw_reader.build_upfront_extracts(mismatch_diff, ["parsed/E09000006.json"], raw_manifest=manifest)
    assert "SOURCE_URL_MISMATCH" in md and any("not in trusted raw/manifest.json" in r for r in reasons)

    # Scoped geocode + rev-order URL
    mixed_geo = _git_modified("data/geocode_cache.json", '"nom:E09000028:a": {}', '"nom:E09000028:b": {}') + _git_modified("docs/notes.md", "a", "nom:E09000004:x")
    assert raw_reader.extract_pr_lpa_scope(["data/geocode_cache.json", "docs/notes.md"], mixed_geo) == {"E09000028"}
    _, _, rev_ev, rev_reasons = raw_reader.build_upfront_extracts(
        _git_modified("parsed/E09000006.json", '"page_number": 2', '{"page_number": 2, "source_url": "https://www.bromley.gov.uk/wrong.docx"}'),
        ["parsed/E09000006.json"], raw_manifest=manifest,
    )
    assert "E09000006" not in rev_ev and any("not in trusted raw/manifest.json" in r for r in rev_reasons)
    assert raw_reader._url_match_status("https://any.example/a.pdf", {"status": "downloaded"})[0] is False

    # Bounded caches
    monkeypatch.setattr(raw_reader, "MAX_CACHE_BYTES", 10)
    monkeypatch.setattr(raw_reader, "MAX_DIGEST_CACHE_ENTRIES", 2)
    raw_reader.clear_cache()
    assert raw_reader.read_raw_page_tool("E09000004", 1, raw_manifest=manifest)["ok"] is True and len(raw_reader._DOC_CACHE) == 0
    for idx in range(5):
        raw_reader._put_dcache((f"/raw/f{idx}", 1, idx, idx), "a" * 64)
    assert len(raw_reader._DIGEST_CACHE) == 2


def test_raw_tool_loop_and_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from review_agent import raw_reader

    raw_reader.clear_cache()
    raw_root, manifest = _mk_html_corpus(tmp_path, "E09000004", "<main><h2>Table 10</h2><p>Traffic Sensors 39,700</p></main>", "https://www.bexley.gov.uk/ifs")
    monkeypatch.setenv("RAW_DIR", str(raw_root))
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")

    tool_resp = {
        "status": "completed", "incomplete_details": None, "error": None,
        "output": [{"type": "function_call", "status": "completed", "call_id": "call_1", "name": "search_raw_text", "arguments": jsonlib.dumps({"lpa_code": "E09000004", "query": "39,700", "max_matches": 3})}],
        "usage": {"input_tokens": 50, "output_tokens": 10},
    }
    seen = _mock_openai_seq(monkeypatch, [tool_resp, _responses_envelope(CLEAN_ANALYSIS)])
    payload = {**SAMPLE_PAYLOAD, "changed_files": ["parsed/E09000004.json"], "diff": _git_modified("parsed/E09000004.json"), "raw_manifest": manifest, "raw_manifest_status": "trusted_main"}
    resp = _post_review(payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["raw_tool_calls"] == 1 and data["blocking"] is False and len(seen) == 2
    assert seen[0]["json"]["store"] is False and seen[0]["json"]["tools"] == raw_reader.RAW_TOOLS
    tool_outputs = [item for item in seen[1]["json"]["input"] if item.get("type") == "function_call_output"]
    assert len(tool_outputs) == 1 and "39,700" in tool_outputs[0]["output"]

    # Budget exhaustion fails closed
    seen = _mock_openai_seq(monkeypatch, [tool_resp, _responses_envelope(CLEAN_ANALYSIS)])
    monkeypatch.setenv("MAX_TOOL_ROUNDS", "0")
    resp_budget = _post_review(payload)
    assert resp_budget.status_code == 200 and resp_budget.json()["raw_tool_calls"] == 0 and resp_budget.json()["blocking"] is True
    assert any("tool budget exhausted" in n.lower() for n in resp_budget.json()["guardrail_notes"])
    assert "tools" not in seen[1]["json"]

    # Docs PR has no tools
    monkeypatch.delenv("MAX_TOOL_ROUNDS", raising=False)
    docs_calls = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    assert _post_review({**payload, "changed_files": ["docs/notes.md"], "diff": _git_modified("docs/notes.md")}).status_code == 200
    assert "tools" not in docs_calls[0]["json"]

    # Repeat tool call -> 502
    _mock_openai_seq(monkeypatch, [tool_resp, tool_resp])
    monkeypatch.setenv("MAX_TOOL_ROUNDS", "0")
    assert _post_review(payload).status_code == 502


def test_tiered_routing_luna_sol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    for k in ("TIERED_REVIEW_ENABLED", "OPENAI_FAST_MODEL", "OPENAI_ESCALATION_MODEL", "OPENAI_FAST_REASONING_EFFORT", "OPENAI_ESCALATION_REASONING_EFFORT"):
        monkeypatch.delenv(k, raising=False)

    # 1. Clean luna pass
    calls = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    docs_payload = {**SAMPLE_PAYLOAD, "changed_files": ["docs/notes.md"], "diff": _git_modified("docs/notes.md")}
    resp = _post_review(docs_payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["model"] == "gpt-6-luna" and data["review_tier"] == "fast" and data["models_invoked"] == ["gpt-6-luna"] and data["blocking"] is False
    assert [c["json"]["model"] for c in calls] == ["gpt-6-luna"]

    # 2. Escalate unconfirmed
    seq_calls = _mock_openai_seq(monkeypatch, [_responses_envelope(jsonlib.dumps({"findings": [_finding("P1", "docs/notes.md")]})), _responses_envelope(CLEAN_ANALYSIS)])
    esc_data = _post_review(docs_payload).json()
    assert esc_data["model"] == "gpt-6.1-terra" and esc_data["review_tier"] == "escalated_on_blocker" and esc_data["models_invoked"] == ["gpt-6-luna", "gpt-6.1-terra"]
    assert esc_data["blocking"] is True and "unconfirmed" in esc_data["routing_reason"]
    assert any("human adjudication" in n for n in esc_data["guardrail_notes"])
    assert "First-Pass Review Findings To Adjudicate" in seq_calls[1]["json"]["input"][1]["content"]
    assert "[Unconfirmed fast-pass (gpt-6-luna)]" in esc_data["markdown"]
    assert [c["json"]["model"] for c in seq_calls] == ["gpt-6-luna", "gpt-6.1-terra"]
    assert [c["json"]["reasoning"] for c in seq_calls] == [{"effort": "high"}, {"effort": "medium"}]

    # 2b. Same-file partial unconfirmed
    _mock_openai_seq(monkeypatch, [
        _responses_envelope(jsonlib.dumps({"findings": [{"severity": "P0", "path": "docs/notes.md", "title": "SQL injection in query builder", "evidence": "f-string", "reason": "RCE"}]})),
        _responses_envelope(jsonlib.dumps({"findings": [{"severity": "P1", "path": "docs/notes.md", "title": "Stale README badge count", "evidence": "badge", "reason": "mismatch"}]})),
    ])
    partial_data = _post_review(docs_payload).json()
    assert partial_data["blocking"] is True and "partial_unconfirmed" in partial_data["routing_reason"]
    assert "[Unconfirmed fast-pass (gpt-6-luna)] SQL injection in query builder" in partial_data["markdown"] and "Stale README badge count" in partial_data["markdown"]

    # 3. Direct sol escalation
    for hs_path in ("parsed/E09000028.json", "data/foi_drafts/E09000007_foi_draft.txt", "SECURITY.md", "docs/privacy-policy.md", "api/main.py"):
        calls3 = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
        dir_data = _post_review({**SAMPLE_PAYLOAD, "changed_files": [hs_path], "diff": _git_modified(hs_path)}).json()
        assert dir_data["review_tier"] == "escalated_direct" and dir_data["models_invoked"] == ["gpt-6.1-terra"]
        assert [c["json"]["model"] for c in calls3] == ["gpt-6.1-terra"] and [c["json"]["reasoning"] for c in calls3] == [{"effort": "medium"}]

    # 4. Tiered disabled
    monkeypatch.setenv("TIERED_REVIEW_ENABLED", "false")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6.1-terra")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "high")
    calls4 = _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    assert _post_review(docs_payload).json()["review_tier"] == "single"
    assert calls4[0]["json"]["model"] == "gpt-6.1-terra" and calls4[0]["json"]["reasoning"] == {"effort": "high"}


def test_routing_normalization_and_utc_iso_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    import re
    monkeypatch.setenv("TIERED_REVIEW_ENABLED", "true")
    for path in (
        r"PARSED\E09000028.json", "./DATA/summary.csv", "docs/../parsed/E09000001.json",
        "web/FOI_template.md", "docs/Privacy-Notice.md", "docs/Terms.md", "AGENTS.md",
        "services/Dockerfile", "api/auth_utils.py", "api/crypto_helpers.py",
    ):
        model, effort, tier, _ = review_app._select_initial_model([path])
        assert (model, effort, tier) == ("gpt-6.1-terra", "medium", "escalated_direct"), path
    prompt, _ = review_app._build_user_prompt(
        review_app.ReviewRequest(**{**SAMPLE_PAYLOAD, "changed_files": ["docs/notes.md"], "diff": _git_modified("docs/notes.md")}),
        100_000, raw_extracts="",
    )
    assert re.search(r"Review UTC Date: `\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z`", prompt)


def test_unexpected_file_untrusted_manifest_and_html_locator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from review_agent import raw_reader
    raw_reader.clear_cache()
    html_dir = tmp_path / "E09000006"
    html_dir.mkdir()
    html_file = html_dir / "ifs.html"
    html_bytes = b"<html><body><main><h1>CIL Summary</h1><p>Receipts \xc2\xa3100,000</p></main></body></html>"
    html_file.write_bytes(html_bytes)
    sha = hashlib.sha256(html_bytes).hexdigest()
    manifest = {"E09000006": {"lpa_name": "Bromley", "url": "https://example.org/ifs", "status": "downloaded", "file_type": "html", "sha256": sha, "local_path": "raw/E09000006/ifs.html"}}
    (tmp_path / "manifest.json").write_text(jsonlib.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("RAW_DIR", str(tmp_path))
    monkeypatch.setenv("RAW_REQUIRE_MOUNT", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123")
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)

    # list_raw_manifest verifies digest even before read_raw_page
    m_res = raw_reader.list_raw_manifest_tool("E09000006", manifest, allowed_lpas={"E09000006"})
    assert m_res["ok"] and m_res["entries"][0]["sha256_verified"] is True

    # HTML read/extract uses unpaginated section locator + filename + digest
    p_res = raw_reader.read_raw_page_tool("E09000006", 1, manifest, allowed_lpas={"E09000006"})
    assert p_res["ok"] and p_res["paginated"] is False and p_res["locator_type"] == "html_section"
    assert p_res["filename"] == "raw/E09000006/ifs.html" and p_res["sha256"] == sha
    diff_html = _git_modified("parsed/E09000006.json", '"page_number": 1', '"page_number": 1, "source_url": "https://example.org/ifs"')
    ext, _, _, reasons = raw_reader.build_upfront_extracts(diff_html, ["parsed/E09000006.json"], manifest, allow_mounted_fallback=False)
    assert "unpaginated" in ext and "raw/E09000006/ifs.html" in ext and "p.1/" not in ext and not reasons

    # not_supplied must NOT fall back to unverified mounted manifest.json
    _mock_openai(monkeypatch, 200, _responses_envelope(CLEAN_ANALYSIS))
    ns_resp = _post_review({**SAMPLE_PAYLOAD, "changed_files": ["parsed/E09000006.json"], "diff": diff_html, "raw_manifest": None, "raw_manifest_status": "not_supplied"}).json()
    assert ns_resp["blocking"] is True and any("unverified fallback" in n for n in ns_resp["guardrail_notes"])

    # Unexpected file in /raw fails closed on /health (503) and blocks extract verification
    (html_dir / "rogue.pdf").write_bytes(b"unexpected")
    client = TestClient(review_app.app)
    health_resp = client.get("/health")
    assert health_resp.status_code == 503 and "E09000006/rogue.pdf" in health_resp.json()["raw_unexpected_files"]
    ext2, _, _, reasons2 = raw_reader.build_upfront_extracts(diff_html, ["parsed/E09000006.json"], manifest, allow_mounted_fallback=False)
    assert any("Unexpected file(s)" in r for r in reasons2) and "UNEXPECTED_FILES_IN_RAW" in ext2


def test_lossless_diff_chunking_merges_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123")
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("TIERED_REVIEW_ENABLED", "true")
    monkeypatch.setenv("REVIEW_CHUNK_MAX_CHARS", "350")
    monkeypatch.setenv("MAX_DIFF_CHUNKS", "10")
    d1 = _git_modified("docs/a.md", "alpha " * 20, "alpha_new " * 20)
    d2 = _git_modified("docs/b.md", "beta " * 20, "beta_new " * 20)
    full_diff = d1 + d2
    chunks, err = review_app._split_diff_lossless(full_diff, 450)
    assert err is None and len(chunks) == 2
    assert all(len(c) <= 450 for c in chunks)
    joined = "\n".join(chunks)
    assert "alpha_new" in joined and "beta_new" in joined

    # Chunk 1 clean (Luna), Chunk 2 P1 (Luna -> Sol runs across ALL chunks), findings preserved & model_efforts reported
    monkeypatch.setenv("REVIEW_CHUNK_MAX_CHARS", "450")
    _mock_openai_seq(monkeypatch, [
        _responses_envelope(CLEAN_ANALYSIS),
        _responses_envelope(jsonlib.dumps({"findings": [{"severity": "P1", "path": "docs/b.md", "title": "Misleading claim in chunk 2", "evidence": "beta_new", "reason": "unverified"}]})),
        _responses_envelope(CLEAN_ANALYSIS),
        _responses_envelope(jsonlib.dumps({"findings": [{"severity": "P1", "path": "docs/b.md", "title": "[FP-1] Misleading claim in chunk 2", "evidence": "beta_new", "reason": "confirmed"}]})),
    ])
    payload = {**SAMPLE_PAYLOAD, "changed_files": ["docs/a.md", "docs/b.md"], "diff": full_diff, "diff_truncated": False}
    data = _post_review(payload).json()
    assert data["chunks_total"] == 2 and data["chunks_reviewed"] == 2 and data["blocking"] is True
    assert data["model_efforts"] == [{"model": "gpt-6-luna", "reasoning_effort": "high"}, {"model": "gpt-6.1-terra", "reasoning_effort": "medium"}]
    assert "Misleading claim in chunk 2" in data["markdown"]

    # Failed escalation (HTTP 500 from Sol) preserves Luna P1 blockers in blocking structured review
    docs_1 = {**SAMPLE_PAYLOAD, "changed_files": ["docs/a.md"], "diff": d1, "diff_truncated": False}
    monkeypatch.setattr(httpx.AsyncClient, "post", _seq_with_status_body([(200, _responses_envelope(jsonlib.dumps({"findings": [{"severity": "P1", "path": "docs/a.md", "title": "Luna blocker kept", "evidence": "alpha_new", "reason": "bad"}]}))), (500, {"error": "boom"})]))
    esc_fail = _post_review(docs_1)
    assert esc_fail.status_code == 200 and esc_fail.json()["blocking"] is True
    assert "Luna blocker kept" in esc_fail.json()["markdown"] and any("Escalation to gpt-6.1-terra failed" in n for n in esc_fail.json()["guardrail_notes"])

    # If chunk 2 primary review fails (HTTP 500), entire review fails closed (HTTP 502)
    monkeypatch.setattr(httpx.AsyncClient, "post", _seq_with_status(200, 500))
    assert _post_review(payload).status_code == 502


def _seq_with_status_body(items: list[tuple[int, dict[str, Any]]]) -> Any:
    it = iter(items)
    async def _fake_post(self: Any, url: str, **kwargs: Any) -> httpx.Response:
        code, body = next(it)
        return httpx.Response(code, json=body, request=httpx.Request("POST", url))
    return _fake_post


def _seq_with_status(first_code: int, second_code: int) -> Any:
    codes = iter([first_code, second_code])
    async def _fake_post(self: Any, url: str, **kwargs: Any) -> httpx.Response:
        code = next(codes)
        body = _responses_envelope(CLEAN_ANALYSIS) if code == 200 else {"error": "boom"}
        return httpx.Response(code, json=body, request=httpx.Request("POST", url))
    return _fake_post


def test_pdf_limit_reached_falls_back_to_pdfplumber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pdfplumber
    import pypdf
    from pypdf.errors import LimitReachedError
    from review_agent import raw_reader

    class FakePyPdfPage:
        def extract_text(self) -> str:
            raise LimitReachedError("Reached maximum number of tokens per stream.")

    class FakePyPdfReader:
        def __init__(self, _stream: Any) -> None:
            self.pages = [FakePyPdfPage()]

    class FakePlumberPage:
        def extract_text(self) -> str:
            return "Fallback map page text 2186 chars"

    class FakePlumberPdf:
        pages = [FakePlumberPage()]

        def close(self) -> None:
            pass

    monkeypatch.setattr(pypdf, "PdfReader", FakePyPdfReader)
    monkeypatch.setattr(pdfplumber, "open", lambda _s: FakePlumberPdf())
    pages, trunc = raw_reader._pdf_pages(b"%PDF-fake")
    assert pages == ["Fallback map page text 2186 chars"] and trunc is False


def test_workflow_does_not_truncate_diff_at_200k() -> None:
    wf_text = (REPO_ROOT / ".github" / "workflows" / "adversarial_review.yml").read_text(encoding="utf-8")
    assert "if len(diff_text) > 200000:" not in wf_text
    assert "if len(diff_text) > 120000:" not in wf_text
    assert "model_efforts" in wf_text and "chunks_reviewed" in wf_text


def _chat_completion_envelope(text: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text, "reasoning_content": "checked diff"},
            }
        ],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "total_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 80},
        },
    }
    payload.update(extra)
    return payload


def _mock_vertex_seq(
    monkeypatch: pytest.MonkeyPatch,
    bodies: list[dict[str, Any]],
    *,
    status_code: int = 200,
    metadata_token: str = "gcp-test-token",
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    review_app._VERTEX_TOKEN_CACHE["token"] = ""
    review_app._VERTEX_TOKEN_CACHE["expires_at"] = 0.0

    class _VertexAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _VertexAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def get(self, url: str, headers: dict[str, str], **kwargs: Any) -> httpx.Response:
            calls.append({"method": "GET", "url": url, "headers": headers})
            return httpx.Response(200, json={"access_token": metadata_token, "expires_in": 3600})

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            calls.append({"method": "POST", "url": url, "headers": headers, "json": json})
            post_idx = sum(1 for c in calls if c["method"] == "POST") - 1
            return httpx.Response(status_code, json=bodies[min(post_idx, len(bodies) - 1)])

    monkeypatch.setattr(review_app.httpx, "AsyncClient", _VertexAsyncClient)
    return calls


def test_vertex_maas_health_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("REVIEW_PROVIDER", "vertex_maas")
    monkeypatch.setenv("VERTEX_PROJECT_ID", "london-ifs-tracker-prod")
    monkeypatch.setenv("VERTEX_LOCATION", "global")
    monkeypatch.delenv("VERTEX_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    resp = TestClient(review_app.app).get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["provider"] == "vertex_maas"
    assert data["model"] == "deepseek-ai/deepseek-v4.1-flash-1017-maas"
    assert data["vertex_project_configured"] is True
    assert data["vertex_location"] == "global"

    # Invalid project ID fails closed with 503
    monkeypatch.setenv("VERTEX_PROJECT_ID", "BAD_PROJECT/../oops")
    r_bad = _post_review(SAMPLE_PAYLOAD)
    assert r_bad.status_code == 503


def test_vertex_maas_review_clean_and_metadata_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("REVIEW_PROVIDER", "vertex_maas")
    monkeypatch.setenv("VERTEX_PROJECT_ID", "london-ifs-tracker-prod")
    monkeypatch.setenv("VERTEX_LOCATION", "global")
    monkeypatch.setenv("VERTEX_REASONING_EFFORT", "medium")
    monkeypatch.delenv("VERTEX_ACCESS_TOKEN", raising=False)

    calls = _mock_vertex_seq(monkeypatch, [_chat_completion_envelope(CLEAN_ANALYSIS)])
    code_payload = {
        **SAMPLE_PAYLOAD,
        "changed_files": ["scripts/helper.py"],
        "diff": _git_modified("scripts/helper.py", "x = 1", "x = 2"),
    }
    resp = _post_review(code_payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["verdict"] == "PASS_WITH_NO_BLOCKERS"
    assert body["blocking"] is False
    assert body["model"] == "deepseek-ai/deepseek-v4.1-flash-1017-maas"
    assert body["usage"]["prompt_tokens"] == 120
    assert body["usage"]["cached_tokens"] == 80

    get_calls = [c for c in calls if c["method"] == "GET"]
    post_calls = [c for c in calls if c["method"] == "POST"]
    assert len(get_calls) == 1
    assert get_calls[0]["headers"]["Metadata-Flavor"] == "Google"
    assert len(post_calls) == 1
    assert post_calls[0]["url"] == (
        "https://aiplatform.googleapis.com/v1/projects/london-ifs-tracker-prod"
        "/locations/global/endpoints/openapi/chat/completions"
    )
    assert post_calls[0]["headers"]["Authorization"] == "Bearer gcp-test-token"
    sent = post_calls[0]["json"]
    assert sent["model"] == "deepseek-ai/deepseek-v4.1-flash-1017-maas"
    assert sent["reasoning_effort"] == "medium"
    assert sent["response_format"]["type"] == "json_schema"
    assert sent["response_format"]["json_schema"]["strict"] is True


def test_vertex_maas_tool_call_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw_root, manifest = _mk_html_corpus(tmp_path, "E09000028", "<html><body><h2>Section 1</h2><p>Mandela Way 249900</p></body></html>")
    monkeypatch.setenv("RAW_DIR", str(raw_root))
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("REVIEW_PROVIDER", "vertex_maas")
    monkeypatch.setenv("VERTEX_PROJECT_ID", "london-ifs-tracker-prod")
    monkeypatch.setenv("VERTEX_ACCESS_TOKEN", "static-token")

    tool_turn = {
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "read_raw_page",
                                "arguments": jsonlib.dumps({"lpa_code": "E09000028", "page": 1}),
                            },
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
    }
    final_turn = _chat_completion_envelope(CLEAN_ANALYSIS)
    calls = _mock_vertex_seq(monkeypatch, [tool_turn, final_turn])

    payload = {**SAMPLE_PAYLOAD, "raw_manifest": manifest, "raw_manifest_status": "trusted_main"}
    resp = _post_review(payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["verdict"] == "PASS_WITH_NO_BLOCKERS"
    assert body["raw_tool_calls"] == 1
    post_calls = [c for c in calls if c["method"] == "POST"]
    assert len(post_calls) == 2
    assert post_calls[1]["json"]["messages"][-1]["role"] == "tool"
    assert post_calls[1]["json"]["messages"][-1]["tool_call_id"] == "call_1"


@pytest.mark.parametrize(
    "bad_envelope",
    [
        {"choices": [{"index": 0, "finish_reason": "length", "message": {"role": "assistant", "content": CLEAN_ANALYSIS}}]},
        {"error": {"message": "boom"}, "choices": []},
        {"choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": []}}]},
    ],
)
def test_vertex_maas_rejects_bad_envelopes(monkeypatch: pytest.MonkeyPatch, bad_envelope: dict[str, Any]) -> None:
    monkeypatch.setenv("REVIEW_HMAC_SECRET", SECRET)
    monkeypatch.setenv("REVIEW_PROVIDER", "vertex_maas")
    monkeypatch.setenv("VERTEX_PROJECT_ID", "london-ifs-tracker-prod")
    monkeypatch.setenv("VERTEX_ACCESS_TOKEN", "static-token")
    _mock_vertex_seq(monkeypatch, [bad_envelope])

    code_payload = {
        **SAMPLE_PAYLOAD,
        "changed_files": ["scripts/helper.py"],
        "diff": _git_modified("scripts/helper.py", "x = 1", "x = 2"),
    }
    resp = _post_review(code_payload)
    assert resp.status_code == 502
