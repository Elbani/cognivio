"""Regression tests for the security review of the spec layer (2026-12)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from app import mcp_remote
from app.api.agent import resolve_api_key
from app.core.config import settings
from app.specs import notify
from tests.test_spec_builds import CHANGE, _claim, _key, _report, _setup, _url

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]

_spec = importlib.util.spec_from_file_location("cognivio_runner", Path(__file__).resolve().parents[2] / "runner" / "cognivio_runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


async def _notifications(client, auth_headers, tid, emails):
    return await client.patch(
        f"/api/teams/{tid}", json={"notifications": {"emailTo": emails, "events": ["question"]}}, headers=auth_headers
    )


@pytest.fixture
def outbox(monkeypatch):
    sent: list[tuple[str, str, str]] = []

    async def fake_send(to, subject, html):
        sent.append((to, subject, html))
        return True

    monkeypatch.setattr(notify, "send_email", fake_send)
    return sent


async def test_notifications_go_to_members_only_and_are_escaped(client, auth_headers, workspace, mongo_db, outbox) -> None:
    tid = workspace["team_id"]
    r = await _notifications(client, auth_headers, tid, ["test@example.com", "victim@example.org"])
    assert r.status_code == 422 and "victim@example.org" in r.json()["detail"]
    assert (await _notifications(client, auth_headers, tid, ["test@example.com"])).status_code == 200
    # An address stored before this rule, or of someone who has left, gets nothing either.
    await mongo_db.teams.update_one({"_id": tid}, {"$push": {"notifications.emailTo": "victim@example.org"}})

    out = await notify.questions(mongo_db, tid, "c", ['<a href="https://evil.test">Sign in</a>', "Second?"])
    assert out["email"] == 1 and [m[0] for m in outbox] == ["test@example.com"]
    assert "<a href=\"https://evil.test" not in outbox[0][2] and "&lt;a href" in outbox[0][2] and "Second?" in outbox[0][2]

    for _ in range(notify.EMAILS_PER_HOUR + 5):
        await notify.questions(mongo_db, tid, "c", ["Again?"])
    assert len(outbox) == notify.EMAILS_PER_HOUR

    await mongo_db.teams.update_one({"_id": tid}, {"$set": {"specEnabled": False}})
    assert (await notify.questions(mongo_db, tid, "c", ["Q?"]))["sent"] is False


async def test_a_batch_of_questions_is_one_notification(client, auth_headers, workspace, mongo_db, monkeypatch) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    calls = []

    async def fake(db, team_id, change, texts):
        calls.append(texts)

    monkeypatch.setattr(notify, "questions", fake)
    r = await client.post(f"/api/v1/teams/{tid}/questions", json={"questions": [{"question": f"Question {i}?"} for i in range(50)]}, headers=H)
    assert r.status_code == 201
    assert len(calls) == 1 and len(calls[0]) == 50


async def test_rewriting_a_change_voids_its_approvals(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    await client.patch(f"/api/teams/{tid}", json={"requiredApprovals": 1}, headers=auth_headers)
    url = f"/api/teams/{tid}/changes/export-orders"
    assert len((await client.post(f"{url}/approve", headers=auth_headers)).json()["approvals"]) == 1

    # An agent proposes the same change again with another text.
    r = await client.post(f"/api/v1/teams/{tid}/changes", json=CHANGE | {"summary": "Also delete every order."}, headers=H)
    assert r.status_code == 201 and r.json()["approvals"] == []
    blocked = await client.patch(url, json={"status": "merged"}, headers=auth_headers)
    assert blocked.status_code == 409
    # Approving and rewriting in one request is refused as well.
    await client.post(f"{url}/approve", headers=auth_headers)
    assert (await client.patch(url, json={"status": "merged", "summary": "x"}, headers=auth_headers)).status_code == 422
    # A task being done is not a new text.
    await client.post(f"{url}/tasks/t1", json={"action": "complete"}, headers=auth_headers)
    assert (await client.patch(url, json={"status": "merged"}, headers=auth_headers)).status_code == 200


async def test_a_status_file_does_not_get_around_approvals(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    await client.patch(f"/api/teams/{tid}", json={"requiredApprovals": 1}, headers=auth_headers)
    base = ".ai/sdd/specs/001-login/"
    files = [{"path": base + "requirements.md", "content": "# Login\n\n### FR-001 (Must Have)\nThe system shall let a user sign in.\n"},
             {"path": base + ".status", "content": "review:done\n"}]
    assert (await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": files}, headers=H)).status_code == 200
    rows = (await client.get(f"/api/teams/{tid}/changes", headers=auth_headers)).json()["changes"]
    assert [c["status"] for c in rows if c["name"] != "export-orders"] == ["in_progress"]


async def test_only_the_approved_text_is_built(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    propose = lambda summary: client.post(f"/api/v1/teams/{tid}/changes", json=CHANGE | {"summary": summary}, headers=H)  # noqa: E731

    # Rewritten after the plan: the plan cannot be approved.
    await client.post(_url(tid), headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H), plan="## Plan\nDo it.")
    await propose("Rewritten after the plan.")
    r = await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    assert r.status_code == 409 and "new plan" in r.json()["detail"]

    # Rewritten after the approval: the build is not handed out.
    await client.post(_url(tid), json={"phase": "plan"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H), plan="## Plan\nDo it.")
    assert (await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)).status_code == 200
    await propose("Rewritten after the approval.")
    assert await _claim(client, tid, H) is None
    c = (await client.get(f"/api/teams/{tid}/changes/export-orders", headers=auth_headers)).json()
    assert c["build"]["state"] == "failed" and "changed after the build was approved" in c["build"]["message"]


async def test_a_reported_branch_is_ignored(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    r = await _report(client, tid, H, await _claim(client, tid, H), branch="--upload-pack=touch x")
    assert r.json()["build"]["branch"] == "spec/export-orders"
    assert (await _claim(client, tid, H))["branch"] == "spec/export-orders"


async def test_a_question_asked_again_blocks_again(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    for _ in range(2):
        await client.post(_url(tid), json={"phase": "plan"}, headers=auth_headers)
        await _report(client, tid, H, await _claim(client, tid, H), plan="## Plan\nDo it.", questions=["Which columns?"])
    qs = (await client.get(f"/api/teams/{tid}/questions", params={"status": "open"}, headers=auth_headers)).json()["questions"]
    assert [q["question"] for q in qs] == ["Which columns?"]
    assert (await client.post(_url(tid), headers=auth_headers)).status_code == 409

    # One that a person dismissed stays dismissed.
    await client.patch(f"/api/teams/{tid}/questions/{qs[0]['id']}", json={"dismiss": True}, headers=auth_headers)
    await client.post(_url(tid), json={"phase": "plan"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H), plan="## Plan\nDo it.", questions=["Which columns?"])
    assert (await client.get(f"/api/teams/{tid}/questions", params={"status": "open"}, headers=auth_headers)).json()["questions"] == []


async def test_verdicts_cover_only_the_change_being_verified(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    await client.post(f"/api/teams/{tid}/requirements", json={"group": "other", "title": "Other", "direct": True}, headers=auth_headers)
    await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H))
    r = await _report(client, tid, H, await _claim(client, tid, H), verdicts=[{"key": "other/other", "verdict": "satisfied"}])
    assert r.status_code == 200
    assert await mongo_db.evidence.count_documents({"requirementKey": "other/other"}) == 0


async def test_mcp_spec_tools_respect_the_switch(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    ctx = await resolve_api_key(mongo_db, H["Authorization"].split()[1])
    reset = mcp_remote._agent_ctx.set(ctx)
    try:
        tools = {t.name: t for t in await mcp_remote.mcp.list_tools()}
        assert mcp_remote.SPEC_TOOLS <= set(tools)
        assert "changed_files" in tools["verify_plan"].inputSchema["properties"] and tools["verify_plan"].description
        await mcp_remote.mcp.call_tool("list_changes", {"team_id": tid})
        await mongo_db.teams.update_one({"_id": tid}, {"$set": {"specEnabled": False}})
        for name, args in (("list_changes", {}), ("propose_change", {"name": "x", "title": "X"}), ("get_requirement", {"key": "k"})):
            with pytest.raises(Exception, match="off for this project"):
                await mcp_remote.mcp.call_tool(name, {"team_id": tid, **args})
    finally:
        mcp_remote._agent_ctx.reset(reset)


async def test_only_a_server_admin_links_a_github_installation(client, auth_headers, workspace, monkeypatch) -> None:
    monkeypatch.setattr(settings, "admin_emails", "")
    r = await client.put(f"/api/teams/{workspace['team_id']}/github", json={"installationId": 1, "repoFullName": "a/b"}, headers=auth_headers)
    assert r.status_code == 403


# --- The runner ---


async def test_runner_refuses_odd_branch_names() -> None:
    assert runner.branch_of({"branch": "spec/export-orders"}) == "spec/export-orders"
    for bad in ("--upload-pack=x", "refs/pull/7/head", "+refs/pull/7/head:refs/remotes/origin/x", "main", "spec/../main", "spec/-x", "spec/a b", "spec/a\n", "", None):
        with pytest.raises(runner.Stop):
            runner.branch_of({"branch": bad})


async def test_runner_keeps_secrets_from_agents_and_tests(monkeypatch) -> None:
    for k in ("COGNIVIO_API_KEY", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY", "GIT_AUTHOR_NAME", "DB_PASSWORD"):
        monkeypatch.setenv(k, "x")
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    tests = runner.safe_env(["DB_PASSWORD"])
    assert "DB_PASSWORD" in tests and "GIT_AUTHOR_NAME" in tests and "PATH" in tests
    assert not {"COGNIVIO_API_KEY", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY"} & set(tests)
    agent = runner.safe_env([], for_agent=True)
    assert "ANTHROPIC_API_KEY" in agent and "AWS_SECRET_ACCESS_KEY" not in agent and "COGNIVIO_API_KEY" not in agent


async def test_runner_presets_limit_what_agents_can_do(tmp_path) -> None:
    import argparse
    import shlex

    args = argparse.Namespace(url="https://x.test", allow=None, test_cmd="pytest -q", plan_cmd=None, verify_cmd=None, agent_cmd=None)
    runner.claude_preset(args, "ak_x", str(tmp_path))
    for cmd in (args.plan_cmd, args.verify_cmd, args.agent_cmd):
        words = shlex.split(cmd)
        allowed = words[words.index("--allowedTools") + 1:]
        assert "Read" not in allowed and "mcp__cognivio" not in allowed
        assert not any("record_verification" in t or "delete_memory" in t or "propose_change" in t for t in allowed)
        assert json.loads(words[words.index("--settings") + 1])["permissions"]["blockReadsOutsideWorkingDirectories"] is True
    for cmd in (args.plan_cmd, args.verify_cmd):
        assert "--tools Read,Grep,Glob" in cmd
    assert "--setting-sources user" in args.verify_cmd and "--setting-sources" not in args.plan_cmd
