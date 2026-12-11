"""GitLab merge request statuses: the GitLab counterpart of the GitHub check run.

A team links a GitLab project with a token that has `api` scope. On a merge request
webhook the head commit gets a pending "Spec check" status; when verdicts arrive for that
MR the status becomes success, failed, or (for unclear/uncovered only) success with a
descriptive message, since GitLab has no neutral state. The description carries the
verdict counts and the target URL opens Review in the app.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.api import repos as repos_api
from app.core.config import settings
from app.core.security import decrypt_secret

STATUS_NAME = "Spec check"


class GitLabError(Exception):
    pass


_MR_RE = re.compile(r"^(?:https?://[^/]+/)?([\w.-]+(?:/[\w.-]+)+?)(?:/-/merge_requests/|!)(\d+)/?$")


def parse_mr_ref(ref: str | None) -> tuple[str, int] | None:
    """'group/project!12' or 'https://gitlab.com/group/project/-/merge_requests/12'."""
    if not ref or "#" in ref:
        return None
    m = _MR_RE.match(ref.strip())
    if not m:
        return None
    return m.group(1), int(m.group(2))


def _api(link: dict) -> str:
    return (link.get("baseUrl") or "https://gitlab.com").rstrip("/") + "/api/v4"


def _project(link: dict) -> str:
    return quote(link["projectPath"], safe="")


async def gitlab_request(method: str, url: str, token: str, json: dict | None = None) -> dict | list | None:
    try:
        # Checked on every call: the name may resolve elsewhere than when it was saved.
        await repos_api.ensure_public_url(url)
    except HTTPException as e:
        raise GitLabError(str(e.detail)) from e
    async with httpx.AsyncClient(timeout=30.0) as c:
        try:
            r = await c.request(method, url, headers={"PRIVATE-TOKEN": token}, json=json)
        except httpx.HTTPError as e:
            raise GitLabError(f"Could not reach GitLab: {e}") from e
    if r.status_code >= 400:
        raise GitLabError(f"GitLab {r.status_code} on {method} {url}: {r.text[:300]}")
    if r.status_code == 204:
        return None
    return r.json()


async def team_links(db: AsyncIOMotorDatabase, team_id: str) -> list[dict]:
    return [l async for l in db.gitlab_links.find({"teamId": team_id})]


async def link_for(db: AsyncIOMotorDatabase, team_id: str, project_path: str) -> dict | None:
    return await db.gitlab_links.find_one({"teamId": team_id, "projectPath": project_path.lower()})


async def links_for_project(db: AsyncIOMotorDatabase, project_path: str) -> list[dict]:
    """Every link to a project path. Several teams (or two GitLab hosts) can use the same
    path, so the webhook's secret decides which link an event belongs to."""
    return [l async for l in db.gitlab_links.find({"projectPath": project_path.lower()})]


async def mr_head_sha(link: dict, iid: int) -> str | None:
    data = await gitlab_request("GET", f"{_api(link)}/projects/{_project(link)}/merge_requests/{iid}", decrypt_secret(link["token"]))
    return (data or {}).get("sha") if isinstance(data, dict) else None


def _state(counts: dict, uncovered: int) -> tuple[str, str]:
    if counts.get("contradicted", 0) > 0:
        return "failed", "contradicted"
    if counts.get("unclear", 0) > 0 or uncovered > 0:
        return "success", "needs attention"
    return "success", "satisfied"


def describe(counts: dict, uncovered: int) -> str:
    parts = [f"{v} {k}" for k, v in sorted(counts.items())]
    if uncovered:
        parts.append(f"{uncovered} uncovered")
    return ", ".join(parts) if parts else "no requirements matched"


async def set_status(link: dict, sha: str, state: str, description: str) -> dict:
    target = settings.public_url.rstrip("/") + "/app?view=review" if settings.public_url else None
    body = {"state": state, "name": link.get("statusName") or STATUS_NAME, "description": description[:255]}
    if target:
        body["target_url"] = target
    data = await gitlab_request("POST", f"{_api(link)}/projects/{_project(link)}/statuses/{sha}", decrypt_secret(link["token"]), json=body)
    return data if isinstance(data, dict) else {}


async def pending(db: AsyncIOMotorDatabase, link: dict, iid: int, sha: str) -> None:
    await set_status(link, sha, "pending", "Awaiting spec verification")
    await db.pr_checks.update_one(
        {"teamId": link["teamId"], "repo": f"gitlab:{link['projectPath']}", "prNumber": iid},
        {"$set": {"headSha": sha, "status": "pending", "updatedAt": datetime.now(timezone.utc)}, "$setOnInsert": {"orgId": link["orgId"], "createdAt": datetime.now(timezone.utc), "checkRunId": None}},
        upsert=True,
    )


async def complete(db: AsyncIOMotorDatabase, link: dict, iid: int, evidence: list[dict], uncovered: list[dict]) -> dict:
    row = await db.pr_checks.find_one({"teamId": link["teamId"], "repo": f"gitlab:{link['projectPath']}", "prNumber": iid})
    sha = (row or {}).get("headSha") or await mr_head_sha(link, iid)
    if not sha:
        raise GitLabError("Could not determine the merge request head commit")
    counts: dict[str, int] = {}
    for e in evidence:
        counts[e["verdict"]] = counts.get(e["verdict"], 0) + 1
    state, label = _state(counts, len(uncovered))
    description = f"{label}: {describe(counts, len(uncovered))}"
    await set_status(link, sha, state, description)
    await db.pr_checks.update_one(
        {"teamId": link["teamId"], "repo": f"gitlab:{link['projectPath']}", "prNumber": iid},
        {"$set": {"headSha": sha, "status": "completed", "conclusion": state if state == "failed" else label, "counts": counts, "updatedAt": datetime.now(timezone.utc)},
         "$setOnInsert": {"orgId": link["orgId"], "createdAt": datetime.now(timezone.utc), "checkRunId": None}},
        upsert=True,
    )
    return {"state": state, "description": description, "sha": sha}
