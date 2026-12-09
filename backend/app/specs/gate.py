"""Spec driven development is a per-project switch, off by default.

A project that has not turned it on sees none of it: no Spec screens, no spec tools in
the agent's tool list, nothing added to prime_context. The switch is `specEnabled` on the
project (stored as a team), set by a project admin in Settings.

These dependencies make the API say the same thing as the screens: a spec route called for
a project with the switch off is refused with a message that says where to turn it on.
"""

from __future__ import annotations

from fastapi import HTTPException

from app.api.agent import AgentCtx
from app.api.deps import Db, TeamCtx

OFF_MESSAGE = (
    "Spec driven development is off for this project. A project admin can turn it on "
    "under Settings, Spec driven development."
)


def spec_enabled(team: dict | None) -> bool:
    return bool(team and team.get("specEnabled"))


async def spec_on_human(ctx: TeamCtx) -> None:
    if not spec_enabled(ctx.team):
        raise HTTPException(status_code=409, detail=OFF_MESSAGE)


async def spec_on_agent(team_id: str, ctx: AgentCtx, db: Db) -> None:
    # A project of another organization is left for the route to answer with its usual
    # 404, so this check tells a caller nothing about projects that are not theirs.
    team = await db.teams.find_one({"_id": team_id, "orgId": ctx.org_id}, {"specEnabled": 1})
    if team is not None and not spec_enabled(team):
        raise HTTPException(status_code=409, detail=OFF_MESSAGE)


async def any_spec_project(db, ctx) -> bool:
    """Whether this key can reach a project with the switch on. Decides if the hosted MCP
    endpoint lists the spec tools at all."""
    query = {"orgId": ctx.org_id, "specEnabled": True}
    if ctx.restricted_team_id is not None:
        query["_id"] = ctx.restricted_team_id
    return await db.teams.count_documents(query, limit=1) > 0


# --- Who may do what ---
#
# Spec driven development has two kinds of people in it, and each can do damage in the
# other's field: a developer who rewrites a requirement so the code passes, a product
# owner who starts a build on a repository they do not know. So a member has a spec role
# on top of their organization role, and every action belongs to the roles that should
# be doing it.
#
#   reader      sees everything, changes nothing
#   product     owns WHAT is built: writes and edits the spec
#   developer   owns HOW it is built: plans, builds, tasks, merges
#   lead        both
#
# Organization owners and admins are always leads. Viewers are always readers. An editor
# is a reader until an admin gives them a role, so turning the feature on never hands
# someone more power than was decided.

READER, PRODUCT, DEVELOPER, LEAD = "reader", "product", "developer", "lead"
SPEC_ROLES = (READER, PRODUCT, DEVELOPER, LEAD)
ROLE_LABEL = {READER: "Reader", PRODUCT: "Product owner", DEVELOPER: "Developer", LEAD: "Lead"}

CAPABILITIES: dict[str, tuple[frozenset, str]] = {
    # capability: (roles, what it is, as the end of "Only ... can <this>")
    "write_spec": (frozenset({PRODUCT, LEAD}), "write or edit requirements and changes"),
    "decide_spec": (frozenset({PRODUCT, LEAD}), "decide that the code is right and the spec must change"),
    "build": (frozenset({DEVELOPER, LEAD}), "approve a plan, start a build or cancel one"),
    "work": (frozenset({DEVELOPER, LEAD}), "work on tasks, record verdicts, or start and merge a change"),
    "decide_code": (frozenset({DEVELOPER, LEAD}), "decide that the spec is right and the code must change, or dismiss a verdict"),
    "plan": (frozenset({PRODUCT, DEVELOPER, LEAD}), "ask an agent for a plan"),
    "discuss": (frozenset({PRODUCT, DEVELOPER, LEAD}), "ask or answer questions, approve a change, or archive one"),
}


async def spec_role(db, ctx) -> str:
    """The spec role of the person behind a TeamContext."""
    if ctx.role in ("owner", "admin"):
        return LEAD
    if ctx.role != "editor":
        return READER
    rows = [m async for m in db.memberships.find({"orgId": ctx.org_id, "userId": ctx.user_id}, {"specRole": 1, "teamId": 1})]
    # A role given for this project wins over the organization-wide one.
    rows.sort(key=lambda m: m.get("teamId") != getattr(ctx, "team_id", None))
    return next((m["specRole"] for m in rows if m.get("specRole") in SPEC_ROLES), READER)


def _who(roles: frozenset) -> str:
    names = [ROLE_LABEL[r].lower() for r in (PRODUCT, DEVELOPER) if r in roles]
    return " or ".join(f"a {n}" for n in names) + " (or a lead)"


async def require_cap(db, ctx, capability: str) -> str:
    """Refuse the action unless the caller's spec role covers it. The message names the
    caller's role and who can do it instead, so nobody has to guess why a button failed.
    Returns the caller's spec role."""
    role = await spec_role(db, ctx)
    roles, what = CAPABILITIES[capability]
    if role not in roles:
        raise HTTPException(
            status_code=403,
            detail=f"Your spec role here is {ROLE_LABEL[role]}. Only {_who(roles)} can {what}. "
                   "An organization admin sets spec roles under Spec, Setup.",
        )
    return role


async def capabilities(db, ctx) -> dict:
    role = await spec_role(db, ctx)
    return {"specRole": role, "label": ROLE_LABEL[role], "can": {cap: role in roles for cap, (roles, _) in CAPABILITIES.items()}}
