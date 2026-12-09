"""The build queue: plan, build, then an independent verification. See app/specs/builds.py."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.test_specs_api import _key

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]

C1 = "WHEN the user clicks Export THEN a CSV with one row per order downloads"
C2 = "The file has a header row"
CHANGE = {
    "name": "export-orders",
    "title": "Export orders as CSV",
    "summary": "Support asks for this every week.",
    "requirements": [{
        "key": "orders/export-csv", "title": "Export orders as CSV",
        "statement": "A signed-in user can download their orders as a CSV file.",
        "criteria": [C1, C2],
        "nonGoals": ["No Excel format"],
    }],
    "tasks": ["Add the export endpoint", "Add the button"],
    "nonGoals": ["No scheduled exports"],
}


async def _setup(client, auth_headers, workspace):
    tid = workspace["team_id"]
    r = await client.post(f"/api/teams/{tid}/changes", json=CHANGE, headers=auth_headers)
    assert r.status_code == 201, r.text
    H = await _key(client, auth_headers, workspace["org_id"], ["memory:read", "memory:write"])
    return tid, H


def _url(tid, tail=""):
    return f"/api/teams/{tid}/changes/export-orders/build{tail}"


async def _claim(client, tid, H):
    return (await client.post(f"/api/v1/teams/{tid}/builds/claim", headers=H)).json()["build"]


async def _report(client, tid, H, order, **body):
    return await client.post(
        f"/api/v1/teams/{tid}/changes/export-orders/build/report", json={"runId": order["runId"], "outcome": "ok", **body}, headers=H
    )


async def test_plan_comes_first_and_its_questions_block_the_build(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    assert await _claim(client, tid, H) is None

    q = await client.post(_url(tid), headers=auth_headers)
    assert q.status_code == 200 and q.json()["build"]["phase"] == "plan"
    order = await _claim(client, tid, H)
    assert order["phase"] == "plan"
    for needle in ("planning pass", "Do not create, edit or delete any file", "## Questions", "orders/export-csv", C2, "No scheduled exports"):
        assert needle in order["prompt"], needle
    # Planning does not start the change, and a second runner gets nothing.
    c = (await client.get(f"/api/teams/{tid}/changes/export-orders", headers=auth_headers)).json()
    assert c["status"] == "proposed" and c["build"]["state"] == "running"
    assert await _claim(client, tid, H) is None

    r = await _report(client, tid, H, order, plan="## Plan\n1. Add GET /orders/export in src/orders.py", questions=["Which columns go in the file?"])
    assert r.status_code == 200, r.text
    b = r.json()["build"]
    assert b["state"] == "planned" and b["plan"]["questions"] == 1 and "src/orders.py" in b["plan"]["text"]

    # The agent's question is now a question for people, and it blocks the build.
    qs = (await client.get(f"/api/teams/{tid}/questions", params={"status": "open"}, headers=auth_headers)).json()["questions"]
    assert [x["question"] for x in qs] == ["Which columns go in the file?"]
    blocked = await client.post(_url(tid), headers=auth_headers)
    assert blocked.status_code == 409 and "open question" in blocked.json()["detail"]

    # Planning again replaces the open question of the last plan, it does not add to it.
    await client.post(_url(tid), json={"phase": "plan"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H), plan="## Plan\n1. Add GET /orders/export in src/orders.py", questions=["What columns should the CSV have?"])
    qs = (await client.get(f"/api/teams/{tid}/questions", params={"status": "open"}, headers=auth_headers)).json()["questions"]
    assert [x["question"] for x in qs] == ["What columns should the CSV have?"]
    await client.patch(f"/api/teams/{tid}/questions/{qs[0]['id']}", json={"answer": "Order id, date and total."}, headers=auth_headers)
    approved = await client.post(_url(tid), headers=auth_headers)
    assert approved.status_code == 200 and approved.json()["build"]["phase"] == "build"
    order = await _claim(client, tid, H)
    assert order["phase"] == "build" and order["branch"] == "spec/export-orders"
    for needle in ("Order id, date and total.", "The plan a person approved", "src/orders.py", "task_id: t1", "Do not record verdicts on your own work", "Do not push"):
        assert needle in order["prompt"], needle
    c = (await client.get(f"/api/teams/{tid}/changes/export-orders", headers=auth_headers)).json()
    assert c["status"] == "in_progress"


async def test_build_is_verified_by_a_second_run_before_review(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    assert (await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)).json()["build"]["phase"] == "build"
    order = await _claim(client, tid, H)
    built = await _report(client, tid, H, order, branch="spec/export-orders", commit="abc1234", message="Built both tasks.")
    # Not in review yet: the verification queued itself.
    assert built.json()["build"]["state"] == "queued" and built.json()["build"]["phase"] == "verify"

    order = await _claim(client, tid, H)
    assert order["phase"] == "verify" and order["branch"] == "spec/export-orders"
    for needle in ("You did not write this code", "copied word for word", '"verdicts"', C1, "Do not build", "No Excel format"):
        assert needle in order["prompt"], needle
    assert "task_id" not in order["prompt"]  # the verifier gets the spec, not the author's task list

    done = await _report(
        client, tid, H, order, branch="spec/export-orders", commit="abc1234", prUrl="https://github.com/acme/shop/pull/9",
        changedFiles=["src/orders.py"],
        tests={"command": "pytest -q", "passed": True, "output": "12 passed"},
        testResults=[{"test": "tests/test_orders.py::test_export_rows", "status": "passed"}, {"test": "tests/test_other.py::test_x", "status": "passed"}],
        verdicts=[{"key": "orders/export-csv", "criterion": C1, "verdict": "satisfied", "evidence": "export() streams one row per order.",
                   "files": ["src/orders.py"], "test": "tests/test_orders.py::test_export_rows"}],
    )
    assert done.status_code == 200, done.text
    b = done.json()["build"]
    assert b["state"] == "review" and b["prUrl"].endswith("/pull/9") and b["tests"]["passed"] is True
    assert b["verify"]["counts"] == {"satisfied": 1}
    # The criterion the verifier never mentioned is listed, not hidden.
    assert b["verify"]["notChecked"] == [{"key": "orders/export-csv", "criterion": C2}] and b["verify"]["untested"] == []

    # The test run is evidence of its own, matched through the test the verifier named.
    ci_ev = await mongo_db.evidence.find_one({"teamId": tid, "actor": "ci"})
    assert ci_ev["requirementKey"] == "orders/export-csv" and ci_ev["verdict"] == "satisfied"
    ev = await mongo_db.evidence.find_one({"teamId": tid, "requirementKey": "orders/export-csv", "actor": "verifier"})
    assert ev["actor"] == "verifier" and "Test: tests/test_orders.py::test_export_rows" in ev["evidence"]
    req = await mongo_db.requirements.find_one({"teamId": tid, "key": "orders/export-csv"})
    assert req["citedTests"] == ["tests/test_orders.py::test_export_rows"] and "src/orders.py" in req["citedPaths"]
    c = (await client.get(f"/api/teams/{tid}/changes/export-orders", headers=auth_headers)).json()
    assert c["prRefs"] == ["https://github.com/acme/shop/pull/9"]


async def test_failing_tests_and_contradictions_do_not_reach_review_quietly(client, auth_headers, workspace) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H), branch="spec/export-orders")
    order = await _claim(client, tid, H)
    r = await _report(
        client, tid, H, order, tests={"command": "pytest -q", "passed": False, "output": "1 failed: test_export_header"},
        verdicts=[{"key": "orders/export-csv", "criterion": C2, "verdict": "contradicted", "evidence": "No header line is written."},
                  {"key": "orders/export-csv", "criterion": C1, "verdict": "satisfied", "evidence": "Rows are written."}],
    )
    b = r.json()["build"]
    assert b["state"] == "failed" and "tests fail" in b["message"] and "test_export_header" in b["message"]
    assert b["verify"]["counts"] == {"contradicted": 1, "satisfied": 1}
    assert b["verify"]["untested"] == [{"key": "orders/export-csv", "criterion": C1}]  # accepted with no test behind it
    # The contradiction is a decision waiting for a reviewer.
    recs = (await client.get(f"/api/teams/{tid}/reconciliations", params={"status": "open"}, headers=auth_headers)).json()["reconciliations"]
    assert [x["requirementKey"] for x in recs] == ["orders/export-csv"]

    # A verifier that could not run is reported as such, and the build still reaches review.
    await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    await _report(client, tid, H, await _claim(client, tid, H), branch="spec/export-orders")
    r = await _report(client, tid, H, await _claim(client, tid, H), verifyError="The verifier's answer had no JSON block.")
    b = r.json()["build"]
    assert b["state"] == "review" and b["verify"]["error"] and len(b["verify"]["notChecked"]) == 2


async def test_dead_runner_loses_its_claim_and_cancel_and_scopes(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    assert (await client.post(_url(tid), headers=auth_headers)).status_code == 409  # already queued
    first = await _claim(client, tid, H)
    await mongo_db.changes.update_one({"teamId": tid, "name": "export-orders"}, {"$set": {"build.claimedAt": datetime.now(timezone.utc) - timedelta(hours=3)}})
    second = await _claim(client, tid, H)
    assert second and second["runId"] != first["runId"] and second["phase"] == "build"
    late = await _report(client, tid, H, first, branch="x")
    assert late.status_code == 409

    failed = await client.post(
        f"/api/v1/teams/{tid}/changes/export-orders/build/report", json={"runId": second["runId"], "outcome": "failed", "message": "agent crashed"}, headers=H
    )
    assert failed.json()["build"]["state"] == "failed"
    requeued = await client.post(_url(tid), json={"phase": "build"}, headers=auth_headers)
    assert requeued.status_code == 200 and requeued.json()["build"]["attempt"] == 2
    cancelled = await client.delete(_url(tid), headers=auth_headers)
    assert cancelled.status_code == 200 and cancelled.json()["build"] is None

    R = await _key(client, auth_headers, workspace["org_id"], ["memory:read"])
    assert (await client.post(f"/api/v1/teams/{tid}/builds/claim", headers=R)).status_code == 403
    await client.post(f"/api/teams/{tid}/changes", json={"name": "empty", "title": "Empty"}, headers=auth_headers)
    r = await client.post(f"/api/teams/{tid}/changes/empty/build", headers=auth_headers)
    assert r.status_code == 409 and "no requirements" in r.json()["detail"]


async def test_a_second_change_cannot_silently_reuse_a_requirement_key(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    other = {**CHANGE, "name": "export-for-support", "title": "Export for support",
             "requirements": [{**CHANGE["requirements"][0], "criteria": ["The first line is the header"]}]}
    # While the first change is open, its key is taken, for people and for agents.
    r = await client.post(f"/api/teams/{tid}/changes", json=other, headers=auth_headers)
    assert r.status_code == 409 and "already proposed by the change" in r.json()["detail"]
    assert (await client.post(f"/api/v1/teams/{tid}/changes", json=other, headers=H)).status_code == 409
    assert await mongo_db.changes.count_documents({"teamId": tid}) == 1

    # Proposing the same change again with new text keeps the stored requirement in step.
    again = {**CHANGE, "requirements": [{**CHANGE["requirements"][0], "criteria": [C1]}]}
    assert (await client.post(f"/api/teams/{tid}/changes", json=again, headers=auth_headers)).status_code == 201
    assert (await mongo_db.requirements.find_one({"teamId": tid, "key": "orders/export-csv"}))["criteria"] == [C1]

    # Once the first change is archived without merging, the key is free. What was recorded
    # against the old text does not carry over.
    await client.post(f"/api/v1/teams/{tid}/verifications", json={"results": [{"key": "orders/export-csv", "verdict": "contradicted", "criterion": C1}]}, headers=H)
    await client.patch(f"/api/teams/{tid}/changes/export-orders", json={"status": "archived"}, headers=auth_headers)
    assert (await client.post(f"/api/teams/{tid}/changes", json=other, headers=auth_headers)).status_code == 201
    row = await mongo_db.requirements.find_one({"teamId": tid, "key": "orders/export-csv"})
    assert row["criteria"] == ["The first line is the header"] and row["changeName"] == "export-for-support" and "lastVerdict" not in row
    recs = (await client.get(f"/api/teams/{tid}/reconciliations", params={"status": "open"}, headers=auth_headers)).json()["reconciliations"]
    assert recs == []

    # A live requirement can only be changed by marking it modified.
    await client.patch(f"/api/teams/{tid}/changes/export-for-support", json={"status": "merged"}, headers=auth_headers)
    third = {**other, "name": "third"}
    r = await client.post(f"/api/teams/{tid}/changes", json=third, headers=auth_headers)
    assert r.status_code == 409 and "Mark it as modified" in r.json()["detail"]
    third["requirements"] = [{**third["requirements"][0], "delta": "modified"}]
    assert (await client.post(f"/api/teams/{tid}/changes", json=third, headers=auth_headers)).status_code == 201


async def test_the_app_knows_whether_a_runner_is_connected(client, auth_headers, workspace, mongo_db) -> None:
    tid, H = await _setup(client, auth_headers, workspace)
    r = (await client.get(f"/api/teams/{tid}/specs/runner", headers=auth_headers)).json()
    assert r["everSeen"] is False and r["connected"] is False
    guide = (await client.get(f"/api/teams/{tid}/guide", headers=auth_headers)).json()
    assert {s["id"]: s["done"] for s in guide["setup"]} == {"requirements": True, "runner": False, "build": False, "verification": False}
    assert [s for s in guide["setup"] if s["id"] == "runner"][0]["target"] == {"view": "spec", "tab": "setup"}

    # A check-in with nothing to do still counts as a sign of life.
    assert await _claim(client, tid, H) is None
    r = (await client.get(f"/api/teams/{tid}/specs/runner", headers=auth_headers)).json()
    assert r["connected"] is True and r["keyName"] == "agent" and r["noPush"] is False
    await client.post(f"/api/v1/teams/{tid}/builds/claim", json={"runner": {"noPush": True, "tests": True}}, headers=H)
    r = (await client.get(f"/api/teams/{tid}/specs/runner", headers=auth_headers)).json()
    assert r["noPush"] is True and r["tests"] is True
    guide = (await client.get(f"/api/teams/{tid}/guide", headers=auth_headers)).json()
    assert [s["done"] for s in guide["setup"] if s["id"] == "runner"] == [True]

    # Silent for a while: shown as not connected, but known.
    await mongo_db.teams.update_one({"_id": tid}, {"$set": {"specRunner.seenAt": datetime.now(timezone.utc) - timedelta(minutes=10)}})
    r = (await client.get(f"/api/teams/{tid}/specs/runner", headers=auth_headers)).json()
    assert r["connected"] is False and r["everSeen"] is True
