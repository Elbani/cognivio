"""Stale docs are decided by evidence (did the cited code change?), agents can settle
them, and age is only the fallback. See app/core/freshness.py and app/api/repos.py."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.api import repos as repos_mod
from app.core.freshness import freshness_of
from app.repo_providers import RepoError

pytestmark = pytest.mark.asyncio

NOW = datetime.now(timezone.utc)


async def _key(client, auth_headers, org_id):
    resp = await client.post(
        f"/api/orgs/{org_id}/keys",
        json={"name": "ci-agent", "scopes": ["memory:read", "memory:write", "map:read"]},
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['key']}"}


async def _doc(client, auth_headers, team_id, title, content):
    resp = await client.post(
        f"/api/teams/{team_id}/memories",
        json={"title": title, "type": "architecture", "content": content, "tags": []},
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture
def fake_host(monkeypatch):
    """A Git host with two files. `dates` is what the last commit of each one is."""
    state = {"dates": {}, "down": False}

    async def list_tree(cfg, max_files=5000):
        if state["down"]:
            raise RepoError("host unreachable")
        return {"src/billing.py": 10, "src/auth.py": 10}

    async def last_commit_dates(cfg, paths, cap=60):
        return {p: state["dates"][p] for p in paths if p in state["dates"]}

    monkeypatch.setattr(repos_mod, "list_tree", list_tree)
    monkeypatch.setattr(repos_mod, "last_commit_dates", last_commit_dates)
    monkeypatch.setattr(repos_mod, "_cfg", lambda repo: {"provider": "github", "projectPath": "acme/app", "baseUrl": None, "defaultBranch": "main", "token": "x"})
    return state


async def _repo(mongo_db, workspace):
    repo = {"_id": "repo1", "teamId": workspace["team_id"], "orgId": workspace["org_id"], "provider": "github", "projectPath": "acme/app"}
    await mongo_db.repos.replace_one({"_id": "repo1"}, repo, upsert=True)
    return repo


async def test_sync_flags_only_docs_whose_cited_code_changed(client, auth_headers, workspace, mongo_db, fake_host):
    team = workspace["team_id"]
    billing = await _doc(client, auth_headers, team, "Billing", "See `src/billing.py` for charges.")
    auth = await _doc(client, auth_headers, team, "Auth", "Tokens are issued in `src/auth.py`.")
    prose = await _doc(client, auth_headers, team, "Why we chose Mongo", "No files cited here.")
    repo = await _repo(mongo_db, workspace)
    fake_host["dates"] = {"src/billing.py": NOW + timedelta(hours=1), "src/auth.py": NOW - timedelta(days=30)}

    result = await repos_mod.sync_team_drift(mongo_db, repo, team)
    assert result["needsReview"] == 1 and result["current"] == 1

    b = await mongo_db.memories.find_one({"_id": billing})
    assert freshness_of(b)["state"] == "needs_review"
    assert [c["file"] for c in b["review"]["changedFiles"]] == ["src/billing.py"]
    a = await mongo_db.memories.find_one({"_id": auth})
    assert freshness_of(a) | {} == {"state": "current", "stale": False, "reason": None, "changedFiles": [], "evidence": "code"}
    p = await mongo_db.memories.find_one({"_id": prose})
    assert freshness_of(p)["evidence"] == "age" and not freshness_of(p)["stale"]

    # The list the workspace reads carries the same verdict.
    listed = (await client.get(f"/api/teams/{team}/memories", headers=auth_headers)).json()["memories"]
    by_title = {m["title"]: m["freshness"]["state"] for m in listed}
    assert by_title == {"Billing": "needs_review", "Auth": "current", "Why we chose Mongo": "current"}
    summary = (await client.get(f"/api/orgs/{workspace['org_id']}/projects", headers=auth_headers)).json()
    assert summary["projects"][0]["staleCount"] == 1


async def test_evidence_beats_age_and_age_limit_is_long(mongo_db):
    old = NOW - timedelta(days=400)
    assert not freshness_of({"lastVerifiedAt": old, "codeCitedCount": 2, "codeCheckedAt": NOW})["stale"]
    # Evidence that was not refreshed (repo unreachable or gone) stops counting.
    assert freshness_of({"lastVerifiedAt": old, "codeCitedCount": 2, "codeCheckedAt": NOW - timedelta(days=30)})["stale"]
    assert not freshness_of({"lastVerifiedAt": NOW - timedelta(days=100)})["stale"]
    assert freshness_of({"lastVerifiedAt": NOW - timedelta(days=200)})["state"] == "aging"
    assert freshness_of({"lastVerifiedAt": None})["stale"]


async def test_agent_settles_a_flagged_doc(client, auth_headers, workspace, mongo_db, fake_host):
    team = workspace["team_id"]
    billing = await _doc(client, auth_headers, team, "Billing", "See `src/billing.py` for charges.")
    repo = await _repo(mongo_db, workspace)
    fake_host["dates"] = {"src/billing.py": NOW + timedelta(hours=1)}
    await repos_mod.sync_team_drift(mongo_db, repo, team)
    agent = await _key(client, auth_headers, workspace["org_id"])

    # prime_context tells the agent, with the files and what to do.
    pack = (await client.get("/api/v1/context", params={"q": "billing charges"}, headers=agent)).json()
    hit = next(r for r in pack["results"] if r["id"] == billing)
    assert hit["needsReview"] is True and hit["changedFiles"] == ["src/billing.py"] and hit["stale"] is True
    assert pack["review"]["ids"] == [billing] and "verify_memory" in pack["review"]["instructions"]

    # No rubber stamp: the changed file has to be named.
    refused = await client.post(f"/api/v1/memories/{billing}/verify", json={"checkedFiles": []}, headers=agent)
    assert refused.status_code == 422
    assert refused.json()["detail"]["missingFiles"] == ["src/billing.py"]

    ok = await client.post(f"/api/v1/memories/{billing}/verify", json={"checkedFiles": ["./src/billing.py"]}, headers=agent)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["freshness"]["state"] == "current" and body["verifiedVia"] == "agent" and body["verifiedByKey"] == "ci-agent"
    assert await mongo_db.audit_log.find_one({"action": "memory.verify", "memoryId": billing}) is not None

    # Same commit, now older than the verification: the next sync keeps it current.
    fake_host["dates"] = {"src/billing.py": NOW - timedelta(minutes=5)}
    await mongo_db.memories.update_one({"_id": billing}, {"$set": {"lastVerifiedAt": NOW}})
    await repos_mod.sync_team_drift(mongo_db, repo, team)
    assert freshness_of(await mongo_db.memories.find_one({"_id": billing}))["evidence"] == "code"
    # A newer commit flags it again: an agent's word lasts until the code changes.
    fake_host["dates"] = {"src/billing.py": NOW + timedelta(days=1)}
    await repos_mod.sync_team_drift(mongo_db, repo, team)
    assert freshness_of(await mongo_db.memories.find_one({"_id": billing}))["state"] == "needs_review"


async def test_rewrite_deprecate_and_human_verify_all_clear_the_flag(client, auth_headers, workspace, mongo_db, fake_host):
    team = workspace["team_id"]
    ids = [await _doc(client, auth_headers, team, t, "See `src/billing.py`.") for t in ("One", "Two", "Three")]
    repo = await _repo(mongo_db, workspace)
    fake_host["dates"] = {"src/billing.py": NOW + timedelta(hours=1)}
    await repos_mod.sync_team_drift(mongo_db, repo, team)
    agent = await _key(client, auth_headers, workspace["org_id"])

    rewritten = await client.post(
        f"/api/v1/teams/{team}/memories",
        json={"title": "One", "type": "architecture", "content": "Updated. See `src/billing.py`.", "tags": []},
        headers=agent,
    )
    assert rewritten.status_code in (200, 201), rewritten.text
    retired = await client.post(f"/api/v1/memories/{ids[1]}/verify", json={"outcome": "deprecated"}, headers=agent)
    assert retired.status_code == 200 and retired.json()["status"] == "deprecated"
    by_hand = await client.post(f"/api/memories/{ids[2]}/verify", headers=auth_headers)
    assert by_hand.status_code == 200 and by_hand.json()["verifiedVia"] == "human"

    for i in ids:
        assert "review" not in await mongo_db.memories.find_one({"_id": i})


async def test_host_outage_changes_nothing(client, auth_headers, workspace, mongo_db, fake_host):
    team = workspace["team_id"]
    billing = await _doc(client, auth_headers, team, "Billing", "See `src/billing.py`.")
    repo = await _repo(mongo_db, workspace)
    fake_host["dates"] = {"src/billing.py": NOW + timedelta(hours=1)}
    await repos_mod.sync_team_drift(mongo_db, repo, team)
    fake_host["down"] = True
    with pytest.raises(RepoError):
        await repos_mod.sync_team_drift(mongo_db, repo, team)
    assert freshness_of(await mongo_db.memories.find_one({"_id": billing}))["state"] == "needs_review"


async def test_verify_needs_a_write_key(client, auth_headers, workspace):
    team = workspace["team_id"]
    doc = await _doc(client, auth_headers, team, "Billing", "x")
    resp = await client.post(
        f"/api/orgs/{workspace['org_id']}/keys", json={"name": "reader", "scopes": ["memory:read"]}, headers=auth_headers
    )
    reader = {"Authorization": f"Bearer {resp.json()['key']}"}
    assert (await client.post(f"/api/v1/memories/{doc}/verify", json={}, headers=reader)).status_code == 403
