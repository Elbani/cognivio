"""Requirement revisions: every write snapshots the previous state, and the history view
renders a line diff between consecutive revisions so a reviewer can see exactly which
criterion changed, when, and through what (import, edit, merge, reconciliation)."""

from __future__ import annotations

import difflib
from datetime import datetime, timezone

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING

KEEP = 100  # revisions retained per requirement

_FIELDS = ("title", "statement", "criteria", "citedPaths", "citedTests", "status", "group")


async def create_indexes(db: AsyncIOMotorDatabase) -> None:
    await db.requirement_versions.create_index([("teamId", ASCENDING), ("key", ASCENDING), ("at", DESCENDING)])


def _text(r: dict) -> str:
    """The comparable text of a requirement: what a diff should be computed over."""
    lines = [f"title: {r.get('title') or ''}", f"status: {r.get('status') or ''}", f"group: {r.get('group') or ''}", "", (r.get("statement") or "").strip(), "", "criteria:"]
    lines += [f"- {c}" for c in r.get("criteria", [])]
    if r.get("citedPaths"):
        lines += ["", "files:"] + [f"- {p}" for p in r["citedPaths"]]
    if r.get("citedTests"):
        lines += ["", "tests:"] + [f"- {t}" for t in r["citedTests"]]
    return "\n".join(lines)


async def snapshot(db: AsyncIOMotorDatabase, req: dict, reason: str, actor: str | None) -> None:
    """Record `req`'s CURRENT state before it gets overwritten. `reason` names the write:
    import, edit, merge, reconcile, reopen, remove."""
    if not req or not req.get("key"):
        return
    await db.requirement_versions.insert_one({
        "_id": str(ObjectId()),
        "orgId": req.get("orgId"),
        "teamId": req["teamId"],
        "key": req["key"],
        "reason": reason,
        "actor": actor,
        "snapshot": {f: req.get(f) for f in _FIELDS},
        "supersededAt": datetime.now(timezone.utc),
        "at": req.get("updatedAt") or datetime.now(timezone.utc),
    })
    stale = db.requirement_versions.find({"teamId": req["teamId"], "key": req["key"]}, {"_id": 1}).sort("supersededAt", -1).skip(KEEP)
    ids = [v["_id"] async for v in stale]
    if ids:
        await db.requirement_versions.delete_many({"_id": {"$in": ids}})


def unified(old: dict, new: dict) -> str:
    a = _text(old).splitlines()
    b = _text(new).splitlines()
    return "\n".join(difflib.unified_diff(a, b, fromfile="before", tofile="after", lineterm="", n=2))


async def history(db: AsyncIOMotorDatabase, team_id: str, key: str, limit: int = 50) -> list[dict]:
    """Newest first. Each entry is the state that was superseded, the write that superseded
    it, and a diff to the state that followed (the next newer snapshot, or the live row)."""
    current = await db.requirements.find_one({"teamId": team_id, "key": key})
    versions = [v async for v in db.requirement_versions.find({"teamId": team_id, "key": key}).sort("supersededAt", -1).limit(limit)]
    out: list[dict] = []
    for i, v in enumerate(versions):
        newer = versions[i - 1]["snapshot"] if i > 0 else ({f: current.get(f) for f in _FIELDS} if current else {})
        out.append({
            "id": v["_id"],
            "reason": v.get("reason"),
            "actor": v.get("actor"),
            "supersededAt": v["supersededAt"],
            "snapshot": v["snapshot"],
            "diff": unified(v["snapshot"], newer),
        })
    return out
