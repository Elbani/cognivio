from __future__ import annotations

import pytest

from app.specs.lint import lint_requirement, lint_requirements
from tests.test_specs_api import OPENSPEC_FILES, _key

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]


# --- lint (pure) ---


def test_lint_flags_the_usual_problems() -> None:
    codes = {f["code"] for f in lint_requirement({
        "key": "x/a", "title": "A", "statement": "The system should respond quickly.",
        "criteria": [], "citedPaths": [],
    })}
    assert {"no-criteria", "vague-words", "weak-modal", "no-files"} <= codes

    clean = lint_requirement({
        "key": "x/b", "title": "B", "statement": "The system SHALL expire sessions after 30 minutes.",
        "criteria": ["WHEN a session is idle for 30 minutes THEN the next request returns 401"],
        "citedPaths": ["backend/app/api/auth.py"],
    })
    assert clean == []

    marker = lint_requirement({"key": "x/c", "title": "C", "statement": "Retain data for [NEEDS CLARIFICATION: how long]",
                               "criteria": ["WHEN x THEN y"], "citedPaths": ["a/b.py"]})
    assert any(f["code"] == "unresolved-marker" and f["severity"] == "error" for f in marker)

    dup = lint_requirements([
        {"key": "x/1", "title": "Same", "statement": "S SHALL a", "criteria": ["WHEN a THEN b"], "citedPaths": ["a.py/x.py"]},
        {"key": "x/2", "title": "same", "statement": "S SHALL b", "criteria": ["WHEN a THEN b"], "citedPaths": ["a.py/x.py"]},
    ])
    assert any(f["code"] == "duplicate-title" for f in dup["findings"])
    assert dup["counts"].get("warn", 0) >= 1


# --- questions + analysis ---


async def test_analyze_change_and_questions(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)

    a = await client.get(f"/api/v1/teams/{tid}/changes/longer-sessions/analysis", headers=H)
    assert a.status_code == 200, a.text
    body = a.json()
    assert body["change"]["name"] == "longer-sessions"
    assert "auth/session-expiry" in body["baseline"]
    assert body["lint"]["requirementCount"] == 2  # added + modified, not the removed one
    assert "ask_questions" in body["instructions"]
    assert body["questions"] == []

    q = await client.post(f"/api/v1/teams/{tid}/questions", json={"questions": [
        {"question": "Does the 60 minute idle limit also apply to API keys?", "options": ["Yes", "No, only browser sessions"], "changeName": "longer-sessions"},
        {"question": "Does the 60 minute idle limit also apply to API keys?", "changeName": "longer-sessions"},
    ]}, headers=H)
    assert q.status_code == 201, q.text
    rows = q.json()["questions"]
    assert len(rows) == 2 and rows[0]["id"] == rows[1]["id"]  # duplicate collapsed
    qid = rows[0]["id"]

    # human answers
    bad = await client.patch(f"/api/teams/{tid}/questions/{qid}", json={}, headers=auth_headers)
    assert bad.status_code == 422
    ans = await client.patch(f"/api/teams/{tid}/questions/{qid}", json={"answer": "No, only browser sessions"}, headers=auth_headers)
    assert ans.status_code == 200 and ans.json()["status"] == "answered"

    answered = (await client.get(f"/api/v1/teams/{tid}/questions", params={"status": "answered"}, headers=H)).json()["questions"]
    assert [x["id"] for x in answered] == [qid]
    again = (await client.get(f"/api/v1/teams/{tid}/changes/longer-sessions/analysis", headers=H)).json()
    assert again["questions"][0]["answer"] == "No, only browser sessions"

    lint = (await client.get(f"/api/teams/{tid}/specs/lint", headers=auth_headers)).json()
    assert lint["requirementCount"] == 3


# --- tasks ---


async def test_tasks_claim_complete_and_conflict(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)

    tasks = (await client.get(f"/api/v1/teams/{tid}/tasks", headers=H)).json()["tasks"]
    assert [t["text"] for t in tasks] == ["1.2 Add refresh endpoint"]  # 1.1 is done in tasks.md
    assert tasks[0]["id"] == "t2" and tasks[0]["changeName"] == "longer-sessions"

    claim = await client.post(f"/api/v1/teams/{tid}/changes/longer-sessions/tasks/t2", json={"action": "claim"}, headers=H)
    assert claim.status_code == 200, claim.text
    assert claim.json()["task"]["claimedBy"] == "agent:agent"
    assert claim.json()["change"]["status"] == "in_progress"

    # a second agent key cannot take it
    H2 = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    # (same key name "agent" in the fixture; simulate another holder by releasing then claiming as human)
    rel = await client.post(f"/api/v1/teams/{tid}/changes/longer-sessions/tasks/t2", json={"action": "release"}, headers=H2)
    assert rel.json()["task"]["claimedBy"] is None
    human = await client.post(f"/api/teams/{tid}/changes/longer-sessions/tasks/t2", json={"action": "claim"}, headers=auth_headers)
    assert human.status_code == 200
    conflict = await client.post(f"/api/v1/teams/{tid}/changes/longer-sessions/tasks/t2", json={"action": "claim"}, headers=H)
    assert conflict.status_code == 409

    added = await client.post(f"/api/v1/teams/{tid}/changes/longer-sessions/tasks", json={"text": "Write the migration", "requirementKeys": ["auth/refresh-tokens"]}, headers=H)
    assert added.status_code == 201 and added.json()["task"]["id"] == "t3"
    done = await client.post(f"/api/v1/teams/{tid}/changes/longer-sessions/tasks/t3", json={"action": "complete", "note": "done in PR 9"}, headers=H)
    assert done.json()["task"]["done"] is True and done.json()["task"]["note"] == "done in PR 9"
    open_tasks = (await client.get(f"/api/v1/teams/{tid}/tasks", headers=H)).json()["tasks"]
    assert [t["id"] for t in open_tasks] == ["t2"]


# --- reconciliation ---


async def _contradict(client, H, tid, pr="acme/app#42"):
    return await client.post(f"/api/v1/teams/{tid}/verifications", json={
        "ref": {"pr": pr},
        "results": [{"key": "auth/session-expiry", "verdict": "contradicted",
                     "criterion": "Idle session: THEN the next request returns 401",
                     "evidence": "returns 403", "files": ["backend/app/api/auth.py"]}],
    }, headers=H)


async def test_contradiction_opens_reconciliation_once_per_pr(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    assert (await _contradict(client, H, tid)).status_code == 201
    assert (await _contradict(client, H, tid)).status_code == 201  # same PR again: refreshed, not duplicated
    rows = (await client.get(f"/api/v1/teams/{tid}/reconciliations", headers=H)).json()["reconciliations"]
    assert len(rows) == 1
    assert rows[0]["requirementKey"] == "auth/session-expiry" and rows[0]["status"] == "open"
    assert rows[0]["ref"] == {"pr": "acme/app#42"}


async def test_resolve_code_right_opens_spec_change(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    await _contradict(client, H, tid)
    rid = (await client.get(f"/api/teams/{tid}/reconciliations", params={"status": "open"}, headers=auth_headers)).json()["reconciliations"][0]["id"]

    r = await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={
        "decision": "code_right", "note": "403 is what the SPA expects",
        "criteria": ["WHEN a session has been idle for 30 minutes THEN the next request returns 403"],
    }, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "code_right" and r.json()["resultChangeName"] == "reconcile-pr-42"

    change = (await client.get(f"/api/teams/{tid}/changes/reconcile-pr-42", headers=auth_headers)).json()
    delta = change["deltas"][0]
    assert delta["key"] == "auth/session-expiry" and delta["delta"] == "modified"
    assert delta["criteria"] == ["WHEN a session has been idle for 30 minutes THEN the next request returns 403"]
    # the baseline is untouched until the change merges
    req = (await client.get(f"/api/teams/{tid}/requirements/auth/session-expiry", headers=auth_headers)).json()
    assert "401" in req["criteria"][0]
    merged = await client.patch(f"/api/teams/{tid}/changes/reconcile-pr-42", json={"status": "merged"}, headers=auth_headers)
    assert merged.status_code == 200
    req = (await client.get(f"/api/teams/{tid}/requirements/auth/session-expiry", headers=auth_headers)).json()
    assert "403" in req["criteria"][0]

    # already resolved: a second resolve is a no-op
    again = await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={"decision": "dismissed"}, headers=auth_headers)
    assert again.json()["status"] == "code_right"


async def test_resolve_spec_right_adds_corrective_task(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    await _contradict(client, H, tid)
    rid = (await client.get(f"/api/teams/{tid}/reconciliations", headers=auth_headers)).json()["reconciliations"][0]["id"]
    r = await client.post(f"/api/teams/{tid}/reconciliations/{rid}/resolve", json={"decision": "spec_right"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    # The PR is linked to longer-sessions (its delta was verified), so the task lands there.
    assert body["resultChangeName"] == "longer-sessions" and body["resultTaskId"]
    tasks = (await client.get(f"/api/v1/teams/{tid}/tasks", params={"kind": "corrective"}, headers=H)).json()["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["requirementKeys"] == ["auth/session-expiry"]
    assert tasks[0]["text"].startswith("Fix auth/session-expiry")

    # dismissed counts as a false positive in the report
    await _contradict(client, H, tid, pr="acme/app#43")
    rid2 = (await client.get(f"/api/teams/{tid}/reconciliations", params={"status": "open"}, headers=auth_headers)).json()["reconciliations"][0]["id"]
    await client.post(f"/api/teams/{tid}/reconciliations/{rid2}/resolve", json={"decision": "dismissed", "note": "wrong file"}, headers=auth_headers)
    report = (await client.get(f"/api/teams/{tid}/specs/report", headers=auth_headers)).json()
    assert report["reconciliations"] == {"spec_right": 1, "dismissed": 1}
    assert report["flagAcceptRate"] == 0.5
    assert {p["pr"] for p in report["prs"]} == {"acme/app#42", "acme/app#43"}
    assert report["open"]["tasks"] >= 1
    assert any(r["key"] == "auth/session-expiry" for r in report["currentlyContradicted"])
