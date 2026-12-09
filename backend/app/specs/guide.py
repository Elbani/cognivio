"""The guide: what this team should do next, computed from its actual state.

Two lists. `setup` is the one-time checklist (a first change, a runner, a first plan, a
first check). `next` is the prioritized queue of work for a person right now: contradictions to
decide, questions to answer, changes to merge or approve, then setup gaps, then spec
hygiene. Each item carries a target the web app can navigate to. Nothing here writes.
"""

from __future__ import annotations

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.specs import workflow
from app.specs.lint import lint_requirements


def _item(id: str, title: str, why: str, view: str, tab: str | None = None, count: int = 0, **extra: object) -> dict:
    target: dict = {"view": view}
    if tab:
        target["tab"] = tab
    target.update({k: v for k, v in extra.items() if v is not None})
    return {"id": id, "title": title, "why": why, "count": count, "target": target}


def _tasks_done(change: dict) -> bool:
    tasks = change.get("tasks") or []
    return bool(tasks) and all(t.get("done") for t in tasks)


async def guide(db: AsyncIOMotorDatabase, team_id: str) -> dict:
    team = await db.teams.find_one({"_id": team_id}, {"orgId": 1, "requiredApprovals": 1})
    required = int((team or {}).get("requiredApprovals") or 0)

    active = [r async for r in db.requirements.find({"teamId": team_id, "status": "active"}, {"key": 1, "title": 1, "statement": 1, "criteria": 1, "citedPaths": 1, "lastVerifiedAt": 1})]
    proposed_reqs = await db.requirements.count_documents({"teamId": team_id, "status": "proposed"})
    evidence_count = await db.evidence.count_documents({"teamId": team_id})

    open_recons = await db.reconciliations.count_documents({"teamId": team_id, "status": "open"})
    open_questions = await db.spec_questions.count_documents({"teamId": team_id, "status": "open"})
    changes = [c async for c in db.changes.find({"teamId": team_id, "status": {"$in": ["proposed", "in_progress"]}}, {"name": 1, "title": 1, "status": 1, "tasks": 1, "approvals": 1, "deltas": 1})]

    runner_seen = bool(((await db.teams.find_one({"_id": team_id}, {"specRunner": 1})) or {}).get("specRunner"))
    built = await db.changes.count_documents({"teamId": team_id, "build": {"$exists": True}}) > 0

    # The one-time path to a first build, in the order a person meets it.
    setup = [
        {"id": "requirements", "title": "Write your first change", "done": bool(active) or proposed_reqs > 0,
         "detail": "Say what the product must do: a requirement with acceptance criteria, in a change.", "target": {"view": "spec", "tab": "changes"}},
        {"id": "runner", "title": "Start the runner", "done": runner_seen,
         "detail": "Cognivio cannot run code. The runner is one command you start next to your code. Setup shows it, filled in for this project.",
         "target": {"view": "spec", "tab": "setup"}},
        {"id": "build", "title": "Ask an agent for a plan", "done": built,
         "detail": "Open a change and click Plan with an agent. It comes back with a plan and its questions.", "target": {"view": "spec", "tab": "changes"}},
        {"id": "verification", "title": "Get a first check", "done": evidence_count > 0,
         "detail": "After a build, a second agent checks the result against the spec. The verdicts show up in Spec review.", "target": {"view": "review", "tab": "history"}},
    ]

    nxt: list[dict] = []
    if open_recons:
        nxt.append(_item("contradictions", f"Decide {open_recons} contradiction{'s' if open_recons != 1 else ''}",
                         "Code and spec disagree. Decide which is right so the agent stops guessing.", "review", "inbox", open_recons))
    if open_questions:
        nxt.append(_item("questions", f"Answer {open_questions} question{'s' if open_questions != 1 else ''}",
                         "An agent is blocked until someone answers.", "review", "inbox", open_questions))
    ready = [c for c in changes if _tasks_done(c) and len(c.get("approvals") or []) >= required]
    for c in ready[:3]:
        nxt.append(_item(f"merge:{c['name']}", f"Mark merged: {c['title']}", "All tasks are done and approvals are in. Merging makes the deltas the live spec.",
                         "spec", "changes", 1, change=c["name"]))
    awaiting = [c for c in changes if required > 0 and _tasks_done(c) and len(c.get("approvals") or []) < required]
    if awaiting:
        nxt.append(_item("approvals", f"Approve {len(awaiting)} change{'s' if len(awaiting) != 1 else ''}",
                         f"Built and waiting on {required} approval{'s' if required != 1 else ''} each.", "review", "inbox", len(awaiting)))
    unplanned = [c for c in changes if c["status"] == "proposed" and not (c.get("tasks") or [])]
    for c in unplanned[:2]:
        nxt.append(_item(f"plan:{c['name']}", f"Plan: {c['title']}", "Proposed with no tasks yet. Ask your agent to analyze the change and break it into tasks.",
                         "spec", "changes", 1, change=c["name"]))
    for s in setup:
        if not s["done"]:
            nxt.append(_item(f"setup:{s['id']}", s["title"], s["detail"], s["target"]["view"], s["target"].get("tab")))
            break  # one setup gap at a time
    if active:
        lint = lint_requirements(active)
        errs = int(lint["counts"].get("error", 0)) if isinstance(lint.get("counts"), dict) else 0
        if errs:
            nxt.append(_item("lint", f"Tighten {errs} requirement{'s' if errs != 1 else ''}",
                             "Missing or vague acceptance criteria. An agent cannot verify what is not testable.", "spec", "requirements", errs, filter="lint"))
        stale = await workflow.stale_requirements(db, team_id, check_repo=False)
        never = len(stale.get("neverVerified", []))
        aged = len(stale.get("aged", []))
        if never + aged and evidence_count > 0:
            nxt.append(_item("stale", f"Re-verify {never + aged} requirement{'s' if never + aged != 1 else ''}",
                             "Never verified or verified too long ago. Ask the agent to verify them on the next task.", "insights", None, never + aged))
    if not nxt:
        nxt.append(_item("next-feature", "Describe the next feature", "Nothing is waiting on you. Start the next change from a description and get a draft to review.",
                         "spec", "requirements", 0, action="draft"))

    done = sum(1 for s in setup if s["done"])
    stage = "empty" if not setup[0]["done"] else "setup" if done < len(setup) else "running"
    return {"stage": stage, "setup": setup, "setupDone": done, "next": nxt}
