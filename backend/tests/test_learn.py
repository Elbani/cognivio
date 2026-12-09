"""The sample project seeds a practice team; lesson progress reflects real actions."""


async def test_sample_seeds_and_progress_tracks(client, auth_headers, workspace, spec_on) -> None:
    tid = workspace["team_id"]
    p0 = (await client.get(f"/api/teams/{tid}/learn", headers=auth_headers)).json()
    assert p0["done"] == 0 and p0["sampleLoaded"] is False
    ids = [l["id"] for l in p0["lessons"]]
    assert ids[0] == "what" and "verify" in ids and "merge" in ids

    r = await client.post(f"/api/teams/{tid}/learn/sample", headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["imported"]["requirementCount"] == 3
    assert body["questionsAdded"] == 1 and body["verificationRecorded"] is True
    # Idempotent: nothing duplicates on a second load.
    again = (await client.post(f"/api/teams/{tid}/learn/sample", headers=auth_headers)).json()
    assert again["questionsAdded"] == 0 and again["verificationRecorded"] is False

    p1 = (await client.get(f"/api/teams/{tid}/learn", headers=auth_headers)).json()
    done = {l["id"]: l["done"] for l in p1["lessons"]}
    assert p1["sampleLoaded"] is True
    assert done["specify"] is True
    # The sample's own contradiction does not count as the learner's verification.
    assert done["verify"] is False and done["decide"] is False and done["clarify"] is False

    # Practice: answer the question, decide the contradiction, record a verdict by hand.
    q = (await client.get(f"/api/teams/{tid}/questions?status=open", headers=auth_headers)).json()["questions"][0]
    await client.patch(f"/api/teams/{tid}/questions/{q['id']}", json={"answer": "Browser sessions only"}, headers=auth_headers)
    rec = (await client.get(f"/api/teams/{tid}/reconciliations?status=open", headers=auth_headers)).json()["reconciliations"][0]
    r = await client.post(f"/api/teams/{tid}/reconciliations/{rec['id']}/resolve", json={"decision": "spec_right"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    r = await client.post(f"/api/teams/{tid}/verifications", headers=auth_headers, json={
        "ref": {"pr": "acme/app#413"},
        "results": [{"key": "auth/password-rules", "verdict": "satisfied", "criterion": "Too short", "evidence": "min_length=8 enforced"}],
    })
    assert r.status_code == 201, r.text
    p2 = (await client.get(f"/api/teams/{tid}/learn", headers=auth_headers)).json()
    done = {l["id"]: l["done"] for l in p2["lessons"]}
    assert done["clarify"] and done["decide"] and done["verify"]
    assert p2["done"] >= 4
