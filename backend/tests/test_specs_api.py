from __future__ import annotations

import pytest

from tests.test_spec_parsers import OPENSPEC_BASELINE, OPENSPEC_DELTA, OPENSPEC_PROPOSAL, OPENSPEC_TASKS, SPECKIT

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]


async def _key(client, auth_headers, org_id, scopes):
    r = await client.post(f"/api/orgs/{org_id}/keys", json={"name": "agent", "scopes": scopes}, headers=auth_headers)
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['key']}"}


OPENSPEC_FILES = [
    {"path": "openspec/specs/auth/spec.md", "content": OPENSPEC_BASELINE},
    {"path": "openspec/changes/longer-sessions/proposal.md", "content": OPENSPEC_PROPOSAL},
    {"path": "openspec/changes/longer-sessions/tasks.md", "content": OPENSPEC_TASKS},
    {"path": "openspec/changes/longer-sessions/specs/auth/spec.md", "content": OPENSPEC_DELTA},
]


async def test_agent_import_is_idempotent_and_retires_missing(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]

    first = await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    assert first.status_code == 200, first.text
    body = first.json()
    # 2 baseline + 1 proposed (the ADDED delta with no baseline row)
    assert body["created"] == 2 and body["updated"] == 0 and body["changes"] == 1
    assert body["requirementCount"] == 3
    assert body["formats"] == ["openspec"]

    listing = (await client.get(f"/api/v1/teams/{tid}/requirements", headers=H)).json()
    by_key = {r["key"]: r for r in listing["requirements"]}
    assert by_key["auth/session-expiry"]["status"] == "active"
    assert by_key["auth/refresh-tokens"]["status"] == "proposed"
    assert by_key["auth/refresh-tokens"]["changeName"] == "longer-sessions"
    assert by_key["auth/session-expiry"]["citedPaths"] == ["backend/app/api/auth.py"]

    # Re-import with one baseline requirement gone: update in place, retire the missing one.
    trimmed = OPENSPEC_BASELINE.split("### Requirement: Password rules")[0]
    second = await client.post(
        f"/api/v1/teams/{tid}/specs/import",
        json={"files": [{"path": "openspec/specs/auth/spec.md", "content": trimmed}]}, headers=H,
    )
    assert second.json()["updated"] == 1 and second.json()["removed"] == 1
    removed = (await client.get(f"/api/v1/teams/{tid}/requirements", params={"status": "removed"}, headers=H)).json()
    assert [r["key"] for r in removed["requirements"]] == ["auth/password-rules"]
    # Still exactly one row per key: no duplicates on re-import.
    total = (await client.get(f"/api/v1/teams/{tid}/requirements", headers=H)).json()["total"]
    assert total == 2


async def test_import_requires_write_scope(client, auth_headers, workspace) -> None:
    ro = await _key(client, auth_headers, workspace["org_id"], ["spec:read"])
    r = await client.post(
        f"/api/v1/teams/{workspace['team_id']}/specs/import", json={"files": OPENSPEC_FILES[:1]}, headers=ro
    )
    assert r.status_code == 403


async def test_verify_plan_and_record_verification(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)

    plan = await client.get(
        f"/api/v1/teams/{tid}/verify-plan",
        params={"files": "backend/app/api/auth.py,backend/app/core/security.py", "q": "session timeout"},
        headers=H,
    )
    assert plan.status_code == 200, plan.text
    body = plan.json()
    keys = [r["key"] for r in body["requirements"]]
    assert keys[0] == "auth/session-expiry"  # cites a changed file, so it comes first
    assert body["requirements"][0]["citesChangedFile"] is True
    assert "criteria" in body["requirements"][0]
    assert "satisfied" in body["instructions"]

    rec = await client.post(
        f"/api/v1/teams/{tid}/verifications",
        json={
            "ref": {"pr": "acme/app#42", "commit": "abc123"},
            "changedFiles": ["backend/app/api/auth.py"],
            "results": [
                {"key": "auth/password-rules", "verdict": "satisfied", "evidence": "min length enforced in schema"},
                {"key": "nope/missing", "verdict": "satisfied"},
            ],
        },
        headers=H,
    )
    assert rec.status_code == 201, rec.text
    out = rec.json()
    assert out["recorded"] == 1
    assert out["counts"] == {"satisfied": 1}
    assert out["unknownKeys"] == ["nope/missing"]
    # session-expiry cites the changed file but got no verdict: reported as uncovered
    assert [u["key"] for u in out["uncovered"]] == ["auth/session-expiry"]
    assert "1 uncovered" in out["summary"]

    contradict = await client.post(
        f"/api/v1/teams/{tid}/verifications",
        json={
            "ref": {"pr": "acme/app#42"},
            "results": [{
                "key": "auth/session-expiry", "verdict": "contradicted",
                "criterion": "Idle session: THEN the next request returns 401",
                "evidence": "auth.py now returns 403 on expiry", "files": ["backend/app/api/auth.py"],
            }],
        },
        headers=H,
    )
    assert contradict.json()["counts"] == {"contradicted": 1}
    assert "code or the spec" in contradict.json()["nextStep"]

    detail = (await client.get(f"/api/v1/teams/{tid}/requirements/auth/session-expiry", headers=H)).json()
    assert detail["lastVerdict"] == "contradicted"
    assert detail["verdictCounts"] == {"contradicted": 1}
    assert detail["recentEvidence"][0]["ref"] == {"pr": "acme/app#42"}
    assert detail["recentEvidence"][0]["criterion"].startswith("Idle session")

    # The PR gets linked to the change whose deltas include a verified requirement.
    changes = (await client.get(f"/api/v1/teams/{tid}/changes", headers=H)).json()["changes"]
    assert changes[0]["name"] == "longer-sessions"
    assert changes[0]["prRefs"] == ["acme/app#42"]

    cov = (await client.get(f"/api/v1/teams/{tid}/specs/coverage", headers=H)).json()
    assert cov["requirementCount"] == 3
    assert cov["byVerdict"]["contradicted"] == 1 and cov["byVerdict"]["satisfied"] == 1
    assert cov["verifiedCount"] == 2
    assert cov["changes"] == {"proposed": 1}


async def test_relevant_requirements_and_prime_context(client, auth_headers, workspace) -> None:
    # A Cognivio key: the knowledge-base scopes also grant the spec scopes.
    H = await _key(client, auth_headers, workspace["org_id"], ["memory:read", "memory:write"])
    tid = workspace["team_id"]
    await client.post(
        f"/api/v1/teams/{tid}/specs/import",
        json={"files": [{"path": "specs/003-password-reset/spec.md", "content": SPECKIT}]}, headers=H,
    )
    rel = await client.get(
        f"/api/v1/teams/{tid}/requirements/relevant", params={"q": "reset token expiry"}, headers=H
    )
    assert rel.status_code == 200
    assert rel.json()["requirements"][0]["key"] == "003-password-reset/FR-001"

    empty = await client.get(f"/api/v1/teams/{tid}/requirements/relevant", headers=H)
    assert empty.status_code == 422

    pack = await client.get("/api/v1/context", params={"q": "password reset token"}, headers=H)
    assert pack.status_code == 200
    reqs = pack.json().get("requirements", [])
    assert reqs and reqs[0]["key"].startswith("003-password-reset/")
    assert "verify_plan" in pack.json()["hint"]


async def test_propose_change_creates_proposed_rows(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    r = await client.post(
        f"/api/v1/teams/{tid}/changes",
        json={
            "name": "Rate limit resets",
            "title": "Rate limit password resets",
            "summary": "Stop abuse of the reset endpoint.",
            "requirements": [
                {"title": "Reset rate limit", "statement": "The system SHALL allow at most 5 resets per hour per email",
                 "criteria": ["WHEN a 6th request arrives within an hour THEN respond 429"], "delta": "added", "group": "auth"},
            ],
            "tasks": ["Add limiter", "Add test"],
        },
        headers=H,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "rate-limit-resets"
    assert body["status"] == "proposed"
    assert body["deltas"][0]["key"] == "auth/reset-rate-limit"
    assert [(t["id"], t["text"], t["done"]) for t in body["tasks"]] == [("t1", "Add limiter", False), ("t2", "Add test", False)]

    row = (await client.get(f"/api/v1/teams/{tid}/requirements/auth/reset-rate-limit", headers=H)).json()
    assert row["status"] == "proposed" and row["changeName"] == "rate-limit-resets"


async def test_human_routes_edit_merge_and_evidence(client, auth_headers, workspace) -> None:
    tid = workspace["team_id"]
    imp = await client.post(f"/api/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=auth_headers)
    assert imp.status_code == 200, imp.text

    listing = (await client.get(f"/api/teams/{tid}/requirements", headers=auth_headers)).json()
    assert listing["total"] == 3

    patched = await client.patch(
        f"/api/teams/{tid}/requirements/auth/session-expiry",
        json={"citedPaths": ["backend/app/api/auth.py", "./backend/app/core/security.py"], "tags": ["security"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["citedPaths"] == ["backend/app/api/auth.py", "backend/app/core/security.py"]

    # A reviewer records a verdict by hand.
    rec = await client.post(
        f"/api/teams/{tid}/verifications",
        json={"ref": {"pr": "acme/app#7"}, "results": [{"key": "auth/session-expiry", "verdict": "satisfied"}]},
        headers=auth_headers,
    )
    assert rec.status_code == 201
    ev = (await client.get(f"/api/teams/{tid}/requirements/auth/session-expiry/evidence", headers=auth_headers)).json()
    assert ev["evidence"][0]["actor"] == "human"
    recent = (await client.get(f"/api/teams/{tid}/specs/evidence", params={"pr": "acme/app#7"}, headers=auth_headers)).json()
    assert len(recent["evidence"]) == 1

    detail = (await client.get(f"/api/teams/{tid}/requirements/auth/session-expiry", headers=auth_headers)).json()
    assert detail["changes"][0]["name"] == "longer-sessions"

    # Merging the change folds its deltas into the live set.
    merged = await client.patch(f"/api/teams/{tid}/changes/longer-sessions", json={"status": "merged"}, headers=auth_headers)
    assert merged.status_code == 200, merged.text
    assert merged.json()["status"] == "merged"
    after = {r["key"]: r for r in (await client.get(f"/api/teams/{tid}/requirements", headers=auth_headers)).json()["requirements"]}
    assert after["auth/refresh-tokens"]["status"] == "active"
    assert "60 minutes" in after["auth/session-expiry"]["statement"]
    assert "auth/password-rules" not in after  # removed
    removed = (await client.get(f"/api/teams/{tid}/requirements", params={"status": "removed"}, headers=auth_headers)).json()
    assert [r["key"] for r in removed["requirements"]] == ["auth/password-rules"]

    missing = await client.get(f"/api/teams/{tid}/requirements/does/not/exist", headers=auth_headers)
    assert missing.status_code == 404


async def test_import_from_repo_requires_connection(client, auth_headers, workspace) -> None:
    r = await client.post(f"/api/teams/{workspace['team_id']}/specs/import-from-repo", headers=auth_headers)
    assert r.status_code == 404


async def test_verdict_files_become_cited_paths(client, auth_headers, workspace) -> None:
    """A requirement with no cited files links itself after the first verdict that names files.
    Unclear verdicts do not count: the agent was not sure it was looking at the right code."""
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    spec = "# Billing\n\n## Requirements\n\n### Requirement: Proration\nPlan changes SHALL be prorated to the day.\n\n#### Scenario: Upgrade\n- WHEN a plan is upgraded mid-cycle\n- THEN the invoice charges only the remaining days\n"
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": [{"path": "openspec/specs/billing/spec.md", "content": spec}]}, headers=H)
    before = (await client.get(f"/api/v1/teams/{tid}/requirements/billing/proration", headers=H)).json()
    assert before["citedPaths"] == []

    r = await client.post(f"/api/v1/teams/{tid}/verifications", headers=H, json={
        "ref": {"pr": "acme/app#77"},
        "results": [{"key": "billing/proration", "verdict": "unclear", "evidence": "could not find the proration code", "files": ["backend/app/api/billing.py"]}],
    })
    assert r.status_code == 201, r.text
    assert (await client.get(f"/api/v1/teams/{tid}/requirements/billing/proration", headers=H)).json()["citedPaths"] == []

    r = await client.post(f"/api/v1/teams/{tid}/verifications", headers=H, json={
        "ref": {"pr": "acme/app#78"},
        "results": [{"key": "billing/proration", "verdict": "satisfied", "criterion": "Upgrade", "evidence": "prorate() charges remaining days",
                     "files": ["./backend/app/billing/prorate.py", "backend/app/api/billing.py", "backend/app/api/billing.py"]}],
    })
    assert r.status_code == 201, r.text
    after = (await client.get(f"/api/v1/teams/{tid}/requirements/billing/proration", headers=H)).json()
    assert sorted(after["citedPaths"]) == ["backend/app/api/billing.py", "backend/app/billing/prorate.py"]
    # Now the requirement is matched to a diff touching those files.
    plan = await client.get(f"/api/v1/teams/{tid}/verify-plan", headers=H, params={"files": "backend/app/billing/prorate.py"})
    assert plan.status_code == 200, plan.text
    assert any(x["key"] == "billing/proration" for x in plan.json()["requirements"])
