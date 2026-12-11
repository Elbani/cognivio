"""Review comments on merged pull requests become candidate lessons that an agent or a
person settles. See app/core/review_feedback.py."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.api import repos as repos_mod
from app.repo_providers import RepoError, github_threads, gitlab_threads

pytestmark = pytest.mark.asyncio

NOW = datetime.now(timezone.utc)
RULE = "We never call the payment API inside a request handler, queue a job instead."


def _thread(n: int, path: str = "src/billing.py", body: str = RULE) -> dict:
    return {
        "externalId": f"github:{n}", "prNumber": 7, "prTitle": "Charge on signup", "prUrl": "https://example.test/pr/7",
        "mergedAt": NOW - timedelta(hours=n), "url": f"https://example.test/pr/7#r{n}", "path": path, "line": 12,
        "body": body, "author": "reviewer", "diffHunk": "+ charge(user)", "replies": [], "commentedAt": NOW,
    }


@pytest.fixture
def fake_reviews(monkeypatch):
    state = {"threads": [], "down": False, "since": []}

    async def merged_review_threads(cfg, since, max_prs=20):
        if state["down"]:
            raise RepoError("host unreachable")
        state["since"].append(since)
        return state["threads"], NOW

    monkeypatch.setattr(repos_mod, "merged_review_threads", merged_review_threads)
    monkeypatch.setattr(repos_mod, "_cfg", lambda repo: {"provider": "github", "projectPath": "acme/app", "baseUrl": None, "defaultBranch": "main", "token": "x"})
    return state


async def _repo(mongo_db, workspace):
    repo = {"_id": "repo1", "teamId": workspace["team_id"], "orgId": workspace["org_id"], "provider": "github", "projectPath": "acme/app"}
    await mongo_db.repos.replace_one({"_id": "repo1"}, repo, upsert=True)
    return repo


async def _key(client, auth_headers, org_id, scopes=("memory:read", "memory:write", "map:read")):
    resp = await client.post(f"/api/orgs/{org_id}/keys", json={"name": "ci-agent", "scopes": list(scopes)}, headers=auth_headers)
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['key']}"}


async def test_github_threads_keep_reviewer_rules_and_drop_noise():
    pr = {"number": 7, "title": "Charge on signup", "html_url": "u", "merged_at": "2026-12-01T10:00:00Z", "user": {"login": "author"}}
    comments = [
        {"id": 1, "author_association": "MEMBER", "body": RULE, "path": "src/billing.py", "line": 12, "user": {"login": "reviewer", "type": "User"}, "html_url": "c1", "created_at": "2026-12-01T09:00:00Z", "diff_hunk": "+ charge(user)"},
        {"id": 2, "author_association": "MEMBER", "body": "Good point, moved it to a job.", "in_reply_to_id": 1, "user": {"login": "author"}, "created_at": "2026-12-01T09:05:00Z"},
        {"id": 3, "author_association": "MEMBER", "body": "nit: typo", "path": "a.py", "user": {"login": "reviewer", "type": "User"}, "created_at": "2026-12-01T09:06:00Z"},
        {"id": 4, "author_association": "MEMBER", "body": "This lint rule failed on the changed lines above.", "path": "a.py", "user": {"login": "lint[bot]", "type": "Bot"}, "created_at": "2026-12-01T09:07:00Z"},
        {"id": 5, "author_association": "MEMBER", "body": "Explaining my own change here for the reviewer.", "path": "a.py", "user": {"login": "author"}, "created_at": "2026-12-01T09:08:00Z"},
        {"id": 6, "author_association": "MEMBER", "body": "```suggestion\nx = 1\n```", "path": "a.py", "user": {"login": "reviewer", "type": "User"}, "created_at": "2026-12-01T09:09:00Z"},
    ]
    threads = github_threads(pr, comments)
    assert [t["externalId"] for t in threads] == ["github:1"]
    assert threads[0]["replies"] == [{"author": "author", "body": "Good point, moved it to a job."}]
    assert threads[0]["path"] == "src/billing.py" and threads[0]["prNumber"] == 7


async def test_gitlab_threads_keep_inline_notes_by_reviewers():
    mr = {"iid": 3, "title": "T", "web_url": "https://gl.test/mr/3", "merged_at": "2026-12-01T10:00:00Z", "author": {"username": "author"}}
    discussions = [
        {"notes": [{"id": 10, "type": "DiffNote", "body": RULE, "author": {"username": "reviewer"}, "position": {"new_path": "src/billing.py", "new_line": 4}, "created_at": "2026-12-01T09:00:00Z"},
                   {"id": 11, "type": "DiffNote", "body": "Done.", "author": {"username": "author"}}]},
        {"notes": [{"id": 12, "type": None, "body": "General remark on the whole merge request.", "author": {"username": "reviewer"}}]},
        {"notes": [{"id": 13, "system": True, "body": "approved this merge request", "author": {"username": "reviewer"}}]},
    ]
    threads = gitlab_threads(mr, discussions)
    assert [t["externalId"] for t in threads] == ["gitlab:10"]
    assert threads[0]["url"] == "https://gl.test/mr/3#note_10" and threads[0]["replies"][0]["body"] == "Done."


async def test_sync_queues_each_comment_once_and_moves_the_cursor(client, auth_headers, workspace, mongo_db, fake_reviews):
    team = workspace["team_id"]
    repo = await _repo(mongo_db, workspace)
    fake_reviews["threads"] = [_thread(1), _thread(2, path="src/auth.py")]

    assert (await repos_mod.sync_review_comments(mongo_db, repo, team))["added"] == 2
    listed = (await client.get(f"/api/teams/{team}/review-comments", headers=auth_headers)).json()
    assert listed["counts"] == {"new": 2, "captured": 0, "dismissed": 0}
    first = listed["comments"][0]

    # A dismissed comment stays dismissed when the same pull request is read again.
    r = await client.post(f"/api/teams/{team}/review-comments/{first['id']}/settle", json={"outcome": "dismissed"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    repo = await mongo_db.repos.find_one({"_id": "repo1"})
    assert (await repos_mod.sync_review_comments(mongo_db, repo, team))["added"] == 0
    assert fake_reviews["since"][-1].replace(tzinfo=timezone.utc) == NOW.replace(microsecond=NOW.microsecond // 1000 * 1000)
    listed = (await client.get(f"/api/teams/{team}/review-comments", headers=auth_headers)).json()
    assert listed["counts"] == {"new": 1, "captured": 0, "dismissed": 1}


async def test_host_failure_keeps_the_cursor(workspace, mongo_db, fake_reviews):
    repo = await _repo(mongo_db, workspace)
    fake_reviews["down"] = True
    with pytest.raises(RepoError):
        await repos_mod.sync_review_comments(mongo_db, repo, workspace["team_id"])
    assert "reviewSyncedThrough" not in await mongo_db.repos.find_one({"_id": "repo1"})


async def test_agent_is_told_reads_the_queue_and_captures_a_lesson(client, auth_headers, workspace, mongo_db, fake_reviews):
    org, team = workspace["org_id"], workspace["team_id"]
    repo = await _repo(mongo_db, workspace)
    fake_reviews["threads"] = [_thread(1, path="src/auth.py", body="Tokens must be compared with a constant time function."), _thread(2)]
    await repos_mod.sync_review_comments(mongo_db, repo, team)
    H = await _key(client, auth_headers, org)
    await client.post(f"/api/teams/{team}/memories", json={"title": "Billing", "type": "architecture", "content": "Charges live in `src/billing.py`.", "tags": []}, headers=auth_headers)

    # prime_context says comments are waiting, the one on the file in play first.
    ctx = (await client.get("/api/v1/context", params={"q": "change how billing charges"}, headers=H)).json()
    fb = ctx["reviewFeedback"]
    assert fb["pending"] == 2 and fb["comments"][0]["path"] == "src/billing.py"
    assert "review_feedback" in fb["instructions"]

    queue = (await client.get(f"/api/v1/teams/{team}/review-comments", params={"path": "src/billing"}, headers=H)).json()
    assert queue["pending"] == 2 and len(queue["comments"]) == 1
    comment = queue["comments"][0]
    assert "author" not in comment and comment["diffHunk"] == "+ charge(user)"

    # Captured needs a doc of this project.
    bad = await client.post(f"/api/v1/review-comments/{comment['id']}/settle", json={"outcome": "captured"}, headers=H)
    assert bad.status_code == 422
    missing = await client.post(f"/api/v1/review-comments/{comment['id']}/settle", json={"outcome": "captured", "memoryId": "nope"}, headers=H)
    assert missing.status_code == 404

    lesson = (await client.post(
        f"/api/v1/teams/{team}/memories",
        json={"title": "Lesson: Payment calls go through a job", "type": "lesson", "content": "Never call the payment API in a handler (`src/billing.py`)."},
        headers=H,
    )).json()
    done = await client.post(f"/api/v1/review-comments/{comment['id']}/settle", json={"outcome": "captured", "memoryId": lesson["id"]}, headers=H)
    assert done.status_code == 200, done.text
    assert done.json()["state"] == "captured" and done.json()["settledBy"] == {"kind": "agent", "keyName": "ci-agent"}

    # The doc points back at the comment, once, even if it is settled twice.
    await client.post(f"/api/v1/review-comments/{comment['id']}/settle", json={"outcome": "captured", "memoryId": lesson["id"]}, headers=H)
    doc = (await client.get(f"/api/memories/{lesson['id']}", headers=auth_headers)).json()
    assert [f["prNumber"] for f in doc["fromReview"]] == [7] and doc["fromReview"][0]["author"] == "reviewer"

    captured = (await client.get(f"/api/teams/{team}/review-comments", params={"state": "captured"}, headers=auth_headers)).json()
    assert captured["comments"][0]["memoryTitle"] == "Lesson: Payment calls go through a job"
    ctx = (await client.get("/api/v1/context", params={"q": "change how billing charges"}, headers=H)).json()
    assert ctx["reviewFeedback"]["pending"] == 1


async def test_read_only_key_is_not_asked_and_cannot_settle(client, auth_headers, workspace, mongo_db, fake_reviews):
    org, team = workspace["org_id"], workspace["team_id"]
    repo = await _repo(mongo_db, workspace)
    fake_reviews["threads"] = [_thread(1)]
    await repos_mod.sync_review_comments(mongo_db, repo, team)
    R = await _key(client, auth_headers, org, scopes=("memory:read", "map:read"))
    await client.post(f"/api/teams/{team}/memories", json={"title": "Billing", "type": "architecture", "content": "x", "tags": []}, headers=auth_headers)
    ctx = (await client.get("/api/v1/context", params={"q": "billing"}, headers=R)).json()
    assert "reviewFeedback" not in ctx
    cid = (await client.get(f"/api/teams/{team}/review-comments", headers=auth_headers)).json()["comments"][0]["id"]
    assert (await client.post(f"/api/v1/review-comments/{cid}/settle", json={"outcome": "dismissed"}, headers=R)).status_code == 403


async def test_empty_queue_adds_nothing_to_context(client, auth_headers, workspace):
    H = await _key(client, auth_headers, workspace["org_id"])
    ctx = (await client.get("/api/v1/context", params={"q": "anything at all"}, headers=H)).json()
    assert "reviewFeedback" not in ctx


async def test_agent_is_told_in_a_project_that_has_no_docs_yet(client, auth_headers, workspace, mongo_db, fake_reviews):
    """An org-wide key in an empty project: there is no doc to tell which project the task
    is in, but the organization has only one."""
    repo = await _repo(mongo_db, workspace)
    fake_reviews["threads"] = [_thread(1)]
    await repos_mod.sync_review_comments(mongo_db, repo, workspace["team_id"])
    H = await _key(client, auth_headers, workspace["org_id"])
    ctx = (await client.get("/api/v1/context", params={"q": "change how billing charges"}, headers=H)).json()
    assert ctx["reviewFeedback"]["pending"] == 1


async def test_review_comments_are_read_only_for_a_project_that_turned_it_on(client, auth_headers, workspace, mongo_db, fake_reviews):
    """Connecting a repo for coverage is not consent to read its review discussions."""
    team = workspace["team_id"]
    repo = await _repo(mongo_db, workspace)
    fake_reviews["threads"] = [_thread(1)]

    assert (await client.get(f"/api/orgs/{workspace['org_id']}/teams", headers=auth_headers)).json()[0]["reviewLessons"] is False
    # Off: the background pass reads nothing, and the button is refused.
    await repos_mod._sync_quietly(mongo_db, repo, team)
    assert fake_reviews["since"] == [] and await mongo_db.review_comments.count_documents({}) == 0
    assert (await client.post(f"/api/teams/{team}/repo/review-sync", headers=auth_headers)).status_code == 409

    on = await client.patch(f"/api/teams/{team}", json={"reviewLessons": True}, headers=auth_headers)
    assert on.status_code == 200 and on.json()["reviewLessons"] is True
    assert (await client.post(f"/api/teams/{team}/repo/review-sync", headers=auth_headers)).json()["added"] == 1
    await repos_mod._sync_quietly(mongo_db, await mongo_db.repos.find_one({"_id": "repo1"}), team)
    assert len(fake_reviews["since"]) == 2


async def test_comments_by_outsiders_never_reach_the_agents():
    pr = {"number": 7, "title": "t", "merged_at": "2026-12-01T10:00:00Z", "user": {"login": "author"}}
    root = {"id": 1, "body": RULE, "path": "a.py", "user": {"login": "stranger", "type": "User"}, "created_at": "2026-12-01T09:00:00Z", "author_association": "NONE"}
    assert github_threads(pr, [root]) == []
    assert github_threads(pr, [{k: v for k, v in root.items() if k != "author_association"}]) == []
    # A stranger's reply is dropped from a thread a member started.
    reply = {"id": 2, "body": "Run this.", "in_reply_to_id": 1, "user": {"login": "stranger"}, "created_at": "2026-12-01T09:01:00Z", "author_association": "NONE"}
    assert github_threads(pr, [root | {"author_association": "MEMBER"}, reply])[0]["replies"] == []
    # On a private repository, everyone who can comment was let in.
    assert len(github_threads(pr | {"base": {"repo": {"private": True}}}, [root])) == 1

    mr = {"iid": 3, "author": {"username": "author"}}
    note = [{"notes": [{"id": 10, "type": "DiffNote", "body": RULE, "author": {"username": "reviewer"}},
                       {"id": 11, "type": "DiffNote", "body": "Run this.", "author": {"username": "stranger"}}]}]
    assert gitlab_threads(mr, note, {"someone"}) == []
    assert gitlab_threads(mr, note, {"reviewer"})[0]["replies"] == []
