"""The loop around a requirement: questions before code, tasks during, reconciliation
after a contradiction, and the report that says whether any of it is working.

Collections:
  spec_questions   clarifying questions raised against a change or requirement
  reconciliations  one row per contradicted verdict awaiting a human decision
  changes.tasks    task rows live inside the change document (see ensure_task_ids)
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING

from app.specs.lint import lint_requirements
from app.specs.models import ChangeStatus, RequirementStatus, Verdict
from app.utils import slugify


async def create_indexes(db: AsyncIOMotorDatabase) -> None:
    await db.spec_questions.create_index([("teamId", ASCENDING), ("status", ASCENDING), ("createdAt", DESCENDING)])
    await db.spec_questions.create_index([("teamId", ASCENDING), ("changeName", ASCENDING)])
    await db.reconciliations.create_index([("teamId", ASCENDING), ("status", ASCENDING), ("createdAt", DESCENDING)])
    await db.reconciliations.create_index([("teamId", ASCENDING), ("requirementKey", ASCENDING), ("ref.pr", ASCENDING)])


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- Questions (challenge stage) ---


def question_out(q: dict) -> dict:
    return {
        "id": q["_id"],
        "teamId": q["teamId"],
        "changeName": q.get("changeName"),
        "requirementKey": q.get("requirementKey"),
        "question": q["question"],
        "options": q.get("options", []),
        "answer": q.get("answer"),
        "status": q.get("status", "open"),
        "askedBy": q.get("askedBy"),
        "answeredBy": q.get("answeredBy"),
        "createdAt": q["createdAt"],
        "answeredAt": q.get("answeredAt"),
    }


async def ask_questions(
    db: AsyncIOMotorDatabase, org_id: str, team_id: str, items: list[dict], actor: str,
) -> list[dict]:
    """Insert clarifying questions. Duplicates (same change + same text) are skipped so an
    agent re-running analyze_change does not pile them up."""
    now = _now()
    out: list[dict] = []
    new: list[dict] = []
    for it in items:
        text = " ".join(str(it.get("question") or "").split())
        if not text:
            continue
        change_name = it.get("changeName")
        dup = await db.spec_questions.find_one({
            "teamId": team_id, "changeName": change_name, "questionNormalized": text.lower(),
        })
        if dup is not None:
            if dup.get("status") == "dismissed" and dup.get("replacedByPlan"):
                # No person dismissed it: a newer plan replaced it, and now it is asked again.
                again = {"status": "open", "answer": None, "answeredAt": None, "replacedByPlan": False}
                await db.spec_questions.update_one({"_id": dup["_id"]}, {"$set": again})
                dup = {**dup, **again}
            out.append(dup)
            continue
        doc = {
            "_id": str(ObjectId()),
            "orgId": org_id,
            "teamId": team_id,
            "changeName": change_name,
            "requirementKey": it.get("requirementKey"),
            "question": text,
            "questionNormalized": text.lower(),
            "options": [str(o) for o in (it.get("options") or [])][:6],
            "answer": None,
            "status": "open",
            "askedBy": actor,
            "createdAt": now,
        }
        await db.spec_questions.insert_one(doc)
        out.append(doc)
        new.append(doc)
    if new:
        # One message for the batch, however many questions an agent sends.
        from app.specs import notify
        from app.specs.hooks import schedule

        schedule(notify.questions(db, team_id, new[0]["changeName"], [d["question"] for d in new]))
    return out


async def answer_question(
    db: AsyncIOMotorDatabase, team_id: str, qid: str, answer: str | None, dismiss: bool, actor: str,
) -> dict | None:
    q = await db.spec_questions.find_one({"_id": qid, "teamId": team_id})
    if q is None:
        return None
    update = {
        "status": "dismissed" if dismiss else "answered",
        "answer": None if dismiss else (answer or "").strip(),
        "answeredBy": actor,
        "answeredAt": _now(),
    }
    await db.spec_questions.update_one({"_id": qid}, {"$set": update})
    name = q.get("changeName")
    if q.get("status") == "open" and name and not await db.spec_questions.count_documents({"teamId": team_id, "changeName": name, "status": "open"}, limit=1):
        c = await db.changes.find_one({"teamId": team_id, "name": name, "build.state": "planned"}, {"title": 1})
        if c is not None:
            from app.specs import notify
            from app.specs.hooks import schedule

            schedule(notify.build(db, team_id, name, c.get("title") or name, "planned", "plan"))
    return {**q, **update}


async def list_questions(
    db: AsyncIOMotorDatabase, team_id: str, status: str | None, change_name: str | None, limit: int = 200,
) -> list[dict]:
    q: dict = {"teamId": team_id}
    if status:
        q["status"] = status
    if change_name:
        q["changeName"] = change_name
    return [x async for x in db.spec_questions.find(q).sort("createdAt", -1).limit(limit)]


async def analyze_change(db: AsyncIOMotorDatabase, team_id: str, change_name: str) -> dict | None:
    """Everything the agent needs to challenge a change before code: the deltas, the
    baseline text they modify, deterministic lint findings, and the questions already
    asked (so it adds new ones instead of repeating)."""
    change = await db.changes.find_one({"teamId": team_id, "name": change_name})
    if change is None:
        return None
    deltas = change.get("deltas", [])
    keys = [d["key"] for d in deltas if d.get("key")]
    baseline = {r["key"]: r async for r in db.requirements.find({"teamId": team_id, "key": {"$in": keys}})}
    # Lint the text as it would be after the change: delta text wins over baseline.
    to_lint: list[dict] = []
    for d in deltas:
        if d.get("delta") == "removed":
            continue
        base = baseline.get(d["key"], {})
        to_lint.append({
            "key": d["key"], "title": d.get("title") or base.get("title"),
            "statement": d.get("statement") or base.get("statement", ""),
            "criteria": d.get("criteria") or base.get("criteria", []),
            "citedPaths": base.get("citedPaths", []),
        })
    lint = lint_requirements(to_lint)
    questions = await list_questions(db, team_id, None, change_name)
    return {
        "change": change,
        "deltas": deltas,
        "baseline": {k: {"title": v.get("title"), "statement": v.get("statement"), "criteria": v.get("criteria", [])} for k, v in baseline.items()},
        "lint": lint,
        "questions": [question_out(q) for q in questions],
    }


# --- Tasks (inside change documents) ---


def ensure_task_ids(change: dict) -> list[dict]:
    """Normalize a change's tasks to the full shape, assigning ids to legacy rows."""
    tasks = []
    for i, t in enumerate(change.get("tasks", [])):
        if isinstance(t, str):
            t = {"text": t, "done": False}
        tid = t.get("id") or f"t{i + 1}"
        tasks.append({
            "id": tid,
            "text": t.get("text", ""),
            "done": bool(t.get("done")),
            "kind": t.get("kind", "plan"),
            "requirementKeys": t.get("requirementKeys", []),
            "claimedBy": t.get("claimedBy"),
            "claimedAt": t.get("claimedAt"),
            "completedAt": t.get("completedAt"),
            "note": t.get("note"),
        })
    return tasks


async def _save_tasks(db: AsyncIOMotorDatabase, change: dict, tasks: list[dict]) -> dict:
    now = _now()
    status = change.get("status")
    # A change with a claimed task is in progress; all done and it stays where it is
    # (merging is a human decision made in review, not something a task flip does).
    if status == ChangeStatus.proposed.value and any(t.get("claimedBy") for t in tasks):
        status = ChangeStatus.in_progress.value
    await db.changes.update_one({"_id": change["_id"]}, {"$set": {"tasks": tasks, "status": status, "updatedAt": now}})
    return {**change, "tasks": tasks, "status": status, "updatedAt": now}


async def add_task(
    db: AsyncIOMotorDatabase, team_id: str, change_name: str, text: str, requirement_keys: list[str],
    kind: str = "plan",
) -> dict | None:
    change = await db.changes.find_one({"teamId": team_id, "name": change_name})
    if change is None:
        return None
    tasks = ensure_task_ids(change)
    tid = f"t{len(tasks) + 1}"
    while any(t["id"] == tid for t in tasks):
        tid += "x"
    tasks.append({
        "id": tid, "text": text.strip(), "done": False, "kind": kind, "requirementKeys": requirement_keys,
        "claimedBy": None, "claimedAt": None, "completedAt": None, "note": None,
    })
    saved = await _save_tasks(db, change, tasks)
    return {"change": saved, "task": tasks[-1]}


async def update_task(
    db: AsyncIOMotorDatabase, team_id: str, change_name: str, task_id: str, action: str, actor: str,
    note: str | None = None,
) -> dict | None:
    """action: claim | release | complete | reopen. Returns {change, task} or None."""
    change = await db.changes.find_one({"teamId": team_id, "name": change_name})
    if change is None:
        return None
    tasks = ensure_task_ids(change)
    task = next((t for t in tasks if t["id"] == task_id), None)
    if task is None:
        return None
    now = _now()
    if action == "claim":
        if task["claimedBy"] and task["claimedBy"] != actor and not task["done"]:
            return {"change": change, "task": task, "conflict": task["claimedBy"]}
        task["claimedBy"] = actor
        task["claimedAt"] = now
    elif action == "release":
        task["claimedBy"] = None
        task["claimedAt"] = None
    elif action == "complete":
        task["done"] = True
        task["completedAt"] = now
        task["claimedBy"] = task["claimedBy"] or actor
    elif action == "reopen":
        task["done"] = False
        task["completedAt"] = None
    if note:
        task["note"] = note.strip()[:2000]
    saved = await _save_tasks(db, change, tasks)
    return {"change": saved, "task": task}


async def list_tasks(db: AsyncIOMotorDatabase, team_id: str, open_only: bool, kind: str | None) -> list[dict]:
    out: list[dict] = []
    async for c in db.changes.find({"teamId": team_id, "status": {"$nin": [ChangeStatus.archived.value]}}):
        for t in ensure_task_ids(c):
            if open_only and t["done"]:
                continue
            if kind and t["kind"] != kind:
                continue
            out.append({**t, "changeName": c["name"], "changeTitle": c.get("title", c["name"]), "changeStatus": c.get("status")})
    return out


# --- Reconciliation (a contradiction needs a human decision) ---


def reconciliation_out(r: dict) -> dict:
    return {
        "id": r["_id"],
        "teamId": r["teamId"],
        "requirementKey": r["requirementKey"],
        "requirementTitle": r.get("requirementTitle"),
        "criterion": r.get("criterion"),
        "evidence": r.get("evidence"),
        "files": r.get("files", []),
        "ref": r.get("ref", {}),
        "evidenceId": r.get("evidenceId"),
        "status": r.get("status", "open"),
        "decision": r.get("decision"),
        "note": r.get("note"),
        "resultChangeName": r.get("resultChangeName"),
        "resultTaskId": r.get("resultTaskId"),
        "raisedBy": r.get("raisedBy"),
        "resolvedBy": r.get("resolvedBy"),
        "createdAt": r["createdAt"],
        "resolvedAt": r.get("resolvedAt"),
    }


async def open_reconciliation(db: AsyncIOMotorDatabase, org_id: str, team_id: str, evidence: dict, req: dict) -> dict:
    """One open reconciliation per (requirement, PR). A repeat contradiction on the same PR
    updates the evidence instead of stacking rows."""
    ref = evidence.get("ref", {})
    existing = await db.reconciliations.find_one({
        "teamId": team_id, "requirementKey": req["key"], "status": "open", "ref.pr": ref.get("pr"),
    })
    now = _now()
    fields = {
        "criterion": evidence.get("criterion"),
        "evidence": evidence.get("evidence"),
        "files": evidence.get("files", []),
        "evidenceId": evidence["_id"],
        "ref": ref,
        "raisedBy": evidence.get("keyName") or evidence.get("actor"),
        "updatedAt": now,
    }
    if existing:
        await db.reconciliations.update_one({"_id": existing["_id"]}, {"$set": fields})
        return {**existing, **fields}
    doc = {
        "_id": str(ObjectId()),
        "orgId": org_id,
        "teamId": team_id,
        "requirementKey": req["key"],
        "requirementTitle": req.get("title"),
        "status": "open",
        "createdAt": now,
        **fields,
    }
    await db.reconciliations.insert_one(doc)
    return doc


def _pr_slug(ref: dict) -> str:
    pr = str(ref.get("pr") or "")
    m = re.search(r"(\d+)\s*$", pr)
    return f"pr-{m.group(1)}" if m else (slugify(pr) or "manual")


async def resolve_reconciliation(
    db: AsyncIOMotorDatabase, org_id: str, team_id: str, rid: str, decision: str, actor: str,
    note: str | None = None, statement: str | None = None, criteria: list[str] | None = None,
) -> dict | None:
    """decision: code_right (the spec must follow: open a change with a modified delta),
    spec_right (the code must change: add a corrective task an agent can claim), or
    dismissed (false positive; counts against flag precision in the report)."""
    r = await db.reconciliations.find_one({"_id": rid, "teamId": team_id})
    if r is None:
        return None
    if r.get("status") != "open":
        return r
    req = await db.requirements.find_one({"teamId": team_id, "key": r["requirementKey"]})
    now = _now()
    update: dict = {"status": decision, "decision": decision, "note": note, "resolvedBy": actor, "resolvedAt": now}
    change_name = f"reconcile-{_pr_slug(r.get('ref', {}))}"

    if decision == "code_right" and req is not None:
        from app.specs.parsers import ParsedChange, ParsedRequirement
        from app.specs.service import _upsert_change

        new_statement = (statement or req.get("statement") or "").strip()
        new_criteria = criteria if criteria is not None else list(req.get("criteria", []))
        if note and not statement and not criteria:
            new_criteria = new_criteria + [f"Updated after {r.get('ref', {}).get('pr') or 'review'}: {note.strip()}"]
        parsed = ParsedChange(
            name=change_name, title=f"Spec follows code ({r.get('ref', {}).get('pr') or 'review'})",
            source_path=f"changes/{change_name}", source_format="reconciliation",
            summary="Requirements the reviewer decided should follow the shipped code.",
            requirements=[ParsedRequirement(
                key=req["key"], title=req.get("title") or req["key"], statement=new_statement, group=req.get("group", ""),
                source_path=f"changes/{change_name}", source_format="reconciliation", criteria=new_criteria,
                delta="modified", change_name=change_name,
            )],
        )
        existing = await db.changes.find_one({"teamId": team_id, "name": change_name})
        if existing:
            deltas = [d for d in existing.get("deltas", []) if d.get("key") != req["key"]]
            deltas.append({"key": req["key"], "delta": "modified", "title": req.get("title"), "statement": new_statement,
                           "criteria": new_criteria, "group": req.get("group"), "renamedFrom": None})
            await db.changes.update_one({"_id": existing["_id"]}, {"$set": {"deltas": deltas, "updatedAt": now}})
        else:
            await _upsert_change(db, org_id, team_id, parsed, now)
        update["resultChangeName"] = change_name

    elif decision == "spec_right":
        pr = r.get("ref", {}).get("pr")
        target = None
        if pr:
            target = await db.changes.find_one({"teamId": team_id, "prRefs": pr, "status": {"$ne": ChangeStatus.archived.value}})
        if target is None:
            target = await db.changes.find_one({"teamId": team_id, "name": change_name})
        if target is None:
            from app.specs.parsers import ParsedChange
            from app.specs.service import _upsert_change

            target = await _upsert_change(db, org_id, team_id, ParsedChange(
                name=change_name, title=f"Fixes from review ({pr or 'manual'})",
                source_path=f"changes/{change_name}", source_format="reconciliation",
                summary="Corrective tasks raised from contradicted requirements.",
            ), now)
            if pr:
                await db.changes.update_one({"_id": target["_id"]}, {"$addToSet": {"prRefs": pr}})
        text = f"Fix {r['requirementKey']}: {r.get('criterion') or 'make the code satisfy the requirement'}"
        added = await add_task(db, team_id, target["name"], text, [r["requirementKey"]], kind="corrective")
        if added:
            update["resultChangeName"] = target["name"]
            update["resultTaskId"] = added["task"]["id"]

    await db.reconciliations.update_one({"_id": rid}, {"$set": update})
    return {**r, **update}


async def list_reconciliations(db: AsyncIOMotorDatabase, team_id: str, status: str | None, limit: int = 200) -> list[dict]:
    q: dict = {"teamId": team_id}
    if status:
        q["status"] = status
    return [x async for x in db.reconciliations.find(q).sort("createdAt", -1).limit(limit)]


# --- Report (is the loop working?) ---


async def stale_requirements(db: AsyncIOMotorDatabase, team_id: str, check_repo: bool = True) -> dict:
    """Active requirements that need re-verifying: never verified, verified longer ago than
    the team's staleAfterDays, or (with a connected repo) a cited file changed after the
    last verdict."""
    team = await db.teams.find_one({"_id": team_id}, {"staleAfterDays": 1})
    days = int(team.get("staleAfterDays", 90)) if team and team.get("staleAfterDays") is not None else 90
    now = _now()
    cutoff = now - timedelta(days=days) if days > 0 else None
    rows = [r async for r in db.requirements.find({"teamId": team_id, "status": RequirementStatus.active.value}, {"key": 1, "title": 1, "lastVerifiedAt": 1, "citedPaths": 1})]
    never: list[dict] = []
    aged: list[dict] = []
    for r in rows:
        lv = r.get("lastVerifiedAt")
        if lv is None:
            never.append({"key": r["key"], "title": r.get("title"), "reason": "never verified"})
        elif cutoff is not None:
            if lv.tzinfo is None:
                lv = lv.replace(tzinfo=timezone.utc)
            if lv < cutoff:
                aged.append({"key": r["key"], "title": r.get("title"), "reason": f"last verified {(now - lv).days} days ago", "lastVerifiedAt": lv})
    changed: list[dict] = []
    repos_checked = 0
    if check_repo:
        from app.api.repos import repo_cfg
        from app.repo_providers import RepoError, last_commit_dates

        cited = sorted({p for r in rows if r.get("lastVerifiedAt") for p in r.get("citedPaths", [])})
        async for repo in db.repos.find({"teamId": team_id}):
            if not cited:
                break
            try:
                dates = await last_commit_dates(repo_cfg(repo), cited)
            except RepoError:
                continue
            repos_checked += 1
            for r in rows:
                lv = r.get("lastVerifiedAt")
                if lv is None:
                    continue
                if lv.tzinfo is None:
                    lv = lv.replace(tzinfo=timezone.utc)
                moved = [p for p in r.get("citedPaths", []) if p in dates and dates[p] > lv]
                if moved and not any(c["key"] == r["key"] for c in changed):
                    changed.append({"key": r["key"], "title": r.get("title"), "reason": "cited file changed after last verdict", "files": moved, "repo": repo["projectPath"]})
    return {"staleAfterDays": days, "neverVerified": never, "aged": aged, "citedFileChanged": changed, "reposChecked": repos_checked,
            "total": len(never) + len(aged) + len(changed)}


async def report(db: AsyncIOMotorDatabase, team_id: str, days: int = 30) -> dict:
    since = _now() - timedelta(days=days)

    # Verdicts per PR in the window.
    by_pr: dict[str, dict] = {}
    by_actor: dict[str, int] = {}
    async for e in db.evidence.find({"teamId": team_id, "at": {"$gte": since}}):
        pr = (e.get("ref") or {}).get("pr") or "(no PR)"
        row = by_pr.setdefault(pr, {"pr": pr, "verdicts": {}, "requirements": set(), "lastAt": e["at"]})
        row["verdicts"][e["verdict"]] = row["verdicts"].get(e["verdict"], 0) + 1
        row["requirements"].add(e["requirementKey"])
        if e["at"] > row["lastAt"]:
            row["lastAt"] = e["at"]
        by_actor[e.get("actor", "agent")] = by_actor.get(e.get("actor", "agent"), 0) + 1
    prs = sorted(
        ({**r, "requirements": len(r["requirements"])} for r in by_pr.values()),
        key=lambda r: r["lastAt"], reverse=True,
    )

    # Flag precision: how reviewers resolved contradictions. Dismissed = false positive.
    recon_counts: dict[str, int] = {}
    async for r in db.reconciliations.find({"teamId": team_id, "createdAt": {"$gte": since}}, {"status": 1}):
        recon_counts[r.get("status", "open")] = recon_counts.get(r.get("status", "open"), 0) + 1
    resolved = sum(v for k, v in recon_counts.items() if k != "open")
    accepted = recon_counts.get("code_right", 0) + recon_counts.get("spec_right", 0)
    accept_rate = round(accepted / resolved, 3) if resolved else None

    changed = [
        {"key": r["key"], "title": r.get("title"), "status": r.get("status"), "updatedAt": r["updatedAt"], "changeName": r.get("changeName")}
        async for r in db.requirements.find({"teamId": team_id, "updatedAt": {"$gte": since}}, {"key": 1, "title": 1, "status": 1, "updatedAt": 1, "changeName": 1}).sort("updatedAt", -1).limit(100)
    ]
    never_verified = [
        {"key": r["key"], "title": r.get("title"), "citedPaths": r.get("citedPaths", [])}
        async for r in db.requirements.find({"teamId": team_id, "status": RequirementStatus.active.value, "lastVerdict": None}, {"key": 1, "title": 1, "citedPaths": 1}).sort("key", 1).limit(100)
    ]
    contradicted = [
        {"key": r["key"], "title": r.get("title"), "lastVerifiedAt": r.get("lastVerifiedAt")}
        async for r in db.requirements.find({"teamId": team_id, "lastVerdict": Verdict.contradicted.value}, {"key": 1, "title": 1, "lastVerifiedAt": 1}).limit(100)
    ]
    merged = [
        {"name": c["name"], "title": c.get("title"), "updatedAt": c["updatedAt"], "prRefs": c.get("prRefs", [])}
        async for c in db.changes.find({"teamId": team_id, "status": ChangeStatus.merged.value, "updatedAt": {"$gte": since}}).sort("updatedAt", -1).limit(50)
    ]
    open_questions = await db.spec_questions.count_documents({"teamId": team_id, "status": "open"})
    open_recons = await db.reconciliations.count_documents({"teamId": team_id, "status": "open"})
    open_tasks = len(await list_tasks(db, team_id, open_only=True, kind=None))
    stale = await stale_requirements(db, team_id, check_repo=False)

    return {
        "days": days,
        "prs": prs,
        "verdictsByActor": by_actor,
        "reconciliations": recon_counts,
        "flagAcceptRate": accept_rate,
        "flagAcceptNote": (
            "Contradictions a reviewer confirmed as real, over all contradictions raised. Below 60% the verifier is too noisy."
        ),
        "requirementsChanged": changed,
        "neverVerified": never_verified,
        "currentlyContradicted": contradicted,
        "changesMerged": merged,
        "open": {"questions": open_questions, "reconciliations": open_recons, "tasks": open_tasks},
        "stale": stale,
    }
