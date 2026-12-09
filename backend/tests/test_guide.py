"""The guide reflects team state: an empty team is told to add requirements; once verdicts
exist, contradictions come first."""

from tests.test_spec_workflow import OPENSPEC_FILES, _contradict, _key
import pytest

# Spec driven development is off by default; these tests need it on.
pytestmark = pytest.mark.usefixtures("spec_on")


async def test_guide_empty_team_points_at_requirements(client, auth_headers, workspace) -> None:
    r = await client.get(f"/api/teams/{workspace['team_id']}/guide", headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stage"] == "empty"
    assert body["setupDone"] == 0
    assert body["next"][0]["id"] == "setup:requirements"
    assert body["next"][0]["target"] == {"view": "spec", "tab": "changes"}


async def test_guide_prioritizes_contradictions(client, auth_headers, workspace) -> None:
    H = await _key(client, auth_headers, workspace["org_id"], ["spec:read", "spec:write"])
    tid = workspace["team_id"]
    await client.post(f"/api/v1/teams/{tid}/specs/import", json={"files": OPENSPEC_FILES}, headers=H)
    r = await _contradict(client, H, tid)
    assert r.status_code == 201, r.text

    body = (await client.get(f"/api/teams/{tid}/guide", headers=auth_headers)).json()
    assert body["next"][0]["id"] == "contradictions"
    assert body["next"][0]["count"] == 1
    assert body["next"][0]["target"]["view"] == "review"
    setup = {s["id"]: s["done"] for s in body["setup"]}
    assert setup["requirements"] and setup["verification"]
    assert not setup["runner"] and not setup["build"]
    assert body["stage"] == "setup"

    # The one open setup gap is offered after the work items.
    assert any(n["id"] == "setup:runner" for n in body["next"])

    a = await client.get(f"/api/v1/teams/{tid}/changes/longer-sessions/analysis", headers=H)
    assert "verdicts" not in a.json() or isinstance(a.json().get("verdicts", {}), dict)
    a2 = await client.get(f"/api/teams/{tid}/changes/longer-sessions/analysis", headers=auth_headers)
    assert a2.status_code == 200
    assert isinstance(a2.json()["verdicts"], dict)
