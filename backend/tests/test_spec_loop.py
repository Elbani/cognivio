"""The end of the loop: telling people it is their turn, noticing a merge, approval rules."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.repo_providers import pick_merged
from app.specs import merges, notify
from tests.test_spec_builds import C2, CHANGE, _claim, _report, _setup, _url

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]

URL = "https://github.com/acme/shop/pull/9"


@pytest.fixture
def told(monkeypatch):
    """Every notification that would have been sent, as (event, title, text)."""
    out: list[tuple[str, str, str]] = []

    async def fake(db, team_id, event, title, text, path):
        out.append((event, title, text))
        return {"sent": True}

    monkeypatch.setattr(notify, "notify", fake)
    return out


async def _settle():
    import asyncio

    for _ in range(5):
        await asyncio.sleep(0)


def _builds(told):
    return [e for e, _, _ in told if e.startswith("build.")]


# --- Notifications ---


async def test_people_are_told_when_it_is_their_turn(client, auth_headers, workspace, told) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    plan = lambda: client.post(_url(tid), json={"phase": "plan"}, headers=auth_headers)  # noqa: E731

    # A plan with questions is announced once the last one is settled, not before.
    await plan()
    await _report(client, tid, H, await _claim(client, tid, H), plan="p", questions=["Which columns?", "Which separator?"])
    await _settle()
    assert _builds(told) == []
    qs = (await client.get(f"/api/teams/{tid}/questions", params={"status": "open"}, headers=auth_headers)).json()["questions"]
    await client.patch(f"/api/teams/{tid}/questions/{qs[0]['id']}", json={"answer": "All."}, headers=auth_headers)
    await _settle()
    assert _builds(told) == []
    await client.patch(f"/api/teams/{tid}/questions/{qs[1]['id']}", json={"dismiss": True}, headers=auth_headers)
    await _settle()
    assert _builds(told) == ["build.planned"]

    await plan()
    await _report(client, tid, H, await _claim(client, tid, H), plan="p")
    await _settle()
    assert _builds(told) == ["build.planned"] * 2

    # A finished build is not announced until it was checked.
    await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H))
    await _settle()
    assert _builds(told) == ["build.planned"] * 2
    await _report(client, tid, H, await _claim(client, tid, H), verdicts=[{"key": "orders/export-csv", "criterion": C2, "verdict": "contradicted"}])
    await _settle()
    assert told[-1][0] == "build.review" and "1 contradiction" in told[-1][2]

    # What the runner reported stays out of the message.
    await plan()
    order = await _claim(client, tid, H)
    await _report(client, tid, H, order, outcome="failed", message="Traceback: password=hunter2")
    await _settle()
    assert told[-1][0] == "build.failed" and "plan failed" in told[-1][1] and "hunter2" not in str(told)


async def test_the_new_events_can_be_chosen(client, auth_headers, workspace) -> None:
    r = await client.patch(
        f"/api/teams/{workspace['team_id']}",
        json={"notifications": {"emailTo": [], "events": ["build.review", "nonsense", "question"]}}, headers=auth_headers,
    )
    assert sorted(r.json()["notifications"]["events"]) == ["build.review", "question"]


# --- Merges ---


def _gh(**kw):
    row = {"merged_at": "2026-12-10T10:00:00Z", "html_url": URL, "head": {"ref": "spec/x", "repo": {"id": 1}}, "base": {"ref": "main", "repo": {"id": 1}}}
    return {**row, **kw}


async def test_only_the_changes_own_merged_pull_request_counts() -> None:
    old = datetime(2026, 12, 1, tzinfo=timezone.utc)
    pick = lambda *rows, since=old: pick_merged("github", list(rows), "spec/x", "main", since)  # noqa: E731
    assert pick(_gh())["url"] == URL
    assert pick(_gh(merged_at=None)) is None  # closed, not merged
    assert pick(_gh(), since=datetime(2026, 12, 11, tzinfo=timezone.utc)) is None  # an earlier build's
    assert pick(_gh(head={"ref": "spec/x", "repo": {"id": 2}})) is None  # a fork's branch
    assert pick(_gh(head={"ref": "spec/x", "repo": None})) is None  # a deleted fork's
    assert pick(_gh(head={"ref": "spec/y", "repo": {"id": 1}})) is None
    assert pick(_gh(base={"ref": "develop", "repo": {"id": 1}})) is None
    gl = {"merged_at": "2026-12-10T10:00:00Z", "web_url": URL, "source_branch": "spec/x", "target_branch": "main", "source_project_id": 5, "target_project_id": 5}
    assert pick_merged("gitlab", [gl], "spec/x", "main", old)["url"] == URL
    assert pick_merged("gitlab", [gl | {"source_project_id": 6}], "spec/x", "main", old) is None


@pytest.fixture
def host(monkeypatch):
    state = {"pr": None, "asked": []}

    async def merged_pull_request(cfg, branch, since):
        state["asked"].append((branch, since))
        return state["pr"]

    monkeypatch.setattr(merges, "merged_pull_request", merged_pull_request)
    monkeypatch.setattr("app.api.repos.repo_cfg", lambda repo: {"provider": "github", "projectPath": "acme/shop", "token": "x"})
    return state


async def _in_review(client, auth_headers, workspace, verdicts=()):
    tid, H = await _setup(client, auth_headers, workspace)
    await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H))
    r = await _report(client, tid, H, await _claim(client, tid, H), verdicts=list(verdicts))
    assert r.json()["build"]["state"] == "review"
    return tid, H


async def _get(client, auth_headers, tid):
    return (await client.get(f"/api/teams/{tid}/changes/export-orders", headers=auth_headers)).json()


async def test_a_merged_pull_request_closes_the_change(client, auth_headers, workspace, mongo_db, host, told) -> None:
    tid, _ = await _in_review(client, auth_headers, workspace)
    repo = {"teamId": tid}
    assert await merges.check_merges(mongo_db, repo, tid) == 0
    assert host["asked"][0][0] == "spec/export-orders" and host["asked"][0][1] is not None

    host["pr"] = {"url": URL, "at": datetime.now(timezone.utc)}
    assert await merges.check_merges(mongo_db, repo, tid) == 1
    c = await _get(client, auth_headers, tid)
    assert c["status"] == "merged" and c["prRefs"] == [URL] and c["build"]["merged"]["url"] == URL
    req = await mongo_db.requirements.find_one({"teamId": tid, "key": "orders/export-csv"})
    assert req["status"] == "active"
    await _settle()
    assert ("change.merged" in [e for e, _, _ in told])
    assert await merges.check_merges(mongo_db, repo, tid) == 0  # once


async def test_a_merge_does_not_get_around_what_is_undecided(client, auth_headers, workspace, mongo_db, host, told) -> None:
    tid, _ = await _in_review(client, auth_headers, workspace, [{"key": "orders/export-csv", "criterion": C2, "verdict": "contradicted"}])
    await client.patch(f"/api/teams/{tid}", json={"requiredApprovals": 1}, headers=auth_headers)
    host["pr"] = {"url": URL, "at": datetime.now(timezone.utc)}
    check = lambda: merges.check_merges(mongo_db, {"teamId": tid}, tid)  # noqa: E731
    note = lambda c: c["build"]["mergeNote"]  # noqa: E731

    assert await check() == 0
    assert "contradiction" in note(await _get(client, auth_headers, tid))
    await check()
    await _settle()
    assert len([1 for e, t, _ in told if e == "change.merged"]) == 1  # told once, not on every check

    await mongo_db.reconciliations.update_many({"teamId": tid}, {"$set": {"status": "dismissed"}})
    assert await check() == 0
    assert "approval" in note(await _get(client, auth_headers, tid))

    await client.patch(f"/api/teams/{tid}/changes/export-orders", json={"summary": "Something else."}, headers=auth_headers)
    await client.post(f"/api/teams/{tid}/changes/export-orders/approve", headers=auth_headers)
    assert await check() == 0
    assert "edited after this was built" in note(await _get(client, auth_headers, tid))

    await client.patch(f"/api/teams/{tid}/changes/export-orders", json={"summary": CHANGE["summary"]}, headers=auth_headers)
    await client.post(f"/api/teams/{tid}/changes/export-orders/approve", headers=auth_headers)
    assert await check() == 1
    assert (await _get(client, auth_headers, tid))["status"] == "merged"


async def test_a_project_with_the_switch_off_is_left_alone(client, auth_headers, workspace, mongo_db, host) -> None:
    tid, _ = await _in_review(client, auth_headers, workspace)
    host["pr"] = {"url": URL, "at": datetime.now(timezone.utc)}
    await mongo_db.teams.update_one({"_id": tid}, {"$set": {"specEnabled": False}})
    assert await merges.check_merges(mongo_db, {"teamId": tid}, tid) == 0


async def test_the_background_check_is_throttled_and_only_runs_when_needed(client, auth_headers, workspace, mongo_db, host, monkeypatch) -> None:
    monkeypatch.setattr("app.api.repos.BACKGROUND_SYNC", True)
    tid = workspace["team_id"]
    await mongo_db.repos.insert_one({"_id": "r1", "teamId": tid})
    await merges.maybe_check_merges(mongo_db, tid)
    assert not merges._tasks  # nothing is in review
    await _in_review(client, auth_headers, workspace)
    for _ in range(3):
        await merges.maybe_check_merges(mongo_db, tid)
    for t in list(merges._tasks):
        await t
    assert len(host["asked"]) == 1


# --- Approval rules ---


async def test_writers_cannot_approve_their_own_change_when_the_rule_is_on(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    url = f"/api/teams/{tid}/changes/export-orders"
    r = await client.patch(f"/api/teams/{tid}", json={"requiredApprovals": 1}, headers=auth_headers)
    assert r.json()["blockSelfApproval"] is False
    # Off: allowed, as before.
    assert (await client.post(f"{url}/approve", headers=auth_headers)).status_code == 200
    r = await client.patch(f"/api/teams/{tid}", json={"blockSelfApproval": True}, headers=auth_headers)
    assert r.json()["blockSelfApproval"] is True
    refused = await client.post(f"{url}/approve", headers=auth_headers)
    assert refused.status_code == 403 and "someone else" in refused.json()["detail"]
    # The approval given before the rule was on does not count either.
    merge = await client.patch(url, json={"status": "merged"}, headers=auth_headers)
    assert merge.status_code == 409 and "did not write it" in merge.json()["detail"]

    # Someone else's counts.
    c = await mongo_db.changes.find_one({"teamId": tid, "name": "export-orders"})
    mine = c["approvals"][0]
    await mongo_db.changes.update_one({"_id": c["_id"]}, {"$push": {"approvals": {**mine, "userId": "someone-else"}}})
    assert (await client.patch(url, json={"status": "merged"}, headers=auth_headers)).status_code == 200


async def test_every_way_of_writing_makes_an_author(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    me = (await mongo_db.users.find_one({"email": "test@example.com"}))["_id"]
    authors = lambda: mongo_db.changes.find_one({"teamId": tid, "name": "export-orders"})  # noqa: E731
    forget = lambda: mongo_db.changes.update_one({"teamId": tid, "name": "export-orders"}, {"$set": {"authors": []}})  # noqa: E731
    url = f"/api/teams/{tid}/changes"
    assert (await authors())["authors"] == [str(me)]

    for status, write in (
        (True, lambda: client.patch(f"{url}/export-orders", json={"summary": "New."}, headers=auth_headers)),
        (True, lambda: client.post(f"/api/v1/teams/{tid}/changes", json=CHANGE | {"summary": "By an agent."}, headers=H)),
        (True, lambda: client.post(f"/api/teams/{tid}/requirements", json={"group": "orders", "title": "Other", "changeName": "export-orders"}, headers=auth_headers)),
        (True, lambda: client.delete(f"/api/teams/{tid}/requirements/orders/other", headers=auth_headers)),
        # The same text again, a task and an approval are not writing.
        (False, lambda: client.patch(f"{url}/export-orders", json={"summary": "By an agent."}, headers=auth_headers)),
        (False, lambda: client.post(f"{url}/export-orders/tasks/t1", json={"action": "complete"}, headers=auth_headers)),
        (False, lambda: client.post(f"{url}/export-orders/approve", headers=auth_headers)),
    ):
        await forget()
        r = await write()
        assert r.status_code < 300, r.text
        assert bool((await authors())["authors"]) is status, r.request.url


async def test_a_project_can_require_a_plan(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    await client.patch(f"/api/teams/{tid}", json={"requirePlan": True}, headers=auth_headers)
    r = await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    assert r.status_code == 409 and "approved plan" in r.json()["detail"]
    await client.post(_url(tid), json={"phase": "plan"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H), plan="p")
    assert (await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)).status_code == 200
    # The plan is kept when the build fails, so building again is allowed.
    await _report(client, tid, H, await _claim(client, tid, H), outcome="failed")
    assert (await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)).status_code == 200
