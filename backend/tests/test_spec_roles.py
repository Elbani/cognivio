"""Spec roles: who may do what in spec driven development. See app/specs/gate.py."""

from __future__ import annotations

import pytest

from tests.test_specs_api import _key

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]

CHANGE = {
    "name": "export", "title": "Export orders",
    "requirements": [{"key": "orders/export", "title": "Export orders", "criteria": ["The file has a header row"]}],
    "tasks": ["Add the endpoint"],
}


async def _as(mongo_db, workspace, spec_role: str | None, role: str = "editor") -> None:
    """Turn the signed-in person into an editor with this spec role (None: never given one)."""
    update = {"$set": {"role": role}} if spec_role is None else {"$set": {"role": role, "specRole": spec_role}}
    if spec_role is None:
        update["$unset"] = {"specRole": ""}
    await mongo_db.memberships.update_many({"orgId": workspace["org_id"]}, update)


async def _setup(client, auth_headers, workspace):
    """As the owner: a change, a contradiction to decide, and an agent key."""
    tid = workspace["team_id"]
    assert (await client.post(f"/api/teams/{tid}/changes", json=CHANGE, headers=auth_headers)).status_code == 201
    H = await _key(client, auth_headers, workspace["org_id"], ["memory:read", "memory:write"])
    await client.post(f"/api/v1/teams/{tid}/verifications", json={"results": [{"key": "orders/export", "verdict": "contradicted", "criterion": "The file has a header row"}]}, headers=H)
    rid = (await client.get(f"/api/teams/{tid}/reconciliations", params={"status": "open"}, headers=auth_headers)).json()["reconciliations"][0]["id"]
    return tid, rid


def _refused(r, role_label: str) -> bool:
    return r.status_code == 403 and f"Your spec role here is {role_label}" in r.json()["detail"] and "Spec, Setup" in r.json()["detail"]


async def test_owner_is_a_lead_and_an_editor_starts_as_a_reader(client, auth_headers, workspace, mongo_db) -> None:
    tid, _ = await _setup(client, auth_headers, workspace)
    me = (await client.get(f"/api/teams/{tid}/specs/me", headers=auth_headers)).json()
    assert me["specRole"] == "lead" and all(me["can"].values())

    await _as(mongo_db, workspace, None)
    me = (await client.get(f"/api/teams/{tid}/specs/me", headers=auth_headers)).json()
    assert me["specRole"] == "reader" and not any(me["can"].values())
    # A reader sees everything and changes nothing.
    assert (await client.get(f"/api/teams/{tid}/changes/export", headers=auth_headers)).status_code == 200
    for r in (
        await client.post(f"/api/teams/{tid}/changes", json={**CHANGE, "name": "other"}, headers=auth_headers),
        await client.post(f"/api/teams/{tid}/changes/export/build", headers=auth_headers),
        await client.post(f"/api/teams/{tid}/questions", json={"question": "Which columns?", "changeName": "export"}, headers=auth_headers),
        await client.patch(f"/api/teams/{tid}/changes/export", json={"status": "archived"}, headers=auth_headers),
    ):
        assert _refused(r, "Reader"), r.text


async def test_product_owner_owns_the_spec_and_cannot_start_a_build(client, auth_headers, workspace, mongo_db) -> None:
    tid, rid = await _setup(client, auth_headers, workspace)
    await _as(mongo_db, workspace, "product")
    url = f"/api/teams/{tid}/changes/export"

    # Theirs: the text of the spec, a plan, questions and answers, "the code is right".
    assert (await client.patch(url, json={"summary": "Support asks for it."}, headers=auth_headers)).status_code == 200
    assert (await client.post(f"/api/teams/{tid}/changes", json={**CHANGE, "name": "second", "requirements": []}, headers=auth_headers)).status_code == 201
    assert (await client.post(f"{url}/build", json={"phase": "plan"}, headers=auth_headers)).status_code == 200
    assert (await client.delete(f"{url}/build", headers=auth_headers)).status_code == 200  # may cancel the plan they asked for
    assert (await client.post(f"/api/teams/{tid}/questions", json={"question": "Which columns?", "changeName": "export"}, headers=auth_headers)).status_code == 201
    assert (await client.post(f"{url}/approve", headers=auth_headers)).status_code == 200

    # Not theirs: anything that touches the repository or moves the work along.
    for r in (
        await client.post(f"{url}/build", json={"phase": "build"}, headers=auth_headers),
        await client.post(f"{url}/tasks", json={"text": "Another task"}, headers=auth_headers),
        await client.patch(url, json={"status": "in_progress"}, headers=auth_headers),
        await client.patch(url, json={"status": "merged"}, headers=auth_headers),
        await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={"decision": "spec_right"}, headers=auth_headers),
        await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={"decision": "dismissed"}, headers=auth_headers),
    ):
        assert _refused(r, "Product owner") and "a developer (or a lead)" in r.json()["detail"], r.text
    ok = await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={"decision": "code_right", "criteria": ["The file starts with a header row"]}, headers=auth_headers)
    assert ok.status_code == 200, ok.text


async def test_developer_builds_and_merges_and_cannot_rewrite_the_spec(client, auth_headers, workspace, mongo_db) -> None:
    tid, rid = await _setup(client, auth_headers, workspace)
    await _as(mongo_db, workspace, "developer")
    url = f"/api/teams/{tid}/changes/export"

    # Not theirs: the words of the spec. A failing check must not be fixed by editing the requirement.
    for r in (
        await client.patch(url, json={"summary": "Changed by a developer"}, headers=auth_headers),
        await client.patch(url, json={"deltas": []}, headers=auth_headers),
        await client.post(f"/api/teams/{tid}/changes", json={**CHANGE, "name": "mine"}, headers=auth_headers),
        await client.patch(f"/api/teams/{tid}/requirements/orders/export", json={"criteria": ["Anything goes"]}, headers=auth_headers),
        await client.delete(f"/api/teams/{tid}/requirements/orders/export", headers=auth_headers),
        await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={"decision": "code_right"}, headers=auth_headers),
    ):
        assert _refused(r, "Developer") and "a product owner (or a lead)" in r.json()["detail"], r.text

    # Theirs: plan, build, tasks, moving the change, "the spec is right".
    assert (await client.post(f"{url}/build", json={"phase": "build"}, headers=auth_headers)).status_code == 200
    assert (await client.delete(f"{url}/build", headers=auth_headers)).status_code == 200
    assert (await client.post(f"{url}/tasks", json={"text": "Add a test"}, headers=auth_headers)).status_code == 201
    assert (await client.patch(url, json={"status": "in_progress"}, headers=auth_headers)).status_code == 200
    assert (await client.patch(url, json={"issueUrl": "https://example.com/issue/1"}, headers=auth_headers)).status_code == 200
    assert (await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={"decision": "spec_right"}, headers=auth_headers)).status_code == 200
    assert (await client.patch(url, json={"status": "merged"}, headers=auth_headers)).status_code == 200


async def test_an_admin_gives_a_member_a_spec_role(client, auth_headers, workspace, mongo_db) -> None:
    org = workspace["org_id"]
    me = (await client.get(f"/api/orgs/{org}/members", headers=auth_headers)).json()[0]
    assert me["role"] == "owner" and me["specRole"] == "lead"  # owners are leads whatever is stored

    r = await client.patch(f"/api/orgs/{org}/members/{me['userId']}", json={"specRole": "developer"}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["role"] == "owner" and r.json()["specRole"] == "lead"
    assert (await mongo_db.memberships.find_one({"orgId": org}))["specRole"] == "developer"
    assert (await client.patch(f"/api/orgs/{org}/members/{me['userId']}", json={"specRole": "boss"}, headers=auth_headers)).status_code == 422
    assert (await client.patch(f"/api/orgs/{org}/members/{me['userId']}", json={}, headers=auth_headers)).status_code == 422

    # As an editor the stored role is what counts, and an editor cannot hand out roles.
    await _as(mongo_db, workspace, "developer")
    listed = (await client.get(f"/api/orgs/{org}/members", headers=auth_headers)).json()[0]
    assert listed["role"] == "editor" and listed["specRole"] == "developer"
    assert (await client.patch(f"/api/orgs/{org}/members/{me['userId']}", json={"specRole": "lead"}, headers=auth_headers)).status_code == 403
    # A viewer is a reader even if a role was stored for them.
    await _as(mongo_db, workspace, "lead", role="viewer")
    assert (await client.get(f"/api/teams/{workspace['team_id']}/specs/me", headers=auth_headers)).json()["specRole"] == "reader"
