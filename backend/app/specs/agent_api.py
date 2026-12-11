"""Agent-facing spec endpoints (API-key auth, mounted under /api/v1).

The verification protocol is agent-side by design: the platform never calls a model on
the team's code. The agent asks for a verify plan (which requirements the diff touches and
how to judge them), does the judging with the model it already runs, and posts verdicts
back as evidence. The server stores, aggregates, and reports.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.specs.gate import spec_on_agent
from pydantic import BaseModel, Field

from app.api.agent import AgentCtx, _agent_team, _audit, require_scope
from app.api.deps import Db
from app.models.enums import ApiScope
from app.specs import ci, collab, drafting, export, history, hooks, notify, service, workflow
from app.specs.lint import lint_requirements
from app.specs.models import (
    ChangeProposeIn,
    RequirementListOut,
    SpecImportIn,
    TestResultsIn,
    VerificationIn,
)

router = APIRouter(prefix="/api/v1", tags=["agent-specs"], dependencies=[Depends(spec_on_agent)])

VERIFY_INSTRUCTIONS = (
    "For EACH requirement listed, read its acceptance criteria and compare them with the diff. "
    "Give exactly one verdict per requirement: 'satisfied' (the diff meets every criterion it "
    "touches), 'contradicted' (the diff breaks a criterion; name it and quote the hunk), or "
    "'unclear' (you cannot tell from the diff alone; say what is missing). Keep evidence to one "
    "or two sentences plus the file path. Do NOT invent requirements and do NOT skip one because "
    "it looks fine: a skipped requirement is reported as uncovered. Then call record_verification "
    "with the results, the PR or commit ref, and the full list of changed files."
)


@router.post("/teams/{team_id}/specs/import")
async def import_specs(team_id: str, payload: SpecImportIn, ctx: AgentCtx, db: Db) -> dict:
    """Import spec files the agent read from the repo (OpenSpec, Spec Kit, Kiro, or plain
    markdown with '### Requirement:' headings). Idempotent: re-importing updates in place
    and retires requirements that disappeared from a file."""
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    files = [f.model_dump() for f in payload.files]
    result = await service.import_specs(
        db, ctx.org_id, team_id, files, payload.source, actor="agent", actor_name=ctx.key.get("name"),
        author=ctx.key.get("createdBy"),
    )
    result["hint"] = (
        "Requirements are keyed '<group>/<id-or-slug>' and stay stable across imports. Use "
        "list_requirements to browse, verify_plan before opening a PR, and record_verification "
        "to store verdicts." if result["created"] or result["updated"] else
        "No requirements were recognized. Supported layouts: openspec/specs/*/spec.md, "
        "specs/<feature>/spec.md (Spec Kit), .kiro/specs/<name>/requirements.md, .ai/sdd/specs/<NNN-feature>/requirements.md (the SDD book), or any markdown "
        "with '### Requirement: <title>' sections."
    )
    return result


@router.get("/teams/{team_id}/requirements", response_model=RequirementListOut)
async def list_requirements(
    team_id: str, ctx: AgentCtx, db: Db,
    q: str | None = None, status_: str | None = Query(default=None, alias="status"),
    group: str | None = None, verdict: str | None = None,
    limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
) -> RequirementListOut:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    rows, total = await service.list_requirements(db, team_id, q, status_, group, verdict, limit, offset)
    await _audit(db, ctx, "spec.list", teamId=team_id, query=q, resultCount=len(rows))
    return RequirementListOut(requirements=[service.requirement_out(r) for r in rows], total=total)


@router.get("/teams/{team_id}/requirements/relevant")
async def relevant_requirements(
    team_id: str, ctx: AgentCtx, db: Db,
    q: str = Query(default="", max_length=500),
    files: str = Query(default="", description="Comma-separated repo paths the task touches"),
    limit: int = Query(default=8, ge=1, le=30),
) -> dict:
    """Requirements most relevant to a task: lexical match on the task description plus
    overlap with the files it touches. Cheap enough to call at the start of every task."""
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    file_list = [f for f in files.split(",") if f.strip()]
    if not q.strip() and not file_list:
        raise HTTPException(status_code=422, detail="Pass q and/or files")
    items = await service.relevant_requirements(db, team_id, ctx.org_id, q, file_list, limit)
    await _audit(db, ctx, "spec.relevant", teamId=team_id, query=q, resultCount=len(items))
    return {"requirements": items, "resultCount": len(items)}


@router.get("/teams/{team_id}/requirements/{key:path}/history")
async def requirement_history(team_id: str, key: str, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    return {"key": key, "versions": await history.history(db, team_id, key, 30)}


@router.get("/teams/{team_id}/requirements/{key:path}")
async def get_requirement(team_id: str, key: str, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    r = await service.get_requirement(db, team_id, key)
    if r is None:
        raise HTTPException(status_code=404, detail="Requirement not found")
    evidence = await service.evidence_for(db, team_id, r["key"], limit=10)
    await _audit(db, ctx, "spec.read", teamId=team_id, requirementKey=r["key"])
    return {
        **service.requirement_out(r).model_dump(mode="json"),
        "recentEvidence": [service.evidence_out(e).model_dump(mode="json") for e in evidence],
    }


@router.get("/teams/{team_id}/verify-plan")
async def verify_plan(
    team_id: str, ctx: AgentCtx, db: Db,
    files: str = Query(default="", description="Comma-separated paths the diff touches"),
    q: str = Query(default="", max_length=500, description="What the change is about"),
    limit: int = Query(default=20, ge=1, le=50),
    change: str | None = Query(default=None, max_length=120, description="The change this diff implements"),
) -> dict:
    """Everything the agent needs to verify a diff against the spec: the requirements that
    cite the changed files (always included), every requirement of `change` when one is
    named (a new requirement cites no files yet, so nothing else would find it), plus the
    most relevant others, each with its criteria, and the verdict protocol."""
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    file_list = [f.strip() for f in files.split(",") if f.strip()]
    citing = await service.requirements_citing(db, team_id, file_list)
    citing_keys = {r["key"] for r in citing}
    relevant = await service.relevant_requirements(db, team_id, ctx.org_id, q, file_list, limit)
    merged = [service.requirement_out(r).model_dump(mode="json") | {"citesChangedFile": True} for r in citing]
    if change:
        c = await db.changes.find_one({"teamId": team_id, "name": change}, {"deltas.key": 1})
        if c is None:
            raise HTTPException(status_code=404, detail="Change not found")
        keys = [d["key"] for d in c.get("deltas", []) if d.get("key") and d["key"] not in citing_keys]
        async for r in db.requirements.find({"teamId": team_id, "key": {"$in": keys}}):
            merged.append(service.requirement_out(r).model_dump(mode="json") | {"citesChangedFile": False, "inChange": True})
            citing_keys.add(r["key"])
    for item in relevant:
        if item["key"] not in citing_keys and len(merged) < limit:
            merged.append(item | {"citesChangedFile": False})
    await _audit(db, ctx, "spec.verify_plan", teamId=team_id, query=q, resultCount=len(merged))
    return {
        "teamId": team_id,
        "changedFiles": file_list,
        "requirements": merged,
        "requirementCount": len(merged),
        "instructions": VERIFY_INSTRUCTIONS if merged else
            "No requirement cites these files or matches the description. Either the spec does not "
            "cover this area (say so in the PR) or the requirements have no file pointers yet: "
            "consider adding 'Files:' lines to the spec so future diffs match.",
    }


@router.post("/teams/{team_id}/verifications", status_code=status.HTTP_201_CREATED)
async def record_verification(team_id: str, payload: VerificationIn, ctx: AgentCtx, db: Db) -> dict:
    """Store per-requirement verdicts for a diff. Append-only evidence; each requirement's
    lastVerdict updates. Returns the requirements that cite a changed file but got no
    verdict (uncovered), so the check can show silence instead of hiding it."""
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    result = await service.record_verification(
        db, ctx.org_id, team_id, payload, actor="agent", actor_name=ctx.key.get("name")
    )
    result.update(await hooks.after_verification(db, ctx.org_id, team_id, payload.ref.model_dump(exclude_none=True), result))
    contradicted = result["counts"].get("contradicted", 0)
    result["summary"] = (
        f"{result['recorded']} verdict(s) recorded: "
        + ", ".join(f"{v} {k}" for k, v in sorted(result["counts"].items()))
        + (f"; {len(result['uncovered'])} uncovered" if result["uncovered"] else "")
        + (f"; {len(result['unknownKeys'])} unknown key(s) ignored" if result["unknownKeys"] else "")
    )
    result["nextStep"] = (
        "Report contradicted requirements to the user with the criterion and hunk. Ask whether "
        "the code or the spec is right; if the spec, propose_change with a 'modified' delta."
        if contradicted else
        "Include the verdict summary in the PR description so reviewers see which requirements "
        "this change was checked against."
    )
    return result


@router.get("/teams/{team_id}/specs/coverage")
async def spec_coverage(team_id: str, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    return await service.coverage(db, team_id)


@router.post("/teams/{team_id}/changes", status_code=status.HTTP_201_CREATED)
async def propose_change(team_id: str, payload: ChangeProposeIn, ctx: AgentCtx, db: Db) -> dict:
    """Propose a change: a named bundle of requirement deltas (added / modified / removed)
    plus tasks. Added requirements become 'proposed' rows immediately so they can be primed
    on and verified against before the change merges."""
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    try:
        # What an agent writes counts as written by whoever made its key.
        doc = await service.propose_change(db, ctx.org_id, team_id, payload, ctx.key.get("createdBy"))
    except service.KeyTaken as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    hooks.schedule(notify.change_status(db, team_id, doc["name"], doc.get("title") or doc["name"], "proposed"))
    await _audit(db, ctx, "spec.propose", teamId=team_id, changeName=doc["name"])
    return service.change_out(doc).model_dump(mode="json")


@router.get("/teams/{team_id}/changes")
async def list_changes(
    team_id: str, ctx: AgentCtx, db: Db, status_: str | None = Query(default=None, alias="status"),
) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    q: dict = {"teamId": team_id}
    if status_:
        q["status"] = status_
    rows = [service.change_out(c).model_dump(mode="json") async for c in db.changes.find(q).sort("updatedAt", -1).limit(100)]
    return {"changes": rows}


# --- Challenge stage: lint + clarifying questions ---


ANALYZE_INSTRUCTIONS = (
    "Read the deltas and the lint findings. For each ambiguity a competent implementer would "
    "have to guess at (missing limits, unstated error cases, conflicting criteria, undefined "
    "terms), write ONE short question with 2 to 4 concrete answer options, phrased so the "
    "product owner can answer in a sentence. Skip anything already in `questions`. Post them "
    "with ask_questions. Do not start implementation while error-level findings or open "
    "questions remain unless the user says to proceed anyway."
)


class QuestionIn(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    options: list[str] = Field(default_factory=list, max_length=6)
    changeName: str | None = Field(default=None, max_length=120)
    requirementKey: str | None = Field(default=None, max_length=300)


class QuestionsIn(BaseModel):
    questions: list[QuestionIn] = Field(min_length=1, max_length=50)


@router.get("/teams/{team_id}/changes/{name}/analysis")
async def analyze_change(team_id: str, name: str, ctx: AgentCtx, db: Db) -> dict:
    """Challenge a change before code: its deltas, the baseline text they modify, lint
    findings (missing criteria, vague words, unresolved markers), and existing questions."""
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    data = await workflow.analyze_change(db, team_id, name)
    if data is None:
        raise HTTPException(status_code=404, detail="Change not found")
    await _audit(db, ctx, "spec.analyze", teamId=team_id, changeName=name, resultCount=len(data["lint"]["findings"]))
    return {
        "change": service.change_out(data["change"]).model_dump(mode="json"),
        "baseline": data["baseline"],
        "lint": data["lint"],
        "questions": data["questions"],
        "instructions": ANALYZE_INSTRUCTIONS,
    }


@router.get("/teams/{team_id}/specs/lint")
async def lint_all(team_id: str, ctx: AgentCtx, db: Db, group: str | None = None) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    q: dict = {"teamId": team_id, "status": {"$ne": "removed"}}
    if group:
        q["group"] = group
    reqs = [r async for r in db.requirements.find(q)]
    return lint_requirements(reqs)


@router.post("/teams/{team_id}/questions", status_code=status.HTTP_201_CREATED)
async def ask_questions(team_id: str, payload: QuestionsIn, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    rows = await workflow.ask_questions(db, ctx.org_id, team_id, [q.model_dump() for q in payload.questions], actor=f"agent:{ctx.key.get('name')}")
    await _audit(db, ctx, "spec.ask", teamId=team_id, resultCount=len(rows))
    return {"questions": [workflow.question_out(q) for q in rows], "hint": "A human answers these in the app; call list_questions(status='answered') before implementing."}


@router.get("/teams/{team_id}/questions")
async def list_questions(
    team_id: str, ctx: AgentCtx, db: Db,
    status_: str | None = Query(default=None, alias="status"), change: str | None = None,
) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    rows = await workflow.list_questions(db, team_id, status_, change)
    return {"questions": [workflow.question_out(q) for q in rows]}


# --- Tasks ---


class TaskIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    requirementKeys: list[str] = Field(default_factory=list, max_length=20)
    kind: str = Field(default="plan", pattern="^(plan|corrective)$")


class TaskActionIn(BaseModel):
    action: str = Field(pattern="^(claim|release|complete|reopen)$")
    note: str | None = Field(default=None, max_length=2000)


@router.get("/teams/{team_id}/tasks")
async def list_tasks(team_id: str, ctx: AgentCtx, db: Db, open: bool = True, kind: str | None = None) -> dict:
    """Tasks across all live changes. Corrective tasks come from reviewers who decided the
    spec was right and the code must change: pick those up first."""
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    rows = await workflow.list_tasks(db, team_id, open_only=open, kind=kind)
    rows.sort(key=lambda t: (t["kind"] != "corrective", t["changeName"], t["id"]))
    return {"tasks": rows}


@router.post("/teams/{team_id}/changes/{name}/tasks", status_code=status.HTTP_201_CREATED)
async def add_task(team_id: str, name: str, payload: TaskIn, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    out = await workflow.add_task(db, team_id, name, payload.text, payload.requirementKeys, payload.kind)
    if out is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return {"task": out["task"], "change": service.change_out(out["change"]).model_dump(mode="json")}


@router.post("/teams/{team_id}/changes/{name}/tasks/{task_id}")
async def task_action(team_id: str, name: str, task_id: str, payload: TaskActionIn, ctx: AgentCtx, db: Db) -> dict:
    """claim before working on a task, complete when its requirements verify, release to
    hand it back. A claim on a task another agent holds is refused with the holder's name."""
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    actor = f"agent:{ctx.key.get('name')}"
    out = await workflow.update_task(db, team_id, name, task_id, payload.action, actor, payload.note)
    if out is None:
        raise HTTPException(status_code=404, detail="Change or task not found")
    if out.get("conflict"):
        raise HTTPException(status_code=409, detail=f"Task is claimed by {out['conflict']}")
    await _audit(db, ctx, f"spec.task.{payload.action}", teamId=team_id, changeName=name, taskId=task_id)
    return {"task": out["task"], "change": service.change_out(out["change"]).model_dump(mode="json")}


# --- Reconciliations (read-only for agents; humans decide) ---


@router.get("/teams/{team_id}/reconciliations")
async def list_reconciliations(team_id: str, ctx: AgentCtx, db: Db, status_: str | None = Query(default="open", alias="status")) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    rows = await workflow.list_reconciliations(db, team_id, status_ or None)
    return {
        "reconciliations": [workflow.reconciliation_out(r) for r in rows],
        "hint": "Each open row is a contradiction waiting for a human to say whether the code or the spec is right. "
                "Do not resolve them yourself; tell the user and, if asked, propose_change or fix the code.",
    }


@router.get("/teams/{team_id}/specs/report")
async def spec_report(team_id: str, ctx: AgentCtx, db: Db, days: int = Query(default=30, ge=1, le=365)) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    return await workflow.report(db, team_id, days)


# --- Authoring through the agent: drafting protocol, extraction protocol, export, CI ---


@router.get("/teams/{team_id}/draft-plan")
async def draft_plan(team_id: str, ctx: AgentCtx, db: Db, description: str = Query(..., min_length=5, max_length=20_000), group: str | None = None) -> dict:
    """The drafting protocol plus context: related existing requirements (modify, do not
    duplicate), the writing rules, and the calls to make. The agent does the drafting."""
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    existing = await drafting.existing_context(db, team_id, ctx.org_id, description)
    await _audit(db, ctx, "spec.draft_plan", teamId=team_id, query=description[:200])
    return {"description": description, "defaultGroup": group, "existingRequirements": existing,
            "rules": drafting.DRAFT_RULES, "instructions": drafting.AGENT_DRAFT_PROTOCOL}


@router.get("/teams/{team_id}/extract-plan")
async def extract_plan(team_id: str, ctx: AgentCtx, db: Db) -> dict:
    """The extraction protocol for a repo with no specs: which files to read and how to turn
    tests and docs into requirements, plus what already exists."""
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    existing = [service.requirement_out(r).model_dump(mode="json") async for r in db.requirements.find({"teamId": team_id, "status": {"$ne": "removed"}}).limit(100)]
    return {"existingRequirements": existing, "rules": drafting.DRAFT_RULES, "instructions": drafting.AGENT_EXTRACT_PROTOCOL,
            "readFirst": ["README.md", "docs/", "tests/ (names and assertions)", "the top-level layout"]}


@router.get("/teams/{team_id}/specs/export")
async def export_specs(team_id: str, ctx: AgentCtx, db: Db, format: str = Query(default="openspec", pattern="^(openspec|markdown)$")) -> dict:
    """The live spec as files to write into the repo (OpenSpec layout by default), so the
    repository stays the source of truth after changes made in the app."""
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    files = await export.export_files(db, team_id, format)
    await _audit(db, ctx, "spec.export", teamId=team_id, resultCount=len(files))
    return {"format": format, "files": files, "fileCount": len(files),
            "instructions": "Write each file at its path (overwrite), then commit. Re-run import_specs afterwards is not needed; the app already has this state."}


@router.post("/teams/{team_id}/test-results", status_code=status.HTTP_201_CREATED)
async def test_results(team_id: str, payload: TestResultsIn, ctx: AgentCtx, db: Db) -> dict:
    """Post CI test outcomes as evidence. Tests map to requirements through the requirement's
    cited tests or a requirement key in the test name. Records verdicts as actor 'ci'."""
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    out = await ci.record_test_results(
        db, ctx.org_id, team_id, payload.ref.model_dump(exclude_none=True), [r.model_dump() for r in payload.results],
        payload.changedFiles, actor_name=ctx.key.get("name"),
    )
    if out.get("recorded"):
        out.update(await hooks.after_verification(db, ctx.org_id, team_id, payload.ref.model_dump(exclude_none=True), out))
    await _audit(db, ctx, "spec.test_results", teamId=team_id, resultCount=out.get("recorded", 0))
    return out


# --- Collaboration through the agent ---


class AgentCommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=10_000)
    requirementKey: str | None = Field(default=None, max_length=300)


@router.get("/teams/{team_id}/changes/{name}/comments")
async def list_comments(team_id: str, name: str, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.spec_read)
    await _agent_team(db, ctx, team_id)
    return {"comments": [collab.comment_out(c) for c in await collab.list_comments(db, team_id, name)]}


@router.post("/teams/{team_id}/changes/{name}/comments", status_code=status.HTTP_201_CREATED)
async def add_comment(team_id: str, name: str, payload: AgentCommentIn, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.spec_write)
    await _agent_team(db, ctx, team_id)
    c = await collab.add_comment(db, ctx.org_id, team_id, name, payload.body, f"agent:{ctx.key.get('name')}", "agent", payload.requirementKey)
    if c is None:
        raise HTTPException(status_code=404, detail="Change not found")
    await _audit(db, ctx, "spec.comment", teamId=team_id, changeName=name)
    return collab.comment_out(c)
