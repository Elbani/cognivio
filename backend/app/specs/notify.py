"""Team notifications: Slack incoming webhook and email, per event.

Team setting `notifications`: {"slackWebhookUrl": str|None, "emailTo": [str], "events": [str]}.
Email goes only to members of the organization, and all text in it is escaped.
Events: see EVENTS. Everything here is
best-effort and scheduled off the request path; a failure is logged, never raised.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from html import escape
from urllib.parse import quote

import httpx
from bson import ObjectId
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.api import repos as repos_api
from app.core.config import settings
from app.core.email import send_email

logger = logging.getLogger("app.notify")

# A project sends at most this many notification emails an hour.
EMAILS_PER_HOUR = 60

EVENTS = ("contradiction", "question", "build.planned", "build.review", "build.failed", "change.proposed", "change.merged")


def _url(path: str) -> str:
    base = settings.public_url.rstrip("/")
    return f"{base}{path}" if base else path


async def member_emails(db: AsyncIOMotorDatabase, org_id: str) -> set[str]:
    """Verified addresses of the organization's members: the only ones notified. Anyone can
    sign up and set up notifications, so a free choice of address would let a stranger send
    mail of their own wording from this server."""
    ids = []
    for uid in await db.memberships.distinct("userId", {"orgId": org_id}):
        if ObjectId.is_valid(uid):
            ids.append(ObjectId(uid))
    return {u["email"].lower() async for u in db.users.find({"_id": {"$in": ids}, "emailVerified": True}, {"email": 1})}


def _line(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _slack(text: str) -> str:
    """Slack's own escaping: without it, text can forge links and mention everyone."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def _email_slot(db: AsyncIOMotorDatabase, team_id: str) -> bool:
    """Whether this project may send one more notification email this hour."""
    hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    await db.teams.update_one({"_id": team_id, "notifyHour": {"$ne": hour}}, {"$set": {"notifyHour": hour, "notifyCount": 0}})
    r = await db.teams.update_one(
        {"_id": team_id, "notifyCount": {"$lt": EMAILS_PER_HOUR}}, {"$inc": {"notifyCount": 1}}
    )
    return r.modified_count == 1


async def notify(db: AsyncIOMotorDatabase, team_id: str, event: str, title: str, text: str, path: str) -> dict:
    team = await db.teams.find_one({"_id": team_id}, {"name": 1, "orgId": 1, "notifications": 1, "specEnabled": 1})
    cfg = (team or {}).get("notifications") or {}
    if not (team or {}).get("specEnabled") or event not in (cfg.get("events") or []):
        return {"sent": False, "reason": "event not enabled"}
    title, text, link = _line(title, 150), _line(text, 1500), _url(path)
    sent: dict = {"slack": False, "email": 0}
    if cfg.get("slackWebhookUrl"):
        stitle, stext = _slack(title), _slack(text)
        payload = {
            "text": f"*{stitle}*\n{stext}\n<{link}|Open in Cognivio>",
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*{stitle}*\n{stext}"}},
                {"type": "context", "elements": [{"type": "mrkdwn", "text": f"{_slack((team or {}).get('name', 'team'))} · <{link}|Open in Cognivio>"}]},
            ],
        }
        try:
            # Checked again here: the name may resolve elsewhere than when it was saved.
            await repos_api.ensure_public_url(cfg["slackWebhookUrl"])
            async with httpx.AsyncClient(timeout=10.0) as c:
                r = await c.post(cfg["slackWebhookUrl"], json=payload)
            sent["slack"] = r.status_code < 300
        except (httpx.HTTPError, HTTPException) as e:
            logger.warning("slack notification failed: %s", e)
    members = await member_emails(db, team["orgId"]) if cfg.get("emailTo") else set()
    for to in [a for a in (cfg.get("emailTo") or [])[:20] if a.lower() in members]:
        if not await _email_slot(db, team_id):
            logger.warning("notification emails for project %s stopped: hourly limit reached", team_id)
            break
        html = f"<p><b>{escape(title)}</b></p><p>{escape(text)}</p><p><a href=\"{escape(link, quote=True)}\">Open in Cognivio</a></p>"
        if await send_email(to, f"[Cognivio] {title}", html):
            sent["email"] += 1
    return {"sent": True, **sent}


# Convenience wrappers so call sites read as what happened, not how it is sent.


async def contradiction(db: AsyncIOMotorDatabase, team_id: str, requirement_key: str, pr: str | None, criterion: str | None) -> dict:
    return await notify(
        db, team_id, "contradiction",
        f"Contradiction on {requirement_key}",
        f"{pr or 'A verification'} broke a criterion: {criterion or '(see evidence)'}. A reviewer must decide whether the code or the spec is right.",
        "/app?view=review",
    )


async def questions(db: AsyncIOMotorDatabase, team_id: str, change_name: str | None, texts: list[str]) -> dict:
    """One message for all the questions asked in one go."""
    many = len(texts) > 1
    return await notify(
        db, team_id, "question",
        f"{len(texts)} new questions" + (f" on {change_name}" if change_name else "") if many
        else "New question" + (f" on {change_name}" if change_name else ""),
        " / ".join(texts),
        f"/app?view=spec&tab=changes&change={quote(change_name)}" if change_name else "/app?view=review",
    )


async def build(db: AsyncIOMotorDatabase, team_id: str, change_name: str, title: str, state: str, phase: str, problems: int = 0) -> dict:
    """A build reached a point where a person is needed. What the runner reported is left
    out: it can quote code or a log, and this goes to a chat channel."""
    what = {"plan": "plan", "build": "build", "verify": "check"}.get(phase, "build")
    head, text = {
        "planned": (f"Plan ready: {title}", "A developer can read the plan and start the build."),
        "review": (f"Ready for review: {title}", "The build is done and waits for a developer to review it."
                   + (f" The check found {problems} contradiction(s) with the spec." if problems else "")),
        "failed": (f"The {what} failed: {title}", "Open the change to read what the runner reported."),
    }[state]
    return await notify(db, team_id, f"build.{state}", head, text, f"/app?view=spec&tab=changes&change={quote(change_name)}")


async def merge_waiting(db: AsyncIOMotorDatabase, team_id: str, change_name: str, title: str, reason: str) -> dict:
    return await notify(
        db, team_id, "change.merged", f"Pull request merged, change still open: {title}", reason,
        f"/app?view=spec&tab=changes&change={quote(change_name)}",
    )


async def change_status(db: AsyncIOMotorDatabase, team_id: str, change_name: str, title: str, status: str) -> dict:
    event = "change.merged" if status == "merged" else "change.proposed"
    return await notify(
        db, team_id, event,
        f"Change {status}: {title}",
        f"{change_name} is now {status}.",
        f"/app?view=spec&tab=changes&change={quote(change_name)}",
    )
