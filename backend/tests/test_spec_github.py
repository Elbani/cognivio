"""GitHub App integration, with every GitHub call stubbed at github_request."""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from app.core.config import settings
from app.specs import github_app, verifier
from tests.test_specs_api import OPENSPEC_FILES, _key

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]


@pytest.fixture(autouse=True)
def server_admin(monkeypatch):
    """Linking a GitHub App installation is for administrators of the server."""
    monkeypatch.setattr(settings, "admin_emails", "test@example.com")


SECRET = "whsec-test"


@pytest.fixture
def github_stub(monkeypatch):
    """Records outbound GitHub calls and answers them with canned data."""
    calls: list[dict] = []

    async def fake_request(method, url, token, json=None, accept=None):
        calls.append({"method": method, "url": url, "json": json})
        if url.startswith("/app/installations/"):
            return {"token": "ghs_test", "expires_at": "2999-01-01T00:00:00Z"}
        if url.startswith("/repos/") and url.endswith("/check-runs") and method == "POST":
            return {"id": 555}
        if "/check-runs/" in url and method == "PATCH":
            return {"id": 555}
        if url.startswith("/repos/") and "/pulls/" in url and url.endswith("/files?per_page=100&page=1"):
            return [{"filename": "backend/app/api/auth.py", "status": "modified", "patch": "@@ -1 +1 @@\n-return 401\n+return 403"}]
        if url.startswith("/repos/") and "/pulls/" in url:
            return {"number": 42, "title": "Change expiry status", "body": "Return 403", "head": {"sha": "abc123", "ref": "feat"}}
        if url.startswith("/repos/"):
            return {"full_name": "acme/app"}
        return {}

    monkeypatch.setattr(github_app, "github_request", fake_request)
    monkeypatch.setattr(settings, "github_app_id", "12345")
    monkeypatch.setattr(settings, "github_app_private_key", "unused-with-stub")
    monkeypatch.setattr(settings, "github_webhook_secret", SECRET)
    monkeypatch.setattr(github_app, "app_jwt", lambda: "jwt-stub")
    github_app._token_cache.clear()
    return calls


def _signed(body: dict) -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Hub-Signature-256": sig, "Content-Type": "application/json"}


def test_parse_pr_ref() -> None:
    assert github_app.parse_pr_ref("acme/app#42") == ("acme/app", 42)
    assert github_app.parse_pr_ref("https://github.com/acme/app/pull/42") == ("acme/app", 42)
    assert github_app.parse_pr_ref("https://github.com/acme/app/pull/42/") == ("acme/app", 42)
    assert github_app.parse_pr_ref("not a ref") is None
    assert github_app.parse_pr_ref(None) is None


def test_render_check_output_caps_flags() -> None:
    evidence = [{"requirementKey": f"g/r{i}", "verdict": "contradicted", "criterion": "c", "evidence": "e", "files": ["a.py"]} for i in range(5)]
    evidence.append({"requirementKey": "g/ok", "verdict": "satisfied", "files": []})
    out = github_app.render_check_output(evidence, [{"key": "g/u", "title": "U"}], [], flag_cap=3, base_url="https://x.test")
    assert out["title"] == "5 requirement(s) contradicted"
    assert out["summary"] == "5 contradicted, 1 satisfied, 1 uncovered"
    assert out["text"].count("❌") == 3
    assert "3 more flag(s) not shown" in out["text"]
    assert "`g/ok`" in out["text"]
    assert "https://x.test/app?view=review" in out["text"]

    actions = github_app.check_actions([{"_id": "0123456789abcdef01234567", "requirementKey": "g/r0"}])
    assert [a["identifier"] for a in actions] == ["cr:89abcdef01234567", "sr:89abcdef01234567"]
    assert all(len(a["identifier"]) <= 20 and len(a["label"]) <= 20 and len(a["description"]) <= 40 for a in actions)
    assert github_app.parse_action_identifier("sr:89abcdef01234567") == ("spec_right", "89abcdef01234567")
    assert github_app.parse_action_identifier("nope") is None


async def test_webhook_rejects_bad_signature(client, github_stub) -> None:
    r = await client.post("/api/integrations/github/webhook", content=b"{}", headers={"X-Hub-Signature-256": "sha256=bad", "X-GitHub-Event": "pull_request"})
    assert r.status_code == 401


async def _link(client, auth_headers, tid):
    r = await client.put(f"/api/teams/{tid}/github", json={"installationId": 77, "repoFullName": "acme/app", "flagCap": 5}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["linked"] is True and r.json()["repoFullName"] == "acme/app"


async def test_pr_webhook_creates_queued_check_then_verdicts_complete_it(client, auth_headers, workspace, github_stub) -> None:
    tid = workspace["team_id"]
    await _link(client, auth_headers, tid)
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)

    raw, headers = _signed({"action": "opened", "repository": {"full_name": "acme/app"}, "pull_request": {"number": 42, "head": {"sha": "abc123"}}})
    r = await client.post("/api/integrations/github/webhook", content=raw, headers={**headers, "X-GitHub-Event": "pull_request"})
    assert r.status_code == 200 and r.json()["queued"] is True and r.json()["serverVerify"] is False
    queued = next(c for c in github_stub if c["url"] == "/repos/acme/app/check-runs")
    assert queued["json"]["status"] == "queued" and queued["json"]["head_sha"] == "abc123"

    rec = await client.post(f"/api/v1/teams/{tid}/verifications", json={
        "ref": {"pr": "acme/app#42"}, "changedFiles": ["backend/app/api/auth.py"],
        "results": [{"key": "auth/session-expiry", "verdict": "contradicted", "criterion": "returns 401", "evidence": "now 403", "files": ["backend/app/api/auth.py"]}],
    }, headers=H)
    assert rec.status_code == 201, rec.text
    check = rec.json()["githubCheck"]
    assert check["conclusion"] == "failure" and check["checkRunId"] == 555
    patch = next(c for c in github_stub if c["method"] == "PATCH")
    assert patch["url"] == "/repos/acme/app/check-runs/555"
    assert patch["json"]["conclusion"] == "failure"
    assert [a["label"] for a in patch["json"]["actions"]] == ["Code is right", "Spec is right"]
    assert "auth/session-expiry" in patch["json"]["output"]["text"]

    checks = (await client.get(f"/api/teams/{tid}/github/checks", headers=auth_headers)).json()["checks"]
    assert checks[0]["prNumber"] == 42 and checks[0]["conclusion"] == "failure"

    # The reviewer clicks "Spec is right" on the check run.
    ident = patch["json"]["actions"][1]["identifier"]
    raw, headers = _signed({"action": "requested_action", "requested_action": {"identifier": ident},
                            "repository": {"full_name": "acme/app"}, "sender": {"login": "reviewer"}})
    r = await client.post("/api/integrations/github/webhook", content=raw, headers={**headers, "X-GitHub-Event": "check_run"})
    assert r.status_code == 200 and r.json()["resolved"] == "spec_right"
    rows = (await client.get(f"/api/teams/{tid}/reconciliations", headers=auth_headers)).json()["reconciliations"]
    assert rows[0]["status"] == "spec_right" and rows[0]["resolvedBy"] == "github:reviewer"


async def test_server_side_verify_records_and_completes(client, auth_headers, workspace, github_stub, monkeypatch) -> None:
    tid = workspace["team_id"]
    await _link(client, auth_headers, tid)
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)

    llm = await client.put(f"/api/orgs/{workspace['org_id']}/llm", json={"apiKey": "sk-ant-test-key-1234", "model": "claude-opus-5"}, headers=auth_headers)
    assert llm.status_code == 200 and llm.json()["configured"] is True and llm.json()["keyHint"] == "1234"
    assert "apiKey" not in llm.json()

    seen: dict = {}

    async def fake_judge(cfg, requirements, files, title, body):
        seen["keys"] = [r["key"] for r in requirements]
        seen["files"] = files
        return [{"key": "auth/session-expiry", "verdict": "satisfied", "criterion": "401", "evidence": "unchanged", "files": ["backend/app/api/auth.py"]}]

    monkeypatch.setattr(verifier, "judge_diff", fake_judge)
    r = await client.post(f"/api/teams/{tid}/specs/verify-pr", json={"pr": "acme/app#42"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recorded"] == 1 and body["check"]["conclusion"] == "success"
    assert seen["keys"][0] == "auth/session-expiry" and seen["files"][0]["filename"] == "backend/app/api/auth.py"
    ev = (await client.get(f"/api/teams/{tid}/requirements/auth/session-expiry/evidence", headers=auth_headers)).json()["evidence"]
    assert ev[0]["actor"] == "server"

    # Webhook with autoVerify on schedules the same path.
    await client.put(f"/api/teams/{tid}/github", json={"installationId": 77, "repoFullName": "acme/app", "autoVerify": True}, headers=auth_headers)
    raw, headers = _signed({"action": "synchronize", "repository": {"full_name": "acme/app"}, "pull_request": {"number": 42, "head": {"sha": "def456"}}})
    r = await client.post("/api/integrations/github/webhook", content=raw, headers={**headers, "X-GitHub-Event": "pull_request"})
    assert r.json()["serverVerify"] is True

    # Removing the key disables it.
    assert (await client.delete(f"/api/orgs/{workspace['org_id']}/llm", headers=auth_headers)).status_code == 204
    assert (await client.get(f"/api/orgs/{workspace['org_id']}/llm", headers=auth_headers)).json()["configured"] is False


async def test_github_link_requires_app_and_admin(client, auth_headers, workspace, monkeypatch) -> None:
    monkeypatch.setattr(settings, "github_app_id", "")
    r = await client.put(f"/api/teams/{workspace['team_id']}/github", json={"installationId": 1, "repoFullName": "a/b"}, headers=auth_headers)
    assert r.status_code == 400
    status = (await client.get(f"/api/teams/{workspace['team_id']}/github", headers=auth_headers)).json()
    assert status == {"appConfigured": False, "appSlug": None, "linked": False, "links": []}


async def test_tracker_webhook_config_and_notify(client, auth_headers, workspace, monkeypatch) -> None:
    tid = workspace["team_id"]
    sent: list[dict] = []

    class FakeResp:
        status_code = 200

    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, content=None, headers=None):
            sent.append({"url": url, "body": json.loads(content), "headers": headers})
            return FakeResp()

    from app.specs import hooks
    monkeypatch.setattr(hooks.httpx, "AsyncClient", FakeClient)

    r = await client.put(f"/api/teams/{tid}/tracker", json={"webhookUrl": "https://hooks.example.test/x", "secret": "s3cret"}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["hasSecret"] is True
    t = await client.post(f"/api/teams/{tid}/tracker/test", headers=auth_headers)
    assert t.status_code == 200
    assert sent[0]["url"] == "https://hooks.example.test/x"
    assert sent[0]["body"]["event"] == "test"
    assert sent[0]["headers"]["X-Cognivio-Signature"].startswith("sha256=")
    bad = await client.put(f"/api/teams/{tid}/tracker", json={"webhookUrl": "http://insecure.test"}, headers=auth_headers)
    assert bad.status_code == 422
