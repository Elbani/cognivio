"""Authoring: requirements by hand, drafting (model stubbed), extraction, export, CI results."""

from __future__ import annotations

import io
import zipfile

import pytest

from app.specs import ci, drafting, export
from app.specs.parsers import parse_files
from tests.test_specs_api import OPENSPEC_FILES, _key

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("spec_on")]


async def test_create_requirement_lands_in_a_change_then_merges(client, auth_headers, workspace) -> None:
    tid = workspace["team_id"]
    r = await client.post(f"/api/teams/{tid}/requirements", json={
        "group": "Billing", "title": "Invoices are immutable",
        "statement": "Once issued, an invoice SHALL never change.",
        "criteria": ["WHEN an issued invoice is edited THEN the API returns 409"],
        "citedPaths": ["./backend/app/billing.py"], "citedTests": ["tests/test_billing.py::test_invoice_immutable"],
    }, headers=auth_headers)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["key"] == "billing/invoices-are-immutable" and body["status"] == "proposed"
    assert body["citedPaths"] == ["backend/app/billing.py"]
    assert body["citedTests"] == ["tests/test_billing.py::test_invoice_immutable"]
    assert body["changeName"].startswith("authored-")

    dup = await client.post(f"/api/teams/{tid}/requirements", json={"group": "billing", "title": "Invoices are immutable"}, headers=auth_headers)
    assert dup.status_code == 409

    changes = (await client.get(f"/api/teams/{tid}/changes", headers=auth_headers)).json()["changes"]
    assert changes[0]["deltas"][0]["key"] == "billing/invoices-are-immutable"
    merged = await client.patch(f"/api/teams/{tid}/changes/{changes[0]['name']}", json={"status": "merged"}, headers=auth_headers)
    assert merged.status_code == 200
    live = (await client.get(f"/api/teams/{tid}/requirements/billing/invoices-are-immutable", headers=auth_headers)).json()
    assert live["status"] == "active"

    direct = await client.post(f"/api/teams/{tid}/requirements", json={"group": "billing", "title": "Refunds reference invoices", "direct": True}, headers=auth_headers)
    assert direct.json()["status"] == "active" and direct.json()["changeName"] is None


async def test_delete_requirement_hard_for_untouched_proposed_else_retire(client, auth_headers, workspace) -> None:
    tid = workspace["team_id"]
    await client.post(f"/api/teams/{tid}/requirements", json={"group": "x", "title": "Draft one"}, headers=auth_headers)
    d = await client.delete(f"/api/teams/{tid}/requirements/x/draft-one", headers=auth_headers)
    assert d.json()["outcome"] == "deleted"
    assert (await client.get(f"/api/teams/{tid}/requirements/x/draft-one", headers=auth_headers)).status_code == 404
    await client.post(f"/api/teams/{tid}/requirements", json={"group": "x", "title": "Live one", "direct": True}, headers=auth_headers)
    d2 = await client.delete(f"/api/teams/{tid}/requirements/x/live-one", headers=auth_headers)
    assert d2.json()["outcome"] == "removed"


async def test_edit_change_deltas_and_design(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    r = await client.patch(f"/api/teams/{tid}/changes/longer-sessions", json={
        "design": "Use a sliding window keyed on last activity.",
        "deltas": [
            {"key": "auth/refresh-tokens", "title": "Refresh tokens", "statement": "The system SHALL issue rotating refresh tokens.", "criteria": ["WHEN a refresh token is used THEN a new one is issued and the old one is revoked"], "delta": "added", "group": "auth"},
        ],
    }, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["design"].startswith("Use a sliding")
    assert len(r.json()["deltas"]) == 1
    row = (await client.get(f"/api/teams/{tid}/requirements/auth/refresh-tokens", headers=auth_headers)).json()
    assert "rotating" in row["statement"]  # the proposed row followed the edited delta


async def test_draft_without_key_returns_agent_prompt_and_with_key_applies(client, auth_headers, workspace, monkeypatch) -> None:
    tid = workspace["team_id"]
    r = await client.post(f"/api/teams/{tid}/changes/draft", json={"description": "Users can export their data as CSV from the settings page."}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["draft"] is None
    assert "draft_change" in r.json()["agentPrompt"]

    await client.put(f"/api/orgs/{workspace['org_id']}/llm", json={"apiKey": "sk-ant-test-key-1234"}, headers=auth_headers)

    async def fake_model(cfg, system, user):
        assert "CSV" in user and "Existing requirements" in user
        return {
            "title": "CSV export", "summary": "Let users export their data.", "design": "",
            "requirements": [
                {"group": "Export", "title": "Export as CSV", "statement": "The system SHALL export the user's data as CSV.",
                 "criteria": ["WHEN the user clicks Export THEN a CSV downloads within 5 seconds"], "files": ["backend/app/export.py"], "delta": "added", "key": ""},
            ],
            "tasks": ["Add export endpoint", "Add settings button"],
            "questions": [{"question": "Should exports include deleted items?", "options": ["Yes", "No"]}],
        }

    monkeypatch.setattr(drafting, "_call_model", fake_model)
    r = await client.post(f"/api/teams/{tid}/changes/draft", json={"description": "Users can export their data as CSV from the settings page.", "apply": True}, headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["draft"]["requirements"][0]["group"] == "export"
    assert body["applied"]["change"]["name"] == "csv-export" and body["applied"]["questions"] == 1
    row = (await client.get(f"/api/teams/{tid}/requirements/export/export-as-csv", headers=auth_headers)).json()
    assert row["status"] == "proposed" and row["citedPaths"] == ["backend/app/export.py"]
    qs = (await client.get(f"/api/teams/{tid}/questions", params={"status": "open"}, headers=auth_headers)).json()["questions"]
    assert qs[0]["changeName"] == "csv-export"

    # Review-then-apply path: the user edits the draft in the UI and posts it back.
    r = await client.post(f"/api/teams/{tid}/changes/draft/apply", json={"name": "csv-export-v2", "draft": {
        "title": "CSV export v2", "summary": "", "requirements": [{"group": "export", "title": "Include headers", "statement": "The CSV SHALL include a header row.", "criteria": ["WHEN exported THEN row 1 holds column names"], "files": [], "delta": "added", "key": ""}],
        "tasks": [], "questions": [],
    }}, headers=auth_headers)
    assert r.status_code == 201 and r.json()["change"]["name"] == "csv-export-v2"


async def test_extract_requires_repo(client, auth_headers, workspace) -> None:
    r = await client.post(f"/api/teams/{workspace['team_id']}/specs/extract", headers=auth_headers)
    assert r.status_code == 404


def test_pick_extraction_files() -> None:
    docs, tests = drafting.pick_extraction_files([
        "README.md", "docs/architecture.md", "src/app.py", "tests/test_auth.py", "src/auth.test.ts", "tests/fixtures/img.png", "package-lock.json",
    ])
    assert docs == ["README.md", "docs/architecture.md"]
    assert tests == ["tests/test_auth.py", "src/auth.test.ts"]


async def test_export_round_trips_through_the_importer(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    await client.patch(f"/api/teams/{tid}/requirements/auth/session-expiry", json={"citedTests": ["tests/test_auth.py::test_expiry"]}, headers=auth_headers)

    r = await client.get(f"/api/teams/{tid}/specs/export", headers=auth_headers)
    assert r.status_code == 200
    files = r.json()["files"]
    paths = sorted(f["path"] for f in files)
    assert "openspec/specs/auth/spec.md" in paths
    assert "openspec/changes/longer-sessions/proposal.md" in paths
    assert "openspec/changes/longer-sessions/tasks.md" in paths
    assert "openspec/changes/longer-sessions/specs/auth/spec.md" in paths
    spec = next(f["content"] for f in files if f["path"] == "openspec/specs/auth/spec.md")
    assert "### Requirement: Session expiry" in spec and "#### Scenario: Idle session" in spec
    assert "Tests: tests/test_auth.py::test_expiry" in spec
    delta = next(f["content"] for f in files if f["path"].endswith("changes/longer-sessions/specs/auth/spec.md"))
    assert "## ADDED Requirements" in delta and "## MODIFIED Requirements" in delta and "## REMOVED Requirements" in delta

    # What we export, we can import back with the same keys.
    parsed = parse_files(files)
    assert {r.key for r in parsed.requirements} == {"auth/session-expiry", "auth/password-rules"}
    assert parsed.changes[0].name == "longer-sessions"
    assert {(r.key, r.delta) for r in parsed.changes[0].requirements} == {("auth/refresh-tokens", "added"), ("auth/session-expiry", "modified"), ("auth/password-rules", "removed")}

    z = await client.get(f"/api/teams/{tid}/specs/export.zip", headers=auth_headers)
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert "openspec/specs/auth/spec.md" in names

    md = (await client.get(f"/api/teams/{tid}/specs/export", params={"format": "markdown"}, headers=auth_headers)).json()
    assert [f["path"] for f in md["files"]] == ["specs/auth.md"]

    agent = await client.get(f"/api/v1/teams/{tid}/specs/export", headers=H)
    assert agent.status_code == 200 and agent.json()["fileCount"] == len(files)


async def test_ci_results_become_verdicts(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    await client.patch(f"/api/teams/{tid}/requirements/auth/password-rules", json={"citedTests": ["tests/test_auth.py::test_password_min_length"]}, headers=auth_headers)

    r = await client.post(f"/api/v1/teams/{tid}/test-results", json={
        "ref": {"pr": "acme/app#9", "commit": "c0ffee"},
        "results": [
            {"test": "tests/test_auth.py::test_password_min_length", "status": "passed"},
            {"test": "tests/test_auth.py::test_expiry_returns_401[auth/session-expiry]", "status": "failed", "message": "assert 403 == 401"},
            {"test": "tests/test_unrelated.py::test_x", "status": "passed"},
        ],
    }, headers=H)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["counts"] == {"satisfied": 1, "contradicted": 1}
    assert sorted(body["matchedRequirements"]) == ["auth/password-rules", "auth/session-expiry"]
    assert body["unmatchedTests"] == ["tests/test_unrelated.py::test_x"]

    ev = (await client.get(f"/api/teams/{tid}/requirements/auth/session-expiry/evidence", headers=auth_headers)).json()["evidence"]
    assert ev[0]["actor"] == "ci" and "assert 403 == 401" in ev[0]["evidence"]
    recons = (await client.get(f"/api/teams/{tid}/reconciliations", params={"status": "open"}, headers=auth_headers)).json()["reconciliations"]
    assert recons[0]["requirementKey"] == "auth/session-expiry"

    nothing = await client.post(f"/api/teams/{tid}/test-results", json={"results": [{"test": "nope", "status": "passed"}]}, headers=auth_headers)
    assert nothing.status_code == 201 and nothing.json()["recorded"] == 0


def test_map_results_pure_shapes() -> None:
    assert ci._KEY_IN_NAME.findall("test_x[auth/session-expiry]") == ["auth/session-expiry"]
    assert ci._matches({"key": "a/b", "citedTests": ["test_auth.py::test_b"]}, "tests/test_auth.py::test_b")
    assert not ci._matches({"key": "a/b", "citedTests": []}, "tests/test_other.py")


def test_export_scenarios_from_criteria() -> None:
    block = export.requirement_block({"key": "g/x", "title": "X", "statement": "S SHALL x.", "criteria": ["WHEN a THEN b", "plain rule"], "scenarios": [], "citedPaths": ["a.py"]})
    assert "### Requirement: X" in block and "Files: a.py" in block
    assert "- **WHEN** a" in block and "- **THEN** b" in block
    assert "#### Scenario: Acceptance" in block and "- plain rule" in block
