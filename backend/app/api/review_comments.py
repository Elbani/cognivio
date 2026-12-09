"""The queue of review comments waiting to become lessons, for people and for agents.

Filled by `app.api.repos.sync_review_comments`. See app/core/review_feedback.py for the
whole pipeline.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query

from app.api.agent import AgentCtx, _agent_team, _audit, require_scope
from app.api.deps import Db, TeamCtx, ensure_role
from app.api.repos import sync_review_comments
from app.core.review_feedback import (
    INSTRUCTIONS,
    STATE_CAPTURED,
    STATE_DISMISSED,
    STATE_NEW,
    comment_out,
)
from app.models.enums import ApiScope, Role
from app.models.schemas import ReviewCommentSettle
from app.repo_providers import RepoError

router = APIRouter(prefix="/api", tags=["review-comments"])

_STATES = f"^({STATE_NEW}|{STATE_CAPTURED}|{STATE_DISMISSED})$"


async def _settle(db, comment: dict, payload: ReviewCommentSettle, by: dict) -> dict:
    """Record what became of a comment. A captured comment must name a live doc of the
    same project, and that doc gets a pointer back to the comment (`fromReview`), so a
    reader can see which review a rule came from."""
    update: dict = {
        "state": payload.outcome,
        "settledAt": datetime.now(timezone.utc),
        "settledBy": by,
        "note": payload.note or None,
        "memoryId": None,
    }
    if payload.outcome == STATE_CAPTURED:
        if not payload.memoryId:
            raise HTTPException(status_code=422, detail="memoryId is required when outcome is 'captured'.")
        memory = await db.memories.find_one(
            {"_id": payload.memoryId, "teamId": comment["teamId"], "deletedAt": None}, {"_id": 1}
        )
        if memory is None:
            raise HTTPException(status_code=404, detail="No doc with that id in this project.")
        update["memoryId"] = payload.memoryId
        await db.memories.update_one(
            {"_id": payload.memoryId, "fromReview.commentId": {"$ne": comment["_id"]}},
            {"$push": {"fromReview": {
                "commentId": comment["_id"],
                "url": comment.get("url"),
                "author": comment.get("author"),
                "prNumber": comment.get("prNumber"),
                "prTitle": comment.get("prTitle"),
            }}},
        )
    elif comment.get("memoryId"):
        # Dismissed after having been captured: the doc no longer came from it.
        await db.memories.update_one(
            {"_id": comment["memoryId"]}, {"$pull": {"fromReview": {"commentId": comment["_id"]}}}
        )
    await db.review_comments.update_one({"_id": comment["_id"]}, {"$set": update})
    return comment_out({**comment, **update})


# --- People ---


@router.get("/teams/{team_id}/review-comments")
async def list_review_comments(
    ctx: TeamCtx, db: Db, state: str = Query(default=STATE_NEW, pattern=_STATES), limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    query = {"teamId": ctx.team_id, "state": state}
    comments = [c async for c in db.review_comments.find(query).sort("mergedAt", -1).limit(limit)]
    titles: dict[str, str] = {}
    ids = [c["memoryId"] for c in comments if c.get("memoryId")]
    if ids:
        async for m in db.memories.find({"_id": {"$in": ids}}, {"title": 1}):
            titles[m["_id"]] = m["title"]
    counts = {
        s: await db.review_comments.count_documents({"teamId": ctx.team_id, "state": s})
        for s in (STATE_NEW, STATE_CAPTURED, STATE_DISMISSED)
    }
    return {
        "comments": [comment_out(c) | {"memoryTitle": titles.get(c.get("memoryId") or "")} for c in comments],
        "counts": counts,
    }


@router.post("/teams/{team_id}/review-comments/{comment_id}/settle")
async def settle_review_comment(comment_id: str, payload: ReviewCommentSettle, ctx: TeamCtx, db: Db) -> dict:
    ensure_role(ctx.role, Role.editor)
    comment = await db.review_comments.find_one({"_id": comment_id, "teamId": ctx.team_id})
    if comment is None:
        raise HTTPException(status_code=404, detail="Review comment not found")
    return await _settle(db, comment, payload, {"kind": "human", "userId": ctx.user_id})


@router.post("/teams/{team_id}/repo/review-sync")
async def run_review_sync(ctx: TeamCtx, db: Db) -> dict:
    """Read the review comments of recently merged pull requests now. It otherwise runs
    with the drift check."""
    ensure_role(ctx.role, Role.editor)
    if not ctx.team.get("reviewLessons"):
        raise HTTPException(status_code=409, detail="Lessons from code review are off for this project. A project admin can turn them on, on the Repo page.")
    repo = await db.repos.find_one({"teamId": ctx.team_id})
    if repo is None:
        raise HTTPException(status_code=404, detail="No repo connected for this project")
    try:
        return await sync_review_comments(db, repo, ctx.team_id)
    except RepoError as e:
        await db.repos.update_one({"_id": repo["_id"]}, {"$set": {"reviewSyncError": str(e)[:300]}})
        raise HTTPException(status_code=502, detail=str(e)) from e


# --- Agents ---


@router.get("/v1/teams/{team_id}/review-comments")
async def agent_review_comments(
    team_id: str, ctx: AgentCtx, db: Db,
    limit: int = Query(default=10, ge=1, le=30),
    path: str | None = Query(default=None, description="Only comments on files under this path"),
) -> dict:
    """Review comments waiting to be turned into lessons, with what to do with them."""
    require_scope(ctx, ApiScope.memory_read)
    await _agent_team(db, ctx, team_id)
    query: dict = {"teamId": team_id, "state": STATE_NEW}
    pending = await db.review_comments.count_documents(query)
    if path:
        query["path"] = {"$regex": "^" + re.escape(path.strip().lstrip("./"))}
    comments = [c async for c in db.review_comments.find(query).sort("mergedAt", -1).limit(limit)]
    keep = ("id", "path", "line", "body", "replies", "diffHunk", "prNumber", "prTitle", "url")
    await _audit(db, ctx, "review.list", teamId=team_id, resultCount=len(comments))
    return {
        "pending": pending,
        "comments": [{k: v for k, v in comment_out(c).items() if k in keep} for c in comments],
        "instructions": INSTRUCTIONS if comments else "No review comments are waiting.",
    }


@router.post("/v1/review-comments/{comment_id}/settle")
async def agent_settle_review_comment(comment_id: str, payload: ReviewCommentSettle, ctx: AgentCtx, db: Db) -> dict:
    require_scope(ctx, ApiScope.memory_write)
    comment = await db.review_comments.find_one({"_id": comment_id, "orgId": ctx.org_id})
    if comment is None:
        raise HTTPException(status_code=404, detail="Review comment not found")
    await _agent_team(db, ctx, comment["teamId"])  # enforces the key's project scope
    out = await _settle(db, comment, payload, {"kind": "agent", "keyName": ctx.key.get("name")})
    await _audit(
        db, ctx, "review.settle", teamId=comment["teamId"], commentId=comment_id,
        outcome=payload.outcome, memoryId=out["memoryId"], note=payload.note or None,
    )
    return out
