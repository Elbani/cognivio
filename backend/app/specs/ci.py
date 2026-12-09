"""Test results as evidence: executable verification that needs no model.

A CI job posts its test outcomes. Each requirement can cite tests (`citedTests`: test ids,
file paths, or name substrings), and a test can cite a requirement by putting its key in
the test name, for example `test_expiry_returns_401[auth/session-expiry]`. Every match
becomes a verdict: contradicted if any matched test failed, satisfied if all passed,
unclear if only skipped. Recorded as actor "ci" through the same evidence path as agent
verdicts, so the check run and the report see it the same way.
"""

from __future__ import annotations

import re

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.specs import service
from app.specs.models import RequirementStatus, VerificationIn, VerificationRef, VerificationResult, Verdict

_KEY_IN_NAME = re.compile(r"([a-z0-9][a-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)")


def _matches(req: dict, test_id: str) -> bool:
    for cited in req.get("citedTests", []):
        c = cited.strip()
        if c and (c == test_id or c in test_id or test_id.endswith(c)):
            return True
    return req["key"] in test_id


async def map_results(db: AsyncIOMotorDatabase, team_id: str, results: list[dict]) -> tuple[list[VerificationResult], list[str]]:
    """Fold raw test results into one verdict per requirement. Returns (results, unmatched test ids)."""
    reqs = [r async for r in db.requirements.find({"teamId": team_id, "status": {"$ne": RequirementStatus.removed.value}}, {"key": 1, "citedTests": 1})]
    per_req: dict[str, dict] = {}
    unmatched: list[str] = []
    for t in results:
        tid = str(t.get("test") or "").strip()
        status = str(t.get("status") or "").lower()
        if not tid:
            continue
        hit = False
        # A key written into the test name is the strongest signal; check it first.
        for m in _KEY_IN_NAME.findall(tid):
            for r in reqs:
                if r["key"] == m:
                    hit = True
                    _fold(per_req, r["key"], tid, status, t.get("message"))
        if not hit:
            for r in reqs:
                if _matches(r, tid):
                    hit = True
                    _fold(per_req, r["key"], tid, status, t.get("message"))
        if not hit:
            unmatched.append(tid)

    out: list[VerificationResult] = []
    for key, agg in per_req.items():
        if agg["failed"]:
            verdict, evidence = Verdict.contradicted, "Failed: " + "; ".join(agg["failed"][:3])
        elif agg["passed"]:
            verdict, evidence = Verdict.satisfied, f"{len(agg['passed'])} test(s) passed: " + ", ".join(agg["passed"][:3])
        else:
            verdict, evidence = Verdict.unclear, "Only skipped tests matched: " + ", ".join(agg["skipped"][:3])
        out.append(VerificationResult(key=key, verdict=verdict, criterion="cited tests", evidence=evidence[:4000], files=[]))
    return out, unmatched


def _fold(per_req: dict, key: str, tid: str, status: str, message: str | None) -> None:
    agg = per_req.setdefault(key, {"passed": [], "failed": [], "skipped": []})
    if status in ("passed", "pass", "ok", "success"):
        agg["passed"].append(tid)
    elif status in ("failed", "fail", "error", "errored"):
        agg["failed"].append(f"{tid}{': ' + message[:200] if message else ''}")
    else:
        agg["skipped"].append(tid)


async def record_test_results(
    db: AsyncIOMotorDatabase, org_id: str, team_id: str, ref: dict, results: list[dict], changed_files: list[str], actor_name: str | None,
) -> dict:
    mapped, unmatched = await map_results(db, team_id, results)
    if not mapped:
        return {"recorded": 0, "counts": {}, "uncovered": [], "unknownKeys": [], "evidence": [], "unmatchedTests": unmatched,
                "note": "No test matched a requirement. Add test ids to a requirement's cited tests, or put the requirement key in the test name."}
    payload = VerificationIn(ref=VerificationRef(**{k: v for k, v in ref.items() if k in ("pr", "commit", "branch")}), results=mapped, changedFiles=changed_files)
    out = await service.record_verification(db, org_id, team_id, payload, actor="ci", actor_name=actor_name)
    out["unmatchedTests"] = unmatched[:50]
    out["matchedRequirements"] = [m.key for m in mapped]
    return out
