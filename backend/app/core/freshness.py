"""When is a doc stale? One place for the rule, so the workspace, Insights, the Projects
page and the agent API agree.

A doc needs review when there is evidence against it: the drift check found that a file
it cites changed after the doc was last verified (`review.state == "needed"`).

A doc is current when there is evidence for it: the drift check ran recently, the doc
cites repo files, and none of them changed since it was verified. That has no time limit.

Only a doc with no evidence either way (no connected repo, or no cited files) falls back
to age, and then at a long limit, because age alone says little.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

# Age limit for docs without code evidence.
AGE_STALE_DAYS = 180
# How long a clean drift check counts as evidence. The sweep runs far more often than
# this; the window only matters when a repo is disconnected or unreachable.
EVIDENCE_DAYS = 14

REVIEW_NEEDED = "needed"
REASON_CODE_CHANGED = "code_changed"


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def has_code_evidence(mem: dict, now: datetime) -> bool:
    checked = _aware(mem.get("codeCheckedAt"))
    return bool(
        mem.get("codeCitedCount", 0) > 0
        and checked is not None
        and checked >= now - timedelta(days=EVIDENCE_DAYS)
    )


def freshness_of(mem: dict, now: datetime | None = None) -> dict:
    """`state` is "needs_review", "current" or "aging". `stale` is True for the two
    states a person or an agent should act on."""
    now = now or datetime.now(timezone.utc)
    review = mem.get("review") or {}
    if review.get("state") == REVIEW_NEEDED:
        return {
            "state": "needs_review",
            "stale": True,
            "reason": review.get("reason") or REASON_CODE_CHANGED,
            "changedFiles": review.get("changedFiles") or [],
            "evidence": "code",
        }
    if has_code_evidence(mem, now):
        return {"state": "current", "stale": False, "reason": None, "changedFiles": [], "evidence": "code"}
    verified = _aware(mem.get("lastVerifiedAt"))
    aged = verified is None or verified < now - timedelta(days=AGE_STALE_DAYS)
    return {
        "state": "aging" if aged else "current",
        "stale": aged,
        "reason": "age" if aged else None,
        "changedFiles": [],
        "evidence": "age",
    }


def stale_filter(now: datetime | None = None) -> dict:
    """The same rule as a Mongo filter, for counting."""
    now = now or datetime.now(timezone.utc)
    evidence = {
        "codeCitedCount": {"$gt": 0},
        "codeCheckedAt": {"$gte": now - timedelta(days=EVIDENCE_DAYS)},
    }
    aged = {"$or": [{"lastVerifiedAt": None}, {"lastVerifiedAt": {"$lt": now - timedelta(days=AGE_STALE_DAYS)}}]}
    return {"$or": [{"review.state": REVIEW_NEEDED}, {"$and": [{"$nor": [evidence]}, aged]}]}
