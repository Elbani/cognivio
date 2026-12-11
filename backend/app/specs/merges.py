"""Noticing that a change's pull request was merged.

Cognivio has read access to the connected repo, so a person does not have to come back and
say "merged". The pull request is found by its branch, spec/<change>, on the Git host: what
a runner reports about it is never taken as proof.

The change is closed only when nothing is left to decide. Otherwise it says what is missing
and is looked at again on the next check.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument

from app.repo_providers import RepoError, merged_pull_request
from app.specs import collab, hooks, notify, service
from app.specs.fingerprint import spec_hash
from app.specs.models import ChangeStatus

logger = logging.getLogger("app.spec_merges")

MIN_INTERVAL = timedelta(minutes=3)
MAX_PER_CHECK = 20

_WAITING = {"build.state": "review", "status": {"$in": [ChangeStatus.proposed.value, ChangeStatus.in_progress.value]}}


def _aware(at: datetime | None) -> datetime | None:
    return at.replace(tzinfo=timezone.utc) if at is not None and at.tzinfo is None else at


async def _left_to_decide(db, team: dict, c: dict) -> str | None:
    """Why a change whose code was merged cannot be closed yet, or None."""
    if (c.get("build") or {}).get("specHash") != spec_hash(c):
        return "The spec was edited after this was built, so the merged code may not match it. Check, then mark the change as merged."
    keys = [d["key"] for d in c.get("deltas", []) if d.get("key")]
    waiting = await db.reconciliations.count_documents({"teamId": c["teamId"], "requirementKey": {"$in": keys}, "status": "open"})
    if waiting:
        return f"{waiting} contradiction(s) under Spec review still need a decision."
    return collab.merge_blocked_reason(team, c)


async def check_merges(db, repo: dict, team_id: str) -> int:
    """Close every change whose pull request was merged. Returns how many were closed.
    Raises RepoError when the Git host cannot be read."""
    from app.api.repos import repo_cfg

    team = await db.teams.find_one({"_id": team_id}) or {}
    if not team.get("specEnabled"):
        return 0
    cfg, closed = repo_cfg(repo), 0
    async for c in db.changes.find({"teamId": team_id, **_WAITING}).sort("updatedAt", -1).limit(MAX_PER_CHECK):
        build = c["build"]
        pr = build.get("merged")
        if not pr:
            # Only a merge since this build was made: an old pull request can have had the same branch name.
            pr = await merged_pull_request(cfg, f"spec/{c['name']}", _aware(build.get("requestedAt")))
            if pr is None:
                continue
        now = datetime.now(timezone.utc)
        reason = await _left_to_decide(db, team, c)
        same = {"_id": c["_id"], "updatedAt": c["updatedAt"], **_WAITING}  # skip if someone is editing it
        if reason:
            if build.get("merged") and build.get("mergeNote") == reason:
                continue
            r = await db.changes.update_one(same, {"$set": {"build.merged": pr, "build.mergeNote": reason}, "$addToSet": {"prRefs": pr["url"]}})
            if r.modified_count:
                hooks.schedule(notify.merge_waiting(db, team_id, c["name"], c.get("title") or c["name"], reason))
            continue
        fresh = await db.changes.find_one_and_update(
            same,
            {"$set": {"status": ChangeStatus.merged.value, "build.merged": pr, "build.mergeNote": None, "updatedAt": now},
             "$addToSet": {"prRefs": pr["url"]}},
            return_document=ReturnDocument.AFTER,
        )
        if fresh is None:
            continue
        await service.apply_merge(db, fresh["orgId"], team_id, fresh, now)
        closed += 1
        title = fresh.get("title") or fresh["name"]
        hooks.schedule(notify.change_status(db, team_id, fresh["name"], title, "merged"))
        hooks.schedule(hooks.notify_tracker(db, team_id, "change.status", {
            "change": fresh["name"], "title": title, "status": "merged", "issueUrl": fresh.get("issueUrl"),
        }))
    return closed


_tasks: set[asyncio.Task] = set()


async def maybe_check_merges(db, team_id: str) -> None:
    """Check in the background, at most once per interval, and only when a change waits.
    Called when people open the changes, when a runner checks in, and by the repo sweep."""
    from app.api.repos import BACKGROUND_SYNC

    if not BACKGROUND_SYNC or not await db.changes.count_documents({"teamId": team_id, **_WAITING}, limit=1):
        return
    now = datetime.now(timezone.utc)
    repo = await db.repos.find_one_and_update(
        {"teamId": team_id, "$or": [{"mergeCheckedAt": None}, {"mergeCheckedAt": {"$lt": now - MIN_INTERVAL}}]},
        {"$set": {"mergeCheckedAt": now}},
    )
    if repo is None:
        return

    async def run() -> None:
        try:
            await check_merges(db, repo, team_id)
        except RepoError as e:
            logger.warning("merge check for project %s failed: %s", team_id, e)
        except Exception:  # noqa: BLE001 - a background check must never take the app down
            logger.exception("merge check for project %s failed", team_id)

    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
