"""Review collaboration on changes: comment threads, approvals, and the merge gate.

A team can require N approvals before a change merges (team setting `requiredApprovals`,
default 0). Approvals are per person and stop counting when the text changes (see
fingerprint.py), so a sign-off always refers to the text that was reviewed.
"""

from __future__ import annotations

from datetime import datetime, timezone

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING

from app.specs.fingerprint import spec_hash, valid_approvals


async def create_indexes(db: AsyncIOMotorDatabase) -> None:
    await db.change_comments.create_index([("teamId", ASCENDING), ("changeName", ASCENDING), ("createdAt", DESCENDING)])


def comment_out(c: dict) -> dict:
    return {
        "id": c["_id"],
        "changeName": c["changeName"],
        "requirementKey": c.get("requirementKey"),
        "body": c["body"],
        "author": c.get("author"),
        "actor": c.get("actor", "human"),
        "createdAt": c["createdAt"],
    }


async def add_comment(db: AsyncIOMotorDatabase, org_id: str, team_id: str, change_name: str, body: str, author: str, actor: str, requirement_key: str | None = None) -> dict | None:
    change = await db.changes.find_one({"teamId": team_id, "name": change_name})
    if change is None:
        return None
    doc = {
        "_id": str(ObjectId()),
        "orgId": org_id,
        "teamId": team_id,
        "changeName": change_name,
        "requirementKey": requirement_key,
        "body": body.strip()[:10_000],
        "author": author,
        "actor": actor,
        "createdAt": datetime.now(timezone.utc),
    }
    await db.change_comments.insert_one(doc)
    await db.changes.update_one({"_id": change["_id"]}, {"$inc": {"commentCount": 1}, "$set": {"updatedAt": doc["createdAt"]}})
    return doc


async def list_comments(db: AsyncIOMotorDatabase, team_id: str, change_name: str, limit: int = 200) -> list[dict]:
    rows = [c async for c in db.change_comments.find({"teamId": team_id, "changeName": change_name}).sort("createdAt", 1).limit(limit)]
    return rows


async def approve(db: AsyncIOMotorDatabase, team_id: str, change_name: str, user_id: str, email: str | None, on: bool) -> dict | None:
    change = await db.changes.find_one({"teamId": team_id, "name": change_name})
    if change is None:
        return None
    approvals = [a for a in valid_approvals(change) if a.get("userId") != user_id]
    if on:
        approvals.append({"userId": user_id, "email": email, "at": datetime.now(timezone.utc), "specHash": spec_hash(change)})
    await db.changes.update_one({"_id": change["_id"]}, {"$set": {"approvals": approvals, "updatedAt": datetime.now(timezone.utc)}})
    return {**change, "approvals": approvals}


async def clear_approvals(db: AsyncIOMotorDatabase, change_id: str) -> None:
    """Deltas changed: earlier sign-offs no longer describe what will merge."""
    await db.changes.update_one({"_id": change_id}, {"$set": {"approvals": []}})


def merge_blocked_reason(team: dict, change: dict) -> str | None:
    required = int(team.get("requiredApprovals") or 0)
    approvals = valid_approvals(change)
    if team.get("blockSelfApproval"):
        approvals = [a for a in approvals if a.get("userId") not in (change.get("authors") or [])]
    have = len(approvals)
    if have < required:
        others = " by people who did not write it" if team.get("blockSelfApproval") else ""
        return f"This team requires {required} approval(s){others} before merging; this change has {have}."
    return None
