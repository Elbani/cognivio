"""Team notifications: Slack incoming webhook and email, per event.

Team setting `notifications`: {"slackWebhookUrl": str|None, "emailTo": [str], "events": [str]}.
Events: contradiction, question, change.proposed, change.merged. Everything here is
best-effort and scheduled off the request path; a failure is logged, never raised.
"""

from __future__ import annotations

import logging

import httpx
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import settings
from app.core.email import send_email

logger = logging.getLogger("app.notify")

EVENTS = ("contradiction", "question", "change.proposed", "change.merged")


def _url(path: str) -> str:
    base = settings.public_url.rstrip("/")
    return f"{base}{path}" if base else path


async def notify(db: AsyncIOMotorDatabase, team_id: str, event: str, title: str, text: str, path: str) -> dict:
    team = await db.teams.find_one({"_id": team_id}, {"name": 1, "notifications": 1})
    cfg = (team or {}).get("notifications") or {}
    if event not in (cfg.get("events") or []):
        return {"sent": False, "reason": "event not enabled"}
    link = _url(path)
    sent: dict = {"slack": False, "email": 0}
    if cfg.get("slackWebhookUrl"):
        payload = {
            "text": f"*{title}*\n{text}\n<{link}|Open in Cognivio>",
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*\n{text}"}},
                {"type": "context", "elements": [{"type": "mrkdwn", "text": f"{(team or {}).get('name', 'team')} · <{link}|Open in Cognivio>"}]},
            ],
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as c:
                r = await c.post(cfg["slackWebhookUrl"], json=payload)
            sent["slack"] = r.status_code < 300
        except httpx.HTTPError as e:
            logger.warning("slack notification failed: %s", e)
    for to in (cfg.get("emailTo") or [])[:20]:
        html = f"<p><b>{title}</b></p><p>{text}</p><p><a href=\"{link}\">Open in Cognivio</a></p>"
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


async def question(db: AsyncIOMotorDatabase, team_id: str, change_name: str | None, text: str) -> dict:
    return await notify(
        db, team_id, "question",
        f"New question{f' on {change_name}' if change_name else ''}",
        text,
        f"/app?view=spec&tab=changes&change={change_name}" if change_name else "/app?view=review",
    )


async def change_status(db: AsyncIOMotorDatabase, team_id: str, change_name: str, title: str, status: str) -> dict:
    event = "change.merged" if status == "merged" else "change.proposed"
    return await notify(
        db, team_id, event,
        f"Change {status}: {title}",
        f"{change_name} is now {status}.",
        f"/app?view=spec&tab=changes&change={change_name}",
    )
