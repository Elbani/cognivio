"""Human-facing spec endpoints (JWT auth, mounted under /api).

Everything here is what the web app renders: the requirement list and detail, evidence
history, changes, coverage, and the two import paths (upload file contents, or pull the
known spec folders from the connected repo).
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.specs import gate
from app.specs.gate import spec_on_human
from pydantic import BaseModel, Field

from app.api.deps import Db, TeamCtx, ensure_role
from app.core.security import decrypt_secret
from app.models.enums import Role
from app.api.repos import repo_cfg, team_repos
from app.repo_providers import RepoError, fetch_file, list_files
from app.specs import ci, collab, drafting, export, guide, history, hooks, learn, merges, notify, service, workflow
from app.specs.lint import lint_requirements
from app.specs.models import (
    ChangeProposeIn,
    ChangeStatus,
    ChangeUpdate,
    DraftApplyIn,
    DraftIn,
    RequirementCreate,
    RequirementListOut,
    RequirementUpdate,
    SpecImportIn,
    TestResultsIn,
    VerificationIn,
)
from app.specs.parsers import clean_path, detect_format

router = APIRouter(prefix="/api", tags=["specs"], dependencies=[Depends(spec_on_human)])

# Only files under these roots are pulled from the connected repo on import.
_SPEC_ROOTS = ("openspec/", "specs/", ".kiro/specs/", ".ai/sdd/specs/")
_MAX_REPO_SPEC_FILES = 300


@router.get("/teams/{team_id}/requirements", response_model=RequirementListOut)
async def list_requirements(
    ctx: TeamCtx, db: Db,
    q: str | None = None, status_: str | None = Query(default=None, alias="status"),
    group: str | None = None, verdict: str | None = None,
    limit: int = Query(default=100, ge=1, le=500), offset: int = Query(default=0, ge=0),
) -> RequirementListOut:
    rows, total = await service.list_requirements(db, ctx.team_id, q, status_, group, verdict, limit, offset)
    return RequirementListOut(requirements=[service.requirement_out(r) for r in rows], total=total)


@router.get("/teams/{team_id}/specs/coverage")
async def spec_coverage(ctx: TeamCtx, db: Db) -> dict:
    return await service.coverage(db, ctx.team_id)


@router.get("/teams/{team_id}/specs/evidence")
async def recent_evidence(
    ctx: TeamCtx, db: Db, pr: str | None = None, limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    rows = await service.recent_evidence(db, ctx.team_id, limit, pr)
    return {"evidence": [service.evidence_out(e).model_dump(mode="json") for e in rows]}


@router.post("/teams/{team_id}/specs/import")
async def import_specs(payload: SpecImportIn, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "write_spec")
    files = [f.model_dump() for f in payload.files]
    return await service.import_specs(
        db, ctx.org_id, ctx.team_id, files, payload.source, actor="human", actor_name=ctx.user.get("email"), author=ctx.user_id
    )


@router.post("/teams/{team_id}/specs/import-from-repo")
async def import_from_repo(ctx: TeamCtx, db: Db) -> dict:
    """Pull spec files from every connected repo's default branch and import them."""
    await gate.require_cap(db, ctx, "write_spec")
    repos = await team_repos(db, ctx.team_id)
    if not repos:
        raise HTTPException(status_code=404, detail="No repo connected for this team")
    files: list[dict] = []
    sources: list[str] = []
    for repo in repos:
        cfg = repo_cfg(repo)
        try:
            paths = [p for p in await list_files(cfg) if p.startswith(_SPEC_ROOTS) and detect_format(p) is not None][:_MAX_REPO_SPEC_FILES]
            for p in paths:
                content = await fetch_file(cfg, p)
                if content is not None:
                    files.append({"path": p, "content": content})
        except RepoError as e:
            raise HTTPException(status_code=502, detail=f"{repo['projectPath']}: {e}") from e
        sources.append(f"{repo['provider']}:{repo['projectPath']}@{repo.get('defaultBranch') or 'default'}")
    if not files:
        return {"created": 0, "updated": 0, "removed": 0, "changes": 0, "skipped": [],
                "formats": [], "requirementCount": 0,
                "note": "No spec files found under openspec/, specs/, .kiro/specs/, or .ai/sdd/specs/ on the default branch of any connected repo."}
    result = await service.import_specs(
        db, ctx.org_id, ctx.team_id, files, ", ".join(sources), actor="human", actor_name=ctx.user.get("email"), author=ctx.user_id
    )
    result["filesImported"] = len(files)
    return result


@router.get("/teams/{team_id}/requirements/{key:path}/evidence")
async def requirement_evidence(key: str, ctx: TeamCtx, db: Db, limit: int = Query(default=50, ge=1, le=200)) -> dict:
    rows = await service.evidence_for(db, ctx.team_id, key, limit)
    return {"evidence": [service.evidence_out(e).model_dump(mode="json") for e in rows]}


@router.get("/teams/{team_id}/requirements/{key:path}/history")
async def requirement_history(key: str, ctx: TeamCtx, db: Db, limit: int = Query(default=50, ge=1, le=100)) -> dict:
    return {"key": key, "versions": await history.history(db, ctx.team_id, key, limit)}


@router.get("/teams/{team_id}/requirements/{key:path}")
async def get_requirement(key: str, ctx: TeamCtx, db: Db) -> dict:
    r = await service.get_requirement(db, ctx.team_id, key)
    if r is None:
        raise HTTPException(status_code=404, detail="Requirement not found")
    evidence = await service.evidence_for(db, ctx.team_id, r["key"], limit=20)
    changes = [
        service.change_out(c).model_dump(mode="json")
        async for c in db.changes.find({"teamId": ctx.team_id, "deltas.key": r["key"]}).sort("updatedAt", -1)
    ]
    return {
        **service.requirement_out(r).model_dump(mode="json"),
        "evidence": [service.evidence_out(e).model_dump(mode="json") for e in evidence],
        "changes": changes,
    }


@router.patch("/teams/{team_id}/requirements/{key:path}")
async def update_requirement(key: str, payload: RequirementUpdate, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "write_spec")
    r = await service.get_requirement(db, ctx.team_id, key)
    if r is None:
        raise HTTPException(status_code=404, detail="Requirement not found")
    update = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "status" in update:
        update["status"] = update["status"].value
    if "citedPaths" in update:
        update["citedPaths"] = [clean_path(p) for p in update["citedPaths"] if p.strip()]
    if "citedTests" in update:
        update["citedTests"] = [t.strip() for t in update["citedTests"] if t.strip()]
    if "group" in update:
        from app.utils import slugify as _slug
        update["group"] = _slug(update["group"])
    update["updatedAt"] = datetime.now(timezone.utc)
    update["updatedBy"] = ctx.user_id
    await history.snapshot(db, r, "edit", ctx.user.get("email"))
    await db.requirements.update_one({"_id": r["_id"]}, {"$set": update})
    fresh = await db.requirements.find_one({"_id": r["_id"]})
    return service.requirement_out(fresh).model_dump(mode="json")


@router.post("/teams/{team_id}/verifications", status_code=status.HTTP_201_CREATED)
async def record_verification(payload: VerificationIn, ctx: TeamCtx, db: Db) -> dict:
    """A human records verdicts (a reviewer overriding or confirming an agent's call)."""
    await gate.require_cap(db, ctx, "work")
    result = await service.record_verification(
        db, ctx.org_id, ctx.team_id, payload, actor="human", actor_name=ctx.user.get("email")
    )
    result.update(await hooks.after_verification(db, ctx.org_id, ctx.team_id, payload.ref.model_dump(exclude_none=True), result))
    return result


@router.get("/teams/{team_id}/changes")
async def list_changes(ctx: TeamCtx, db: Db, status_: str | None = Query(default=None, alias="status")) -> dict:
    await merges.maybe_check_merges(db, ctx.team_id)
    q: dict = {"teamId": ctx.team_id}
    if status_:
        q["status"] = status_
    rows = [service.change_out(c).model_dump(mode="json") async for c in db.changes.find(q).sort("updatedAt", -1).limit(200)]
    return {"changes": rows}


@router.post("/teams/{team_id}/changes", status_code=status.HTTP_201_CREATED)
async def propose_change(payload: ChangeProposeIn, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "write_spec")
    try:
        doc = await service.propose_change(db, ctx.org_id, ctx.team_id, payload, ctx.user_id)
    except service.KeyTaken as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    hooks.schedule(notify.change_status(db, ctx.team_id, doc["name"], doc.get("title") or doc["name"], "proposed"))
    return service.change_out(doc).model_dump(mode="json")


@router.get("/teams/{team_id}/changes/{name}")
async def get_change(name: str, ctx: TeamCtx, db: Db) -> dict:
    c = await db.changes.find_one({"teamId": ctx.team_id, "name": name})
    if c is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return service.change_out(c).model_dump(mode="json")


@router.patch("/teams/{team_id}/changes/{name}")
async def update_change(name: str, payload: ChangeUpdate, ctx: TeamCtx, db: Db) -> dict:
    # One route, three kinds of edit, each with its own owner: the text of the change
    # (product), moving it along (developer), and shelving it or linking an issue (anyone
    # taking part).
    sent = payload.model_dump(exclude_unset=True)
    if any(sent.get(f) is not None for f in ("title", "summary", "design", "nonGoals", "deltas")):
        await gate.require_cap(db, ctx, "write_spec")
    if payload.status is not None:
        moving = payload.status.value in ("in_progress", "merged")
        await gate.require_cap(db, ctx, "work" if moving else "discuss")
    await gate.require_cap(db, ctx, "discuss")
    c = await db.changes.find_one({"teamId": ctx.team_id, "name": name})
    if c is None:
        raise HTTPException(status_code=404, detail="Change not found")
    update = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if update.get("status") == ChangeStatus.merged and len(update) > 1:
        # Otherwise the approvals checked would be for the old text, not the one being saved.
        raise HTTPException(status_code=422, detail="Save the edit first, then mark the change as merged.")
    now = datetime.now(timezone.utc)
    if "deltas" in update:
        from app.utils import slugify as _slug
        deltas = []
        for d in payload.deltas or []:
            group = _slug(d.group) if d.group else name
            key = d.key or f"{group}/{_slug(d.title)}"
            deltas.append({"key": key, "delta": d.delta, "title": d.title.strip(), "statement": d.statement.strip(),
                           "criteria": [x.strip() for x in d.criteria if x.strip()], "group": group, "renamedFrom": None,
                           "nonGoals": [x.strip() for x in d.nonGoals if x.strip()]})
            # keep the proposed row (if any) in step with the edited delta
            if d.delta in ("added", "modified"):
                await db.requirements.update_one(
                    {"teamId": ctx.team_id, "key": key, "status": "proposed"},
                    {"$set": {"title": d.title.strip(), "statement": d.statement.strip(), "criteria": [x.strip() for x in d.criteria if x.strip()], "updatedAt": now}},
                )
        update["deltas"] = deltas
        update["approvals"] = []  # sign-offs referred to the previous text
    if "status" in update:
        update["status"] = update["status"].value
        if update["status"] == "merged":
            blocked = collab.merge_blocked_reason(ctx.team, c)
            if blocked:
                raise HTTPException(status_code=409, detail=blocked)
        # Merging a change promotes its proposed requirements to active and retires the
        # ones it removed. This is the "living spec" step when the repo has no baseline
        # spec files to re-import.
        if update["status"] == "merged":
            await service.apply_merge(db, ctx.org_id, ctx.team_id, c, now)
    update["updatedAt"] = now
    ops: dict = {"$set": update}
    if any(f in update and update[f] != c.get(f) for f in ("title", "summary", "design", "nonGoals", "deltas")):
        ops["$addToSet"] = {"authors": ctx.user_id}
    await db.changes.update_one({"_id": c["_id"]}, ops)
    fresh = await db.changes.find_one({"_id": c["_id"]})
    if "status" in update:
        hooks.schedule(hooks.notify_tracker(db, ctx.team_id, "change.status", {
            "change": name, "title": fresh.get("title"), "status": update["status"], "issueUrl": fresh.get("issueUrl"),
        }))
        if update["status"] in ("merged", "proposed"):
            hooks.schedule(notify.change_status(db, ctx.team_id, name, fresh.get("title") or name, update["status"]))
    return service.change_out(fresh).model_dump(mode="json")


# --- Challenge stage, tasks, reconciliation, report (human side) ---


class AnswerIn(BaseModel):
    answer: str | None = Field(default=None, max_length=4000)
    dismiss: bool = False


class HumanQuestionIn(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    options: list[str] = Field(default_factory=list, max_length=6)
    changeName: str | None = Field(default=None, max_length=120)
    requirementKey: str | None = Field(default=None, max_length=300)


class ResolveIn(BaseModel):
    decision: str = Field(pattern="^(code_right|spec_right|dismissed)$")
    note: str | None = Field(default=None, max_length=4000)
    statement: str | None = Field(default=None, max_length=20_000)
    criteria: list[str] | None = Field(default=None, max_length=100)


class HumanTaskIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    requirementKeys: list[str] = Field(default_factory=list, max_length=20)
    kind: str = Field(default="plan", pattern="^(plan|corrective)$")


class HumanTaskActionIn(BaseModel):
    action: str = Field(pattern="^(claim|release|complete|reopen)$")
    note: str | None = Field(default=None, max_length=2000)


@router.get("/teams/{team_id}/specs/me")
async def my_spec_role(ctx: TeamCtx, db: Db) -> dict:
    """The caller's spec role in this project and what it lets them do. The screens use
    it to show only the actions that will work."""
    return await gate.capabilities(db, ctx)


@router.get("/teams/{team_id}/guide")
async def team_guide(ctx: TeamCtx, db: Db) -> dict:
    """What to do next, computed from the team's state. Read-only."""
    return await guide.guide(db, ctx.team_id)


@router.get("/teams/{team_id}/learn")
async def learn_progress(ctx: TeamCtx, db: Db) -> dict:
    """Lesson list with done flags computed from team data."""
    return await learn.progress(db, ctx.team_id)


@router.post("/teams/{team_id}/learn/sample")
async def learn_sample(ctx: TeamCtx, db: Db) -> dict:
    """Seed the sample project so a person can practice every phase without a repo or agent."""
    await gate.require_cap(db, ctx, "write_spec")
    return await learn.seed_sample(db, ctx.org_id, ctx.team_id, ctx.user.get("email"))


@router.get("/teams/{team_id}/specs/lint")
async def lint_all(ctx: TeamCtx, db: Db, group: str | None = None) -> dict:
    q: dict = {"teamId": ctx.team_id, "status": {"$ne": "removed"}}
    if group:
        q["group"] = group
    return lint_requirements([r async for r in db.requirements.find(q)])


@router.get("/teams/{team_id}/changes/{name}/analysis")
async def change_analysis(name: str, ctx: TeamCtx, db: Db) -> dict:
    data = await workflow.analyze_change(db, ctx.team_id, name)
    if data is None:
        raise HTTPException(status_code=404, detail="Change not found")
    keys = [d.get("key") for d in data["deltas"] if d.get("key")]
    verdicts: dict[str, int] = {}
    if keys:
        since = data["change"].get("createdAt")
        q: dict = {"teamId": ctx.team_id, "requirementKey": {"$in": keys}}
        if since:
            q["at"] = {"$gte": since}
        async for e in db.evidence.find(q, {"verdict": 1}):
            verdicts[e["verdict"]] = verdicts.get(e["verdict"], 0) + 1
    return {"change": service.change_out(data["change"]).model_dump(mode="json"), "baseline": data["baseline"],
            "lint": data["lint"], "questions": data["questions"], "verdicts": verdicts}


@router.get("/teams/{team_id}/questions")
async def list_questions(ctx: TeamCtx, db: Db, status_: str | None = Query(default=None, alias="status"), change: str | None = None) -> dict:
    rows = await workflow.list_questions(db, ctx.team_id, status_, change)
    return {"questions": [workflow.question_out(q) for q in rows]}


@router.post("/teams/{team_id}/questions", status_code=status.HTTP_201_CREATED)
async def create_question(payload: HumanQuestionIn, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "discuss")
    rows = await workflow.ask_questions(db, ctx.org_id, ctx.team_id, [payload.model_dump()], actor=ctx.user.get("email") or "human")
    return workflow.question_out(rows[0])


@router.patch("/teams/{team_id}/questions/{qid}")
async def answer_question(qid: str, payload: AnswerIn, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "discuss")
    if not payload.dismiss and not (payload.answer or "").strip():
        raise HTTPException(status_code=422, detail="Provide an answer or dismiss the question.")
    q = await workflow.answer_question(db, ctx.team_id, qid, payload.answer, payload.dismiss, ctx.user.get("email") or "human")
    if q is None:
        raise HTTPException(status_code=404, detail="Question not found")
    return workflow.question_out(q)


@router.get("/teams/{team_id}/tasks")
async def list_tasks(ctx: TeamCtx, db: Db, open: bool = False, kind: str | None = None) -> dict:
    rows = await workflow.list_tasks(db, ctx.team_id, open_only=open, kind=kind)
    return {"tasks": rows}


@router.post("/teams/{team_id}/changes/{name}/tasks", status_code=status.HTTP_201_CREATED)
async def add_task(name: str, payload: HumanTaskIn, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "work")
    out = await workflow.add_task(db, ctx.team_id, name, payload.text, payload.requirementKeys, payload.kind)
    if out is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return {"task": out["task"], "change": service.change_out(out["change"]).model_dump(mode="json")}


@router.post("/teams/{team_id}/changes/{name}/tasks/{task_id}")
async def task_action(name: str, task_id: str, payload: HumanTaskActionIn, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "work")
    out = await workflow.update_task(db, ctx.team_id, name, task_id, payload.action, ctx.user.get("email") or "human", payload.note)
    if out is None:
        raise HTTPException(status_code=404, detail="Change or task not found")
    if out.get("conflict"):
        raise HTTPException(status_code=409, detail=f"Task is claimed by {out['conflict']}")
    return {"task": out["task"], "change": service.change_out(out["change"]).model_dump(mode="json")}


@router.get("/teams/{team_id}/reconciliations")
async def list_reconciliations(ctx: TeamCtx, db: Db, status_: str | None = Query(default=None, alias="status")) -> dict:
    rows = await workflow.list_reconciliations(db, ctx.team_id, status_)
    return {"reconciliations": [workflow.reconciliation_out(r) for r in rows]}


@router.post("/teams/{team_id}/reconciliations/{rid}/resolve")
async def resolve(rid: str, payload: ResolveIn, ctx: TeamCtx, db: Db) -> dict:
    """The reviewer's call on a contradiction. code_right opens a spec change with a
    modified delta; spec_right adds a corrective task; dismissed marks a false positive."""
    # "The code is right" rewrites the spec, so it is the product owner's call. The other
    # two are about the code and the check, so they are the developer's.
    await gate.require_cap(db, ctx, "decide_spec" if payload.decision == "code_right" else "decide_code")
    r = await workflow.resolve_reconciliation(
        db, ctx.org_id, ctx.team_id, rid, payload.decision, ctx.user.get("email") or "human",
        payload.note, payload.statement, payload.criteria,
    )
    if r is None:
        raise HTTPException(status_code=404, detail="Reconciliation not found")
    if payload.decision == "code_right":
        await service.add_author(db, ctx.team_id, r.get("resultChangeName"), ctx.user_id)
    pr = (r.get("ref") or {}).get("pr")
    if pr:
        hooks.schedule(hooks.after_verification(db, ctx.org_id, ctx.team_id, {"pr": pr}, {"uncovered": []}))
        hooks.schedule(hooks.notify_tracker(db, ctx.team_id, "reconciliation", {"pr": pr, "requirementKey": r["requirementKey"], "decision": payload.decision}))
    return workflow.reconciliation_out(r)


@router.get("/teams/{team_id}/specs/report")
async def spec_report(ctx: TeamCtx, db: Db, days: int = Query(default=30, ge=1, le=365)) -> dict:
    return await workflow.report(db, ctx.team_id, days)


# --- Authoring: requirements by hand, drafting, extraction, export, test results ---


@router.post("/teams/{team_id}/requirements", status_code=status.HTTP_201_CREATED)
async def create_requirement(payload: RequirementCreate, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "write_spec")
    try:
        doc = await service.create_requirement(db, ctx.org_id, ctx.team_id, payload, ctx.user.get("email"))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    await service.add_author(db, ctx.team_id, doc.get("changeName"), ctx.user_id)
    return service.requirement_out(doc).model_dump(mode="json")


@router.delete("/teams/{team_id}/requirements/{key:path}")
async def delete_requirement(key: str, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "write_spec")
    was = await db.requirements.find_one({"teamId": ctx.team_id, "key": key, "status": "proposed"}, {"changeName": 1})
    outcome = await service.delete_requirement(db, ctx.team_id, key)
    if outcome is None:
        raise HTTPException(status_code=404, detail="Requirement not found")
    if outcome == "deleted" and was:
        await service.add_author(db, ctx.team_id, was.get("changeName"), ctx.user_id)
    return {"key": key, "outcome": outcome}


def _agent_prompt_for_draft(description: str, group: str | None) -> str:
    return (
        "Draft a spec change in Cognivio for this repository.\n\n"
        f"Description:\n{description.strip()}\n\n"
        + (f"Default group: {group}\n\n" if group else "")
        + "Steps: call list_teams for the team id, then draft_change(team_id, description) and follow the "
        "protocol it returns (propose_change, then ask_questions). Report the change name when done."
    )


@router.post("/teams/{team_id}/changes/draft")
async def draft_change(payload: DraftIn, ctx: TeamCtx, db: Db) -> dict:
    """Draft a change from a description with the org's model key. With no key, returns the
    prompt to paste into a coding agent (which drafts through MCP) instead."""
    await gate.require_cap(db, ctx, "write_spec")
    try:
        draft = await drafting.draft_change(db, ctx.org_id, ctx.team_id, payload.description, payload.group)
    except RuntimeError as e:
        if "No model key" in str(e):
            return {"draft": None, "agentPrompt": _agent_prompt_for_draft(payload.description, payload.group), "note": str(e)}
        raise HTTPException(status_code=502, detail=str(e)) from e
    if payload.apply:
        applied = await drafting.apply_draft(db, ctx.org_id, ctx.team_id, draft, payload.name, ctx.user.get("email") or "human", ctx.user_id)
        return {"draft": draft, "applied": applied}
    return {"draft": draft, "applied": None}


@router.post("/teams/{team_id}/changes/draft/apply", status_code=status.HTTP_201_CREATED)
async def apply_draft(payload: DraftApplyIn, ctx: TeamCtx, db: Db) -> dict:
    """Create the change from a draft the user reviewed (and possibly edited) in the app."""
    await gate.require_cap(db, ctx, "write_spec")
    draft = drafting._normalize_draft(payload.draft, None)
    if not draft["requirements"] and not draft["tasks"]:
        raise HTTPException(status_code=422, detail="The draft has no requirements or tasks.")
    return await drafting.apply_draft(db, ctx.org_id, ctx.team_id, draft, payload.name, ctx.user.get("email") or "human", ctx.user_id)


@router.post("/teams/{team_id}/specs/extract")
async def extract_requirements(ctx: TeamCtx, db: Db, apply: bool = False) -> dict:
    """Extract candidate requirements from the connected repo's docs and tests."""
    await gate.require_cap(db, ctx, "write_spec")
    repos = await team_repos(db, ctx.team_id)
    if not repos:
        raise HTTPException(status_code=404, detail="Connect a repo first (Repo page).")
    try:
        draft = await drafting.extract_from_repos(db, ctx.org_id, ctx.team_id, repos)
    except RuntimeError as e:
        if "No model key" in str(e):
            return {"draft": None, "agentPrompt": (
                "Extract this repository's requirements into Cognivio. Call list_teams for the team id, then "
                "extract_requirements(team_id) and follow the protocol it returns."
            ), "note": str(e)}
        raise HTTPException(status_code=502, detail=str(e)) from e
    except RepoError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    if apply:
        return {"draft": draft, "applied": await drafting.apply_draft(db, ctx.org_id, ctx.team_id, draft, "extracted-requirements", ctx.user.get("email") or "human", ctx.user_id)}
    return {"draft": draft, "applied": None}


@router.get("/teams/{team_id}/specs/export")
async def export_specs(ctx: TeamCtx, db: Db, format: str = Query(default="openspec", pattern="^(openspec|markdown)$")) -> dict:
    files = await export.export_files(db, ctx.team_id, format)
    return {"format": format, "files": files, "fileCount": len(files)}


@router.get("/teams/{team_id}/specs/export.zip")
async def export_specs_zip(ctx: TeamCtx, db: Db, format: str = Query(default="openspec", pattern="^(openspec|markdown)$")) -> Response:
    files = await export.export_files(db, ctx.team_id, format)
    data = export.zip_files(files)
    name = f"cognivio-{format}-{ctx.team['slug']}.zip"
    return Response(content=data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/teams/{team_id}/test-results", status_code=status.HTTP_201_CREATED)
async def test_results(payload: TestResultsIn, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "work")
    out = await ci.record_test_results(
        db, ctx.org_id, ctx.team_id, payload.ref.model_dump(exclude_none=True), [r.model_dump() for r in payload.results],
        payload.changedFiles, actor_name=ctx.user.get("email"),
    )
    if out.get("recorded"):
        out.update(await hooks.after_verification(db, ctx.org_id, ctx.team_id, payload.ref.model_dump(exclude_none=True), out))
    return out


# --- History, comments, approvals, staleness ---


class CommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=10_000)
    requirementKey: str | None = Field(default=None, max_length=300)


@router.get("/teams/{team_id}/changes/{name}/comments")
async def list_comments(name: str, ctx: TeamCtx, db: Db) -> dict:
    return {"comments": [collab.comment_out(c) for c in await collab.list_comments(db, ctx.team_id, name)]}


@router.post("/teams/{team_id}/changes/{name}/comments", status_code=status.HTTP_201_CREATED)
async def add_comment(name: str, payload: CommentIn, ctx: TeamCtx, db: Db) -> dict:
    ensure_role(ctx.role, Role.viewer)
    c = await collab.add_comment(db, ctx.org_id, ctx.team_id, name, payload.body, ctx.user.get("email") or "user", "human", payload.requirementKey)
    if c is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return collab.comment_out(c)


@router.post("/teams/{team_id}/changes/{name}/approve")
async def approve_change(name: str, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "discuss")
    if ctx.team.get("blockSelfApproval") and await db.changes.count_documents({"teamId": ctx.team_id, "name": name, "authors": ctx.user_id}, limit=1):
        raise HTTPException(status_code=403, detail="You wrote or edited this change, so someone else has to approve it. An admin set this rule under Spec, Setup.")
    c = await collab.approve(db, ctx.team_id, name, ctx.user_id, ctx.user.get("email"), True)
    if c is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return service.change_out(c).model_dump(mode="json")


@router.delete("/teams/{team_id}/changes/{name}/approve")
async def unapprove_change(name: str, ctx: TeamCtx, db: Db) -> dict:
    await gate.require_cap(db, ctx, "discuss")
    c = await collab.approve(db, ctx.team_id, name, ctx.user_id, ctx.user.get("email"), False)
    if c is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return service.change_out(c).model_dump(mode="json")


@router.get("/teams/{team_id}/specs/stale")
async def stale(ctx: TeamCtx, db: Db, repo: bool = True) -> dict:
    return await workflow.stale_requirements(db, ctx.team_id, check_repo=repo)
