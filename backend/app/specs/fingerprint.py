"""A fingerprint of what a change says, so a sign-off holds only for the text it was given on.

Many paths rewrite a change (an agent proposing it again, an import, an edit in the app, a
reconciliation). Rather than trust each one to clear approvals, an approval and a plan
remember the fingerprint of the text they were given for. When the text no longer matches,
they no longer count.
"""

from __future__ import annotations

import hashlib
import json


def spec_hash(change: dict, tasks: list[str] | None = None, answers: list[dict] | None = None) -> str:
    """`tasks` and `answers` are added for a build, because the building agent reads them too."""
    body = {
        "title": change.get("title") or change.get("name"),
        "summary": change.get("summary") or "",
        "design": change.get("design") or "",
        "nonGoals": change.get("nonGoals") or [],
        "deltas": [
            [d.get("key"), d.get("delta"), d.get("title"), d.get("statement") or "", d.get("criteria") or [], d.get("nonGoals") or []]
            for d in change.get("deltas") or []
        ],
        "tasks": tasks or [],
        "answers": sorted([str(a.get("question")), str(a.get("answer"))] for a in answers or []),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def valid_approvals(change: dict) -> list[dict]:
    """The approvals given on the text the change has now. A finished change keeps its record."""
    approvals = change.get("approvals") or []
    if change.get("status") in ("merged", "archived"):
        return approvals
    now = spec_hash(change)
    return [a for a in approvals if a.get("specHash") == now]
