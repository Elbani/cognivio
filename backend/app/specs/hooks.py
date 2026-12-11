"""What happens after a verification or a change-status update, beyond storing it:
complete the GitHub check run for the PR, and notify the team's tracker webhook.

Both are best-effort and run after the response is sent. A failure is logged and
recorded on the pr_checks row; it never fails the API call that recorded the evidence.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.api import repos as repos_api
from app.core.security import decrypt_secret
from app.specs import github_app, gitlab_app
from app.specs.workflow import list_reconciliations

logger = logging.getLogger("app.spec_hooks")


def schedule(coro) -> None:
    """Fire-and-forget on the running loop, with the exception logged instead of lost."""
    task = asyncio.get_running_loop().create_task(coro)

    def _done(t: asyncio.Task) -> None:
        if not t.cancelled() and t.exception():
            logger.warning("spec hook failed: %s", t.exception())

    task.add_done_callback(_done)


async def after_verification(db: AsyncIOMotorDatabase, org_id: str, team_id: str, ref: dict, result: dict) -> dict:
    """Complete the PR/MR status for the ref if the team has a matching GitHub or GitLab
    link. The status shows every verdict recorded for that PR, not only this call's batch."""
    pr_ref = ref.get("pr")
    gh = github_app.parse_pr_ref(pr_ref)
    gl = gitlab_app.parse_mr_ref(pr_ref) if gh is None else None
    if gh is None and gl is None:
        return {"githubCheck": None}
    evidence = [e async for e in db.evidence.find({"teamId": team_id, "ref.pr": pr_ref}).sort("at", 1)]
    latest: dict[str, dict] = {}
    for e in evidence:
        latest[e["requirementKey"]] = e
    recons = [r for r in await list_reconciliations(db, team_id, "open") if (r.get("ref") or {}).get("pr") == pr_ref]
    uncovered = result.get("uncovered", [])

    if gh is not None:
        repo, number = gh
        if not github_app.app_configured():
            return {"githubCheck": None}
        link = await db.github_links.find_one({"teamId": team_id, "repoFullName": repo.lower()})
        if link is None:
            return {"githubCheck": None}
        try:
            check = await github_app.complete_check(db, link, repo, number, list(latest.values()), uncovered, recons)
            await notify_tracker(db, team_id, "verification", {"pr": pr_ref, "counts": result.get("counts"), "conclusion": check["conclusion"]})
            return {"githubCheck": check}
        except github_app.GitHubError as e:
            logger.warning("check run for %s failed: %s", pr_ref, e)
            await db.pr_checks.update_one({"teamId": team_id, "repo": repo.lower(), "prNumber": number},
                                          {"$set": {"lastError": str(e), "updatedAt": datetime.now(timezone.utc)}}, upsert=False)
            return {"githubCheck": {"error": str(e)}}

    project, iid = gl  # type: ignore[misc]
    link = await gitlab_app.link_for(db, team_id, project)
    if link is None:
        return {"gitlabStatus": None}
    try:
        status = await gitlab_app.complete(db, link, iid, list(latest.values()), uncovered)
        await notify_tracker(db, team_id, "verification", {"pr": pr_ref, "counts": result.get("counts"), "conclusion": status["state"]})
        return {"gitlabStatus": status}
    except gitlab_app.GitLabError as e:
        logger.warning("gitlab status for %s failed: %s", pr_ref, e)
        return {"gitlabStatus": {"error": str(e)}}


async def notify_tracker(db: AsyncIOMotorDatabase, team_id: str, event: str, payload: dict) -> None:
    """POST a signed JSON event to the team's tracker webhook (Linear, Jira automation,
    Zapier, anything that accepts a webhook). Silent when none is configured."""
    team = await db.teams.find_one({"_id": team_id}, {"tracker": 1, "name": 1})
    cfg = (team or {}).get("tracker") or {}
    url = cfg.get("webhookUrl")
    if not url:
        return
    body = json.dumps({"event": event, "teamId": team_id, "team": (team or {}).get("name"), "at": datetime.now(timezone.utc).isoformat(), **payload}, default=str).encode()
    headers = {"Content-Type": "application/json", "X-Cognivio-Event": event}
    if cfg.get("secret"):
        sig = hmac.new(decrypt_secret(cfg["secret"]).encode(), body, hashlib.sha256).hexdigest()
        headers["X-Cognivio-Signature"] = f"sha256={sig}"
    try:
        # Checked again here: the name may resolve elsewhere than when it was saved.
        await repos_api.ensure_public_url(url)
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(url, content=body, headers=headers)
        if r.status_code >= 400:
            logger.warning("tracker webhook %s returned %s", url, r.status_code)
    except (httpx.HTTPError, HTTPException) as e:
        logger.warning("tracker webhook %s failed: %s", url, e)
