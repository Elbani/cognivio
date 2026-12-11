"""Building a change with an agent: the queue between "this spec is ready" and a pull request.

Cognivio does not run code and only reads the repo, so it cannot start an agent itself.
A person queues a change here, and a runner (runner/cognivio_runner.py, on a dev machine
or in CI) claims it and starts an agent. A change goes through three phases, each a
separate agent run with its own instructions:

    plan     read-only. The agent reads the spec and the code and returns a plan and its
             questions. People answer, then approve the plan. This is where a spec with
             holes is caught, before any code exists.
    build    the agent implements the tasks on a branch.
    verify   a second agent that did not write the code gets only the spec and the diff
             and gives a verdict per acceptance criterion. The runner also runs the tests.
             The author never grades its own work.

The state lives on the change as `build`:

    queued -> running -> planned         (plan phase done; waiting for a person)
                      -> queued          (build phase done; verify is queued by itself)
                      -> review          (verify phase done; a pull request to review)
                      -> failed          (the runner says why)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo import ReturnDocument

from app.api.agent import AgentContext, AgentCtx, _agent_team, _audit, require_scope
from app.api.deps import Db, TeamCtx
from app.models.enums import ApiScope
from app.specs import ci, hooks, merges, notify, service, workflow
from app.specs import gate
from app.specs.fingerprint import spec_hash
from app.specs.gate import spec_on_agent, spec_on_human
from app.specs.models import ChangeStatus, TestResultIn, VerificationIn, VerificationRef, VerificationResult, Verdict

router = APIRouter(prefix="/api", tags=["spec-builds"])

QUEUED = "queued"
RUNNING = "running"
PLANNED = "planned"
REVIEW = "review"
FAILED = "failed"

PLAN = "plan"
BUILD = "build"
VERIFY = "verify"

# A runner that has said nothing for this long is taken to have died, and its build can
# be claimed again.
CLAIM_TIMEOUT = timedelta(hours=2)
_LIVE = [ChangeStatus.proposed.value, ChangeStatus.in_progress.value]


class BuildRequest(BaseModel):
    # "plan" starts (or redoes) the planning pass. "build" approves the plan, or skips
    # planning. Left out: plan first, then build once a plan exists.
    phase: str | None = Field(default=None, pattern="^(plan|build)$")


class ClaimIn(BaseModel):
    # How the runner that is checking in was started, for the Setup page.
    runner: dict | None = None


# A runner checks in every 30 seconds while it waits. Silent for this long, it is shown
# as not connected.
RUNNER_ONLINE = timedelta(seconds=120)


class BuildVerdict(BaseModel):
    key: str = Field(min_length=1, max_length=300)
    criterion: str | None = Field(default=None, max_length=2000)
    verdict: Verdict
    evidence: str | None = Field(default=None, max_length=3500)
    files: list[str] = Field(default_factory=list, max_length=50)
    # The test that fails if this criterion breaks, when there is one.
    test: str | None = Field(default=None, max_length=400)


class BuildTests(BaseModel):
    command: str = Field(max_length=500)
    passed: bool
    output: str | None = Field(default=None, max_length=4000)


class BuildReport(BaseModel):
    # The run id the claim returned, so a late report from a dead runner is refused.
    runId: str = Field(min_length=1, max_length=60)
    outcome: str = Field(pattern="^(ok|failed)$")
    message: str | None = Field(default=None, max_length=4000)
    # plan phase
    plan: str | None = Field(default=None, max_length=20_000)
    questions: list[str] = Field(default_factory=list, max_length=20)
    # build phase
    branch: str | None = Field(default=None, max_length=200)
    commit: str | None = Field(default=None, max_length=64)
    # verify phase
    verdicts: list[BuildVerdict] = Field(default_factory=list, max_length=200)
    verifyError: str | None = Field(default=None, max_length=2000)
    tests: BuildTests | None = None
    testResults: list[TestResultIn] = Field(default_factory=list, max_length=5000)
    changedFiles: list[str] = Field(default_factory=list, max_length=2000)
    prUrl: str | None = Field(default=None, max_length=500, pattern=r"^https?://")


def _out(c: dict) -> dict:
    return service.change_out(c).model_dump(mode="json")


async def _change(db, team_id: str, name: str) -> dict:
    c = await db.changes.find_one({"teamId": team_id, "name": name})
    if c is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return c


def branch_for(name: str) -> str:
    """The branch of a change. Always worked out here, never taken from a report: it ends
    up in git commands on the runner's machine."""
    return f"spec/{name}"


async def _answered(db, team_id: str, name: str) -> list[dict]:
    return [
        {"question": q.get("question"), "answer": q.get("answer"), "requirementKey": q.get("requirementKey")}
        async for q in db.spec_questions.find({"teamId": team_id, "changeName": name, "status": "answered"})
    ]


def _build_hash(c: dict, answered: list[dict]) -> str:
    """Everything the building agent is told, as one fingerprint."""
    return spec_hash(c, [t.get("text") or "" for t in service._tasks_out(c)], answered)


async def _open_questions(db, team_id: str, name: str) -> int:
    return await db.spec_questions.count_documents({"teamId": team_id, "changeName": name, "status": "open"})


# --- People ---


@router.post("/teams/{team_id}/changes/{name}/build", dependencies=[Depends(spec_on_human)])
async def queue_build(name: str, ctx: TeamCtx, db: Db, payload: BuildRequest | None = None) -> dict:
    """Hand a change to an agent: first for a plan, then (once a person approves the plan)
    for the build. Building is refused while questions are open, so the agent never has
    to guess."""
    c = await _change(db, ctx.team_id, name)
    wanted = (payload.phase if payload else None) or (BUILD if (c.get("build") or {}).get("state") == PLANNED and (c.get("build") or {}).get("plan") else PLAN)
    # Asking for a plan changes nothing in the repository, so anyone taking part may. A
    # build writes code on a branch and opens a pull request: that is a developer's call.
    await gate.require_cap(db, ctx, "plan" if wanted == PLAN else "build")
    if c.get("status") not in _LIVE:
        raise HTTPException(status_code=409, detail="Only a proposed or in-progress change can be built.")
    if not c.get("deltas"):
        raise HTTPException(status_code=409, detail="This change has no requirements yet. Add at least one before building it.")
    old = c.get("build") or {}
    if old.get("state") in (QUEUED, RUNNING):
        raise HTTPException(status_code=409, detail=f"This change is already {old['state']}.")
    phase = (payload.phase if payload else None) or (BUILD if old.get("state") == PLANNED and old.get("plan") else PLAN)
    if phase == BUILD:
        waiting = await _open_questions(db, ctx.team_id, name)
        if waiting:
            raise HTTPException(
                status_code=409,
                detail=f"Answer the {waiting} open question(s) on this change first, so the agent does not have to guess.",
            )
        if ctx.team.get("requirePlan") and not old.get("plan"):
            raise HTTPException(
                status_code=409,
                detail="This project needs an approved plan before a build. Ask for a plan first. An admin set this rule under Spec, Setup.",
            )
        if old.get("plan") and old["plan"].get("specHash") != spec_hash(c):
            raise HTTPException(
                status_code=409,
                detail="The spec changed after this plan was made. Ask for a new plan, so what gets built is what you approve.",
            )
    now = datetime.now(timezone.utc)
    build = {
        "state": QUEUED, "phase": phase, "requestedBy": ctx.user_id, "requestedAt": now,
        "attempt": int(old.get("attempt") or 0) + 1,
        # A plan survives into the build it was approved for. Planning again replaces it.
        **({"plan": old["plan"]} if phase == BUILD and old.get("plan") else {}),
        # The text this build was approved for. The claim checks it again.
        **({"approvedHash": _build_hash(c, await _answered(db, ctx.team_id, name))} if phase == BUILD else {}),
    }
    c = await db.changes.find_one_and_update(
        {"_id": c["_id"]}, {"$set": {"build": build, "updatedAt": now}}, return_document=ReturnDocument.AFTER
    )
    return _out(c)


@router.delete("/teams/{team_id}/changes/{name}/build", dependencies=[Depends(spec_on_human)])
async def cancel_build(name: str, ctx: TeamCtx, db: Db) -> dict:
    """Take a change out of the queue, drop a plan, or give up on a run that is stuck. A
    build that is already in review is left alone: the branch exists either way."""
    c = await _change(db, ctx.team_id, name)
    planning = (c.get("build") or {}).get("phase") == PLAN
    await gate.require_cap(db, ctx, "plan" if planning else "build")
    if (c.get("build") or {}).get("state") not in (QUEUED, RUNNING, PLANNED, FAILED):
        raise HTTPException(status_code=409, detail="There is no queued, running, planned or failed build to cancel.")
    c = await db.changes.find_one_and_update(
        {"_id": c["_id"]}, {"$unset": {"build": ""}, "$set": {"updatedAt": datetime.now(timezone.utc)}},
        return_document=ReturnDocument.AFTER,
    )
    return _out(c)


def runner_status(team: dict, now: datetime | None = None) -> dict:
    """Whether a runner is connected to the project, from its last check-in."""
    r = team.get("specRunner") or {}
    seen = r.get("seenAt")
    if seen is not None and seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return {
        "everSeen": seen is not None,
        "connected": seen is not None and now - seen <= RUNNER_ONLINE,
        "seenAt": seen, "keyName": r.get("keyName"),
        "noPush": bool(r.get("noPush")), "tests": bool(r.get("tests")),
    }


@router.get("/teams/{team_id}/specs/runner", dependencies=[Depends(spec_on_human)])
async def get_runner(ctx: TeamCtx, db: Db) -> dict:
    team = await db.teams.find_one({"_id": ctx.team_id}, {"specRunner": 1}) or {}
    # With a repo connected, Cognivio notices by itself that a pull request was merged.
    repo = bool(await db.repos.count_documents({"teamId": ctx.team_id}, limit=1))
    return {"teamId": ctx.team_id, "repoConnected": repo, **runner_status(team)}


@router.get("/teams/{team_id}/builds", dependencies=[Depends(spec_on_human)])
async def list_builds(ctx: TeamCtx, db: Db) -> dict:
    cursor = db.changes.find({"teamId": ctx.team_id, "build.state": {"$exists": True}}).sort("build.requestedAt", -1).limit(100)
    return {"builds": [{k: v for k, v in _out(c).items() if k in ("name", "title", "status", "build", "prRefs")} async for c in cursor]}


# --- The work order ---


def _spec_lines(c: dict, requirements: list[dict], answered: list[dict]) -> list[str]:
    """The spec as an agent reads it. The same text goes to the planner, the builder and
    the verifier, so all three work from one statement of what is wanted."""
    lines: list[str] = []
    if c.get("summary"):
        lines += ["## Why", c["summary"], ""]
    lines.append("## Requirements")
    for r in requirements:
        lines.append(f"### {r.get('key') or r['title']} ({r.get('delta', 'added')}): {r['title']}")
        if r.get("statement"):
            lines.append(r["statement"])
        for crit in r.get("criteria") or []:
            lines.append(f"- {crit}")
        lines.append("")
    non_goals = list(c.get("nonGoals") or []) + [g for r in requirements for g in r.get("nonGoals") or []]
    if non_goals:
        lines += ["## Do not build"] + [f"- {g}" for g in non_goals] + [""]
    if c.get("design"):
        lines += ["## Design notes", c["design"], ""]
    if answered:
        lines += ["## Decisions already made"] + [f"- Q: {a['question']} A: {a['answer']}" for a in answered] + [""]
    return lines


def _plan_prompt(c: dict, spec: list[str]) -> str:
    return "\n".join([
        f"Plan the spec change \"{c.get('title', c['name'])}\" (change name: {c['name']}, team_id: {c['teamId']}).",
        "",
        "This is a planning pass. Do not create, edit or delete any file. Read the spec below and the code it",
        "touches (call prime_context first for the team's docs and decisions), then answer in exactly this shape:",
        "",
        "## Plan",
        "The steps you would take, in order, each naming the files it touches. Short.",
        "## Tests",
        "For each acceptance criterion, the test that will prove it.",
        "## Risks",
        "What could break, and anything in the spec that conflicts with how the code works today.",
        "## Questions",
        "One question per line, each starting with '- '. Ask only what changes what you would build: a missing",
        "rule, two requirements that conflict, a choice the spec leaves open. Write 'None' if there are none.",
        "A question you do not ask now becomes a guess later.",
        "",
        "# The spec",
        "",
        *spec,
    ])


def _build_prompt(c: dict, spec: list[str], tasks: list[dict], branch: str) -> str:
    plan = ((c.get("build") or {}).get("plan") or {}).get("text")
    lines = [
        f"Build the spec change \"{c.get('title', c['name'])}\" (change name: {c['name']}, team_id: {c['teamId']}).",
        "",
        "The spec is the source of truth. Build exactly what the requirements say, and nothing listed under 'Do not build'.",
        "",
        *spec,
    ]
    if plan:
        lines += ["## The plan a person approved", plan, ""]
    if tasks:
        lines += ["## Tasks"] + [f"- [{'x' if t['done'] else ' '}] {t['text']} (task_id: {t['id']})" for t in tasks] + [""]
    lines += [
        "## How to work",
        "1. Call prime_context with this change's title, to get the team's docs, decisions and lessons for this code.",
        "2. If a requirement is unclear or two of them conflict, do not guess: call ask_questions and stop.",
        "3. For each task: claim_task, implement it, then complete_task.",
        "4. Write a test for every acceptance criterion. Put the requirement key in the test name or a comment, so the test can be traced to the criterion.",
        "5. Run the project's tests and fix what you broke.",
        "6. Do not record verdicts on your own work. A separate verifier checks the diff against the spec after you finish.",
        "7. Update the team's docs with write_memory for anything non-obvious you learned, and settle docs marked needsReview.",
        f"8. Commit your work on the current branch ({branch}). Do not push and do not open a pull request: the runner does that.",
        "9. End with a short summary: what you built and which test covers which criterion.",
    ]
    return "\n".join(lines)


def _verify_prompt(c: dict, spec: list[str]) -> str:
    return "\n".join([
        f"Verify the spec change \"{c.get('title', c['name'])}\" (change name: {c['name']}).",
        "",
        "You are checking someone else's work. You did not write this code and you owe it nothing. Do not",
        "create, edit or delete any file. Below are the spec and the diff. You may read other files in this",
        "checkout to understand the diff.",
        "",
        "Give one verdict for every acceptance criterion of every requirement:",
        "- satisfied: the diff shows the criterion is met. Say where.",
        "- contradicted: the diff breaks it, or does something else. Say where.",
        "- unclear: you cannot tell from the diff and the code. Say what is missing.",
        "A criterion nothing in the diff addresses is 'unclear', not 'satisfied'. If the diff builds something",
        "listed under 'Do not build', add a 'contradicted' verdict with the criterion 'Do not build: <the item>'.",
        "For each verdict, name the test that would fail if the criterion broke (file and test name), or null",
        "when no test covers it. Do not count a test you have not read.",
        "",
        "End your answer with one JSON block and nothing after it:",
        "```json",
        '{"verdicts": [{"key": "<requirement key>", "criterion": "<the criterion, copied word for word>",',
        '  "verdict": "satisfied|contradicted|unclear", "evidence": "<one or two sentences>",',
        '  "files": ["<path>"], "test": "<path::test name or null>"}]}',
        "```",
        "",
        "# The spec",
        "",
        *spec,
    ])


async def work_order(db, c: dict) -> dict:
    """Everything the runner needs for one phase of one change."""
    team_id, name = c["teamId"], c["name"]
    build = c.get("build") or {}
    phase = build.get("phase") or BUILD
    answered = await _answered(db, team_id, name)
    requirements = [
        {k: d.get(k) for k in ("key", "delta", "title", "statement", "criteria", "nonGoals") if d.get(k) not in (None, [], "")}
        for d in c.get("deltas", [])
    ]
    tasks = [{"id": t.get("id"), "text": t.get("text"), "done": bool(t.get("done"))} for t in service._tasks_out(c)]
    branch = branch_for(name)
    spec = _spec_lines(c, requirements, answered)
    prompt = {PLAN: _plan_prompt(c, spec), VERIFY: _verify_prompt(c, spec)}.get(phase) or _build_prompt(c, spec, tasks, branch)
    return {
        "teamId": team_id,
        "change": name,
        "phase": phase,
        "title": c.get("title", name),
        "summary": c.get("summary", ""),
        "nonGoals": c.get("nonGoals", []),
        "requirements": requirements,
        "tasks": tasks,
        "answers": answered,
        "branch": branch,
        "prompt": prompt,
        # Fingerprint of the text in this order, taken from the same read as the prompt.
        "specHash": _build_hash(c, answered) if phase == BUILD else spec_hash(c),
    }


# --- The runner ---


@router.post("/v1/teams/{team_id}/builds/claim", dependencies=[Depends(spec_on_agent)])
async def claim_build(team_id: str, ctx: AgentCtx, db: Db, payload: ClaimIn | None = None) -> dict:
    """Take the oldest queued change (or one whose runner went silent) and get its work
    order for the phase it is in. One atomic update, so two runners never get the same
    change. `build` is null when nothing is waiting."""
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    now = datetime.now(timezone.utc)
    # Every check-in is a sign of life. The Setup page reads it to say whether a runner
    # is connected, which is the first thing a person setting this up needs to know.
    about = (payload.runner if payload and payload.runner else {}) or {}
    await db.teams.update_one({"_id": team_id}, {"$set": {"specRunner": {
        "seenAt": now, "keyName": ctx.key.get("name"),
        "noPush": bool(about.get("noPush")), "tests": bool(about.get("tests")), "once": bool(about.get("once")),
    }}})
    await merges.maybe_check_merges(db, team_id)
    while True:
        order = await _claim_one(db, ctx, team_id, now)
        if order != {}:
            return {"build": order}


async def _claim_one(db, ctx: AgentContext, team_id: str, now: datetime) -> dict | None:
    """Claim one change: its work order, None when nothing waits, or {} when the claimed
    change turned out not to be buildable and the next one should be tried."""
    run_id = str(ObjectId())
    c = await db.changes.find_one_and_update(
        {
            "teamId": team_id,
            "status": {"$in": _LIVE},
            "$or": [{"build.state": QUEUED}, {"build.state": RUNNING, "build.claimedAt": {"$lt": now - CLAIM_TIMEOUT}}],
        },
        {"$set": {
            "build.state": RUNNING, "build.runId": run_id, "build.claimedAt": now,
            "build.claimedBy": ctx.key.get("name"), "build.message": None, "updatedAt": now,
        }},
        sort=[("build.requestedAt", 1)],
        return_document=ReturnDocument.AFTER,
    )
    if c is None:
        return None
    order = await work_order(db, c)
    if c["build"].get("phase") == BUILD and c["build"].get("approvedHash") != order["specHash"]:
        # Someone rewrote the change between the approval and now. Nobody approved this text.
        await db.changes.update_one(
            {"_id": c["_id"], "build.runId": run_id},
            {"$set": {"build.state": FAILED, "build.finishedAt": now,
                      "build.message": "The spec changed after the build was approved, so it was not built. Ask for a new plan."}},
        )
        hooks.schedule(notify.build(db, team_id, c["name"], c.get("title") or c["name"], FAILED, BUILD))
        return {}
    await db.changes.update_one({"_id": c["_id"], "build.runId": run_id}, {"$set": {"build.specHash": order["specHash"]}})
    if c["build"].get("phase") != PLAN and c.get("status") == ChangeStatus.proposed.value:
        # Work has started. Planning alone leaves the change as proposed.
        await db.changes.update_one({"_id": c["_id"]}, {"$set": {"status": ChangeStatus.in_progress.value}})
    await _audit(db, ctx, "build.claim", teamId=team_id, change=c["name"], runId=run_id, phase=c["build"].get("phase"))
    return {"runId": run_id, **order}


async def _record_verify(db, ctx: AgentContext, c: dict, payload: BuildReport) -> dict:
    """Store what the verify phase found: the verifier's verdicts and the test results as
    evidence, and a summary on the build of what is still unproven."""
    team_id = c["teamId"]
    ref = VerificationRef(pr=payload.prUrl, commit=payload.commit, branch=branch_for(c["name"]))
    summary: dict = {"at": datetime.now(timezone.utc), "by": ctx.key.get("name"), "counts": {}}
    if payload.verifyError:
        summary["error"] = payload.verifyError
    # Only this change's requirements: a check of one change says nothing about another.
    keys = {d.get("key") for d in c.get("deltas", [])}
    verdicts = [v for v in payload.verdicts if v.key in keys]
    if verdicts:
        results = [
            VerificationResult(
                key=v.key, verdict=v.verdict, criterion=v.criterion, files=v.files,
                evidence=((v.evidence or "") + (f" Test: {v.test}" if v.test else "")).strip() or None,
            )
            for v in verdicts
        ]
        out = await service.record_verification(
            db, ctx.org_id, team_id, VerificationIn(ref=ref, results=results, changedFiles=payload.changedFiles),
            actor="verifier", actor_name=ctx.key.get("name"),
        )
        summary["counts"] = out["counts"]
        # A test the verifier named for a satisfied criterion becomes a cited test of the
        # requirement, so later CI runs are matched to it without anyone typing it in.
        for v in verdicts:
            if v.test and v.verdict == Verdict.satisfied:
                await db.requirements.update_one({"teamId": team_id, "key": v.key}, {"$addToSet": {"citedTests": v.test}})
    # What the verifier did not prove: criteria it never mentioned, and ones it accepted
    # without a test behind them.
    seen = {(v.key, " ".join((v.criterion or "").split()).lower()) for v in payload.verdicts}
    # Accepted on the verifier's word alone: satisfied, with no test named.
    unproven = {
        (v.key, " ".join((v.criterion or "").split()).lower())
        for v in payload.verdicts if v.verdict == Verdict.satisfied and not v.test
    }
    not_checked, untested = [], []
    for d in c.get("deltas", []):
        if d.get("delta") == "removed" or not d.get("key"):
            continue
        for crit in d.get("criteria") or []:
            k = (d["key"], " ".join(crit.split()).lower())
            if k not in seen:
                not_checked.append({"key": d["key"], "criterion": crit})
            elif k in unproven:
                untested.append({"key": d["key"], "criterion": crit})
    summary["notChecked"] = not_checked[:30]
    summary["untested"] = untested[:30]
    if payload.testResults:
        await ci.record_test_results(
            db, ctx.org_id, team_id, ref.model_dump(exclude_none=True),
            [t.model_dump() for t in payload.testResults], payload.changedFiles, ctx.key.get("name"),
        )
    return summary


@router.post("/v1/teams/{team_id}/changes/{name}/build/report", dependencies=[Depends(spec_on_agent)])
async def report_build(team_id: str, name: str, payload: BuildReport, ctx: AgentCtx, db: Db) -> dict:
    """The runner says how a phase ended. What happens next depends on the phase: a plan
    waits for a person, a build queues its own verification, a verification ends in review."""
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    c = await db.changes.find_one({"teamId": team_id, "name": name, "build.state": RUNNING, "build.runId": payload.runId})
    if c is None:
        raise HTTPException(status_code=409, detail="No running build with that runId for this change. It may have been cancelled or claimed again.")
    phase = c["build"].get("phase") or BUILD
    now = datetime.now(timezone.utc)
    update: dict = {"build.finishedAt": now, "build.message": payload.message, "updatedAt": now}
    ops: dict = {"$set": update}

    if payload.outcome == "failed":
        update["build.state"] = FAILED
    elif phase == PLAN:
        asked = [{"question": q, "changeName": name} for q in payload.questions if q.strip()]
        # A new plan replaces the last one's unanswered questions. Two plans word the same
        # doubt differently, so keeping both would leave a person answering it twice.
        # ask_questions opens a question again when the new plan words it the same way.
        await db.spec_questions.update_many(
            {"teamId": team_id, "changeName": name, "status": "open", "fromPlan": True},
            {"$set": {"status": "dismissed", "answer": "Replaced by a newer plan.", "answeredAt": now, "replacedByPlan": True}},
        )
        if asked:
            rows = await workflow.ask_questions(db, ctx.org_id, team_id, asked, actor=ctx.key.get("name") or "agent")
            await db.spec_questions.update_many(
                {"_id": {"$in": [r["_id"] for r in rows]}, "status": "open"}, {"$set": {"fromPlan": True}}
            )
        update["build.state"] = PLANNED
        update["build.plan"] = {"text": (payload.plan or "").strip(), "at": now, "by": ctx.key.get("name"), "questions": len(asked),
                                "specHash": c["build"].get("specHash")}
    elif phase == BUILD:
        # The build is not done until someone else has checked it: queue the verification.
        update.update({"build.state": QUEUED, "build.phase": VERIFY, "build.requestedAt": now,
                       "build.branch": branch_for(name), "build.commit": payload.commit, "build.builtBy": ctx.key.get("name")})
    else:
        update["build.verify"] = await _record_verify(db, ctx, c, payload)
        if payload.tests is not None:
            update["build.tests"] = payload.tests.model_dump()
        update["build.prUrl"] = payload.prUrl
        if payload.prUrl:
            ops["$addToSet"] = {"prRefs": payload.prUrl}
        if payload.tests is not None and not payload.tests.passed:
            # Nobody should review code whose tests fail.
            update["build.state"] = FAILED
            update["build.message"] = "The tests fail on the built branch.\n" + (payload.tests.output or "")
        else:
            update["build.state"] = REVIEW

    c = await db.changes.find_one_and_update(
        {"_id": c["_id"], "build.runId": payload.runId, "build.state": RUNNING}, ops, return_document=ReturnDocument.AFTER
    )
    if c is None:
        raise HTTPException(status_code=409, detail="This build changed while the report was being saved.")
    await _audit(db, ctx, "build.report", teamId=team_id, change=name, runId=payload.runId, phase=phase, state=c["build"]["state"])
    state = c["build"]["state"]
    # A plan with open questions is not ready: the questions are announced instead, and
    # the plan when the last one is settled (workflow.answer_question).
    if state in (REVIEW, FAILED) or (state == PLANNED and not await _open_questions(db, team_id, name)):
        problems = ((c["build"].get("verify") or {}).get("counts") or {}).get("contradicted", 0) if state == REVIEW else 0
        hooks.schedule(notify.build(db, team_id, name, c.get("title") or name, state, phase, problems))
    return {"build": c["build"]}
