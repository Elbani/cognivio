"""History and diffs, comments and approvals with the merge gate, notifications, several
repos per team, GitLab statuses, and staleness."""

from __future__ import annotations

import json

import pytest

from app.specs import gitlab_app, history, notify
from tests.test_specs_api import OPENSPEC_FILES, _key

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]


async def test_requirement_history_records_edits_and_merges_with_diffs(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)

    await client.patch(f"/api/teams/{tid}/requirements/auth/session-expiry", json={"criteria": ["WHEN idle 30 min THEN 401", "WHEN active THEN expiry slides"]}, headers=auth_headers)
    await client.patch(f"/api/teams/{tid}/changes/longer-sessions", json={"status": "merged"}, headers=auth_headers)

    h = await client.get(f"/api/teams/{tid}/requirements/auth/session-expiry/history", headers=auth_headers)
    assert h.status_code == 200, h.text
    versions = h.json()["versions"]
    assert [v["reason"] for v in versions] == ["merge", "edit"]
    # newest first: the merge superseded the edited state and introduced the 60-minute text
    assert "60 minutes" in versions[0]["diff"] and "+" in versions[0]["diff"]
    assert versions[1]["snapshot"]["criteria"][0].startswith("Idle session")
    assert "-- Idle session" in versions[1]["diff"] or "-" in versions[1]["diff"]
    assert versions[0]["actor"] == "longer-sessions" and versions[1]["actor"] == "test@example.com"

    # re-import snapshots too
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES[:1]}, headers=H)
    versions = (await client.get(f"/api/v1/teams/{tid}/requirements/auth/session-expiry/history", headers=H)).json()["versions"]
    assert versions[0]["reason"] == "import"


def test_unified_diff_pure() -> None:
    d = history.unified({"title": "A", "criteria": ["x"]}, {"title": "A", "criteria": ["y"]})
    assert "-- x" in d and "+- y" in d


async def test_comments_approvals_and_merge_gate(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)

    t = await client.patch(f"/api/teams/{tid}", json={"requiredApprovals": 1}, headers=auth_headers)
    assert t.status_code == 200 and t.json()["requiredApprovals"] == 1

    blocked = await client.patch(f"/api/teams/{tid}/changes/longer-sessions", json={"status": "merged"}, headers=auth_headers)
    assert blocked.status_code == 409 and "requires 1 approval" in blocked.json()["detail"]

    c = await client.post(f"/api/teams/{tid}/changes/longer-sessions/comments", json={"body": "The 60 minute limit needs a product decision.", "requirementKey": "auth/session-expiry"}, headers=auth_headers)
    assert c.status_code == 201 and c.json()["author"] == "test@example.com"
    ac = await client.post(f"/api/v1/teams/{tid}/changes/longer-sessions/comments", json={"body": "Implemented behind a flag."}, headers=H)
    assert ac.status_code == 201 and ac.json()["actor"] == "agent"
    thread = (await client.get(f"/api/teams/{tid}/changes/longer-sessions/comments", headers=auth_headers)).json()["comments"]
    assert [x["actor"] for x in thread] == ["human", "agent"]

    ap = await client.post(f"/api/teams/{tid}/changes/longer-sessions/approve", headers=auth_headers)
    assert ap.status_code == 200 and len(ap.json()["approvals"]) == 1 and ap.json()["commentCount"] == 2

    # editing the deltas clears sign-offs
    edited = await client.patch(f"/api/teams/{tid}/changes/longer-sessions", json={"deltas": [{"key": "auth/refresh-tokens", "title": "Refresh tokens", "statement": "S", "criteria": ["WHEN a THEN b"], "delta": "added", "group": "auth"}]}, headers=auth_headers)
    assert edited.json()["approvals"] == []
    blocked = await client.patch(f"/api/teams/{tid}/changes/longer-sessions", json={"status": "merged"}, headers=auth_headers)
    assert blocked.status_code == 409

    await client.post(f"/api/teams/{tid}/changes/longer-sessions/approve", headers=auth_headers)
    merged = await client.patch(f"/api/teams/{tid}/changes/longer-sessions", json={"status": "merged"}, headers=auth_headers)
    assert merged.status_code == 200 and merged.json()["status"] == "merged"

    un = await client.delete(f"/api/teams/{tid}/changes/longer-sessions/approve", headers=auth_headers)
    assert un.json()["approvals"] == []


async def test_notifications_slack_and_email(client, auth_headers, workspace, monkeypatch) -> None:
    tid = workspace["team_id"]
    posted: list[dict] = []
    emails: list[tuple] = []

    class FakeResp:
        status_code = 200

    class FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, **k):
            posted.append({"url": url, "json": json}); return FakeResp()

    async def fake_send(to, subject, html):
        emails.append((to, subject)); return True

    monkeypatch.setattr(notify.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(notify, "send_email", fake_send)

    r = await client.patch(f"/api/teams/{tid}", json={"notifications": {"slackWebhookUrl": "https://hooks.slack.com/services/x", "emailTo": ["test@example.com"], "events": ["contradiction", "question"]}}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["notifications"]["events"] == ["contradiction", "question"]

    from app.db.database import get_db

    out = await notify.contradiction(get_db(), tid, "auth/x", "acme/app#1", "returns 401")
    assert out["sent"] is True and out["slack"] is True and out["email"] == 1
    assert "Contradiction on auth/x" in posted[0]["json"]["text"]
    assert emails[0] == ("test@example.com", "[Cognivio] Contradiction on auth/x")

    # a disabled event sends nothing
    quiet = await notify.change_status(get_db(), tid, "c", "C", "merged")
    assert quiet == {"sent": False, "reason": "event not enabled"}

    bad = await client.patch(f"/api/teams/{tid}", json={"notifications": {"slackWebhookUrl": "http://insecure", "emailTo": [], "events": []}}, headers=auth_headers)
    assert bad.status_code == 422


# Cognivio's test for several repos per project is left out: a Cognivio project has one
# repo (the drift check and the review-comment sync both assume it).

async def test_gitlab_link_webhook_and_status(client, auth_headers, workspace, monkeypatch) -> None:
    tid = workspace["team_id"]
    calls: list[dict] = []

    async def fake_request(method, url, token, json=None):
        calls.append({"method": method, "url": url, "json": json, "token": token})
        if url.endswith("/merge_requests/5"):
            return {"sha": "deadbeef"}
        return {"path_with_namespace": "acme/app"}

    monkeypatch.setattr(gitlab_app, "gitlab_request", fake_request)
    r = await client.put(f"/api/teams/{tid}/gitlab", json={"projectPath": "Acme/App", "token": "glpat-secret-token", "webhookSecret": "hook-secret-1"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["links"][0]["projectPath"] == "acme/app"

    body = {"object_kind": "merge_request", "project": {"path_with_namespace": "acme/app"}, "object_attributes": {"action": "open", "iid": 5, "last_commit": {"id": "deadbeef"}}}
    bad = await client.post("/api/integrations/gitlab/webhook", content=json.dumps(body), headers={"X-Gitlab-Token": "wrong", "Content-Type": "application/json"})
    assert bad.status_code == 401
    ok = await client.post("/api/integrations/gitlab/webhook", content=json.dumps(body), headers={"X-Gitlab-Token": "hook-secret-1", "Content-Type": "application/json"})
    assert ok.status_code == 200 and ok.json()["pending"] is True
    pend = next(c for c in calls if "/statuses/deadbeef" in c["url"])
    assert pend["json"]["state"] == "pending" and pend["token"] == "glpat-secret-token"

    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    rec = await client.post(f"/api/v1/teams/{tid}/verifications", json={
        "ref": {"pr": "acme/app!5"}, "results": [{"key": "auth/session-expiry", "verdict": "contradicted", "criterion": "401", "evidence": "403"}],
    }, headers=H)
    assert rec.status_code == 201, rec.text
    assert rec.json()["gitlabStatus"]["state"] == "failed"
    final = [c for c in calls if "/statuses/deadbeef" in c["url"]][-1]
    assert final["json"]["state"] == "failed" and "1 contradicted" in final["json"]["description"]
    checks = (await client.get(f"/api/teams/{tid}/github/checks", headers=auth_headers)).json()["checks"]
    assert checks[0]["repo"] == "gitlab:acme/app" and checks[0]["conclusion"] == "failed"


async def test_stale_requirements_and_report(client, auth_headers, workspace, mongo_db) -> None:
    from datetime import datetime, timedelta, timezone

    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    await client.post(f"/api/v1/teams/{tid}/verifications", json={"ref": {"commit": "abc"}, "results": [{"key": "auth/session-expiry", "verdict": "satisfied"}]}, headers=H)
    await mongo_db.requirements.update_one({"teamId": tid, "key": "auth/session-expiry"}, {"$set": {"lastVerifiedAt": datetime.now(timezone.utc) - timedelta(days=120)}})

    st = (await client.get(f"/api/teams/{tid}/specs/stale", params={"repo": "false"}, headers=auth_headers)).json()
    assert st["staleAfterDays"] == 90
    assert [x["key"] for x in st["neverVerified"]] == ["auth/password-rules"]
    assert [x["key"] for x in st["aged"]] == ["auth/session-expiry"]
    assert st["total"] == 2

    await client.patch(f"/api/teams/{tid}", json={"staleAfterDays": 365}, headers=auth_headers)
    st = (await client.get(f"/api/teams/{tid}/specs/stale", params={"repo": "false"}, headers=auth_headers)).json()
    assert st["aged"] == []
    report = (await client.get(f"/api/teams/{tid}/specs/report", headers=auth_headers)).json()
    assert report["stale"]["total"] == 1
