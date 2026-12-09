"""Spec driven development is a per-project switch, off by default. See app/specs/gate.py."""

from __future__ import annotations

import pytest

from tests.test_specs_api import _key

pytestmark = pytest.mark.asyncio

CHANGE = {"name": "c1", "title": "C1", "requirements": [{"key": "a/b", "title": "B", "criteria": ["It works"]}]}


async def _tools(client, H):
    r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                          headers={**H, "Accept": "application/json, text/event-stream"})
    assert r.status_code == 200, r.text
    return {t["name"] for t in r.json()["result"]["tools"]}


async def test_a_project_without_the_switch_sees_no_spec(client, auth_headers, workspace) -> None:
    tid = workspace["team_id"]
    H = await _key(client, auth_headers, workspace["org_id"], ["memory:read", "memory:write"])
    team = (await client.get(f"/api/orgs/{workspace['org_id']}/teams", headers=auth_headers)).json()[0]
    assert team["specEnabled"] is False

    # Screens and agents are both refused, with the place to turn it on.
    for r in (
        await client.get(f"/api/teams/{tid}/requirements", headers=auth_headers),
        await client.post(f"/api/teams/{tid}/changes", json=CHANGE, headers=auth_headers),
        await client.post(f"/api/teams/{tid}/changes/c1/build", headers=auth_headers),
        await client.get(f"/api/v1/teams/{tid}/requirements", headers=H),
        await client.post(f"/api/v1/teams/{tid}/builds/claim", headers=H),
    ):
        assert r.status_code == 409 and "Settings" in r.json()["detail"], r.text

    # The agent is not shown the spec tools, and keeps every knowledge tool.
    tools = await _tools(client, H)
    assert not tools & {"verify_plan", "record_verification", "propose_change", "claim_task", "import_specs"}
    assert {"prime_context", "write_memory", "verify_memory", "review_feedback"} <= tools
    ctx = (await client.get("/api/v1/context", params={"q": "anything at all"}, headers=H)).json()
    assert "requirements" not in ctx and "verify_plan" not in ctx["hint"]


async def test_turning_it_on_and_off_again(client, auth_headers, workspace) -> None:
    tid = workspace["team_id"]
    H = await _key(client, auth_headers, workspace["org_id"], ["memory:read", "memory:write"])
    on = await client.patch(f"/api/teams/{tid}", json={"specEnabled": True}, headers=auth_headers)
    assert on.status_code == 200 and on.json()["specEnabled"] is True

    assert (await client.post(f"/api/teams/{tid}/changes", json=CHANGE, headers=auth_headers)).status_code == 201
    assert "verify_plan" in await _tools(client, H)
    ctx = (await client.get("/api/v1/context", params={"q": "does it work"}, headers=H)).json()
    assert [r["key"] for r in ctx["requirements"]] == ["a/b"] and "verify_plan" in ctx["hint"]

    # Off again: the spec is hidden, not deleted. Turning it back on brings it back.
    await client.patch(f"/api/teams/{tid}", json={"specEnabled": False}, headers=auth_headers)
    assert (await client.get(f"/api/teams/{tid}/requirements", headers=auth_headers)).status_code == 409
    assert "verify_plan" not in await _tools(client, H)
    assert "requirements" not in (await client.get("/api/v1/context", params={"q": "does it work"}, headers=H)).json()
    await client.patch(f"/api/teams/{tid}", json={"specEnabled": True}, headers=auth_headers)
    reqs = (await client.get(f"/api/teams/{tid}/requirements", headers=auth_headers)).json()
    assert [r["key"] for r in reqs["requirements"]] == ["a/b"]


async def test_an_editor_cannot_flip_the_switch(client, auth_headers, workspace, mongo_db) -> None:
    await mongo_db.memberships.update_many({"orgId": workspace["org_id"]}, {"$set": {"role": "editor"}})
    r = await client.patch(f"/api/teams/{workspace['team_id']}", json={"specEnabled": True}, headers=auth_headers)
    assert r.status_code == 403


@pytest.mark.parametrize("address", ["https://10.0.0.5/hook", "https://127.0.0.1/hook", "https://169.254.169.254/latest"])
async def test_stored_addresses_must_be_public(client, auth_headers, workspace, address) -> None:
    """The server later calls these URLs itself, so none may point inside the network."""
    tid = workspace["team_id"]
    tracker = await client.put(f"/api/teams/{tid}/tracker", json={"webhookUrl": address}, headers=auth_headers)
    slack = await client.patch(f"/api/teams/{tid}", json={"notifications": {"slackWebhookUrl": address, "emailTo": [], "events": []}}, headers=auth_headers)
    gitlab = await client.put(
        f"/api/teams/{tid}/gitlab",
        json={"projectPath": "group/project", "token": "glpat-12345678", "baseUrl": address.rsplit("/", 1)[0], "webhookSecret": "s3cret-s3cret"},
        headers=auth_headers,
    )
    for r in (tracker, slack, gitlab):
        assert r.status_code == 400 and "internal address" in r.json()["detail"], r.text


async def test_the_runner_can_be_downloaded_from_the_server(client) -> None:
    r = await client.get("/runner/cognivio_runner.py")
    assert r.status_code == 200 and "def main()" in r.text and "builds/claim" in r.text
    assert "attachment" in r.headers["content-disposition"]
