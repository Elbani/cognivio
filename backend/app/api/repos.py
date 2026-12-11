"""Per-team repo connection (read-only PAT) → server-side coverage & drift.

Connecting a repo lets the platform answer "which parts of the codebase have no docs?"
and run drift detection server-side (so the zero-setup Remote MCP users get it too,
the local check_drift needs the user's filesystem). The token is stored to call the host
API and is never returned by any endpoint.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from bson import ObjectId
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import Db, TeamCtx, ensure_role
from app.core.security import decrypt_secret, encrypt_secret
from app.models.enums import Role
from app.repo_providers import (
    RepoError,
    compute_coverage,
    last_commit_dates,
    list_tree,
    merged_review_threads,
    referenced_files,
    verify_and_default_branch,
    web_file_url,
)

from app.core.freshness import REASON_CODE_CHANGED, REVIEW_NEEDED
from app.core.review_feedback import STATE_NEW

logger = logging.getLogger(__name__)

# Tests call sync_team_drift directly with a faked Git host; they must not start
# background tasks that reach for the network.
BACKGROUND_SYNC = os.environ.get("TESTING") != "1"

router = APIRouter(prefix="/api", tags=["repos"])


class RepoConnect(BaseModel):
    provider: str = Field(pattern="^(github|gitlab)$")
    projectPath: str = Field(min_length=1, max_length=200)  # "owner/repo" or "group/project"
    token: str = Field(min_length=1, max_length=400)
    baseUrl: str | None = None  # self-hosted GitLab/GHE; default to the public host
    defaultBranch: str | None = None  # auto-detected if omitted


def _status(repo: dict | None) -> dict:
    if repo is None:
        return {"connected": False}
    return {
        "connected": True,
        "provider": repo["provider"],
        "projectPath": repo["projectPath"],
        "baseUrl": repo.get("baseUrl"),
        "defaultBranch": repo.get("defaultBranch"),
        "connectedAt": repo.get("createdAt"),
        "updatedAt": repo.get("updatedAt"),
        # When the docs were last compared with the repo, and the error if that failed.
        "driftSyncedAt": repo.get("driftSyncedAt"),
        "driftSyncError": repo.get("driftSyncError"),
        # The same for review comments on merged pull requests.
        "reviewSyncedAt": repo.get("reviewSyncedAt"),
        "reviewSyncError": repo.get("reviewSyncError"),
    }


def _cfg(repo: dict) -> dict:
    return {
        "provider": repo["provider"],
        "projectPath": repo["projectPath"],
        "baseUrl": repo.get("baseUrl"),
        "defaultBranch": repo.get("defaultBranch"),
        "token": decrypt_secret(repo["token"]),
    }


# Names the spec layer (app/specs) uses. A project has one repo here, so the list has
# at most one row.
repo_cfg = _cfg


async def team_repos(db, team_id: str) -> list[dict]:
    return [r async for r in db.repos.find({"teamId": team_id}).sort("projectPath", 1)]


async def _validate_base_url(base_url: str) -> str:
    """Reject a self-hosted `baseUrl` that points at a private/internal address (SSRF):
    the server fetches this URL with the user's token, so it must not be coaxed into
    hitting cloud metadata endpoints (169.254.169.254), localhost, or RFC1918 hosts.
    Resolves the host and blocks any non-public address."""
    parsed = urlparse(base_url)
    if parsed.scheme != "https":
        raise HTTPException(status_code=400, detail="baseUrl must use https.")
    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=400, detail="baseUrl is missing a host.")
    try:
        # getaddrinfo is blocking, run it off the event loop so a slow DNS lookup on this
        # admin-only call can't stall the worker.
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, parsed.port or 443, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as e:
        raise HTTPException(status_code=400, detail="baseUrl host does not resolve.") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        # is_global is False for private, loopback, link-local, shared (100.64/10),
        # reserved and unspecified ranges alike.
        if not ip.is_global or ip.is_multicast:
            raise HTTPException(
                status_code=400, detail="baseUrl resolves to a disallowed internal address."
            )
    return base_url.rstrip("/")


async def ensure_public_url(url: str) -> None:
    """Refuse a URL the server would later call if it points inside the network. Used for
    every address a customer can store: repo hosts, webhooks, self-hosted Git servers."""
    await _validate_base_url(url)


@router.get("/teams/{team_id}/repo")
async def get_repo(ctx: TeamCtx, db: Db) -> dict:
    repo = await db.repos.find_one({"teamId": ctx.team_id})
    return _status(repo)


@router.put("/teams/{team_id}/repo")
async def connect_repo(payload: RepoConnect, ctx: TeamCtx, db: Db) -> dict:
    ensure_role(ctx.role, Role.admin)
    cfg = {
        "provider": payload.provider,
        "projectPath": payload.projectPath.strip().strip("/"),
        "baseUrl": await _validate_base_url(payload.baseUrl) if payload.baseUrl else None,
        "defaultBranch": payload.defaultBranch,
        "token": payload.token,
    }
    try:
        branch = cfg["defaultBranch"] or await verify_and_default_branch(cfg)
    except RepoError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    now = datetime.now(timezone.utc)
    existing = await db.repos.find_one({"teamId": ctx.team_id})
    doc = {
        "teamId": ctx.team_id,
        "orgId": ctx.org_id,
        "provider": cfg["provider"],
        "projectPath": cfg["projectPath"],
        "baseUrl": cfg["baseUrl"],
        "defaultBranch": branch,
        "token": encrypt_secret(payload.token),  # encrypted at rest; decrypted in _cfg
        "connectedBy": ctx.user_id,
        "updatedAt": now,
    }
    if existing:
        await db.repos.update_one({"_id": existing["_id"]}, {"$set": doc})
        doc = {**existing, **doc}
    else:
        doc["_id"] = str(ObjectId())
        doc["createdAt"] = now
        await db.repos.insert_one(doc)
    # Check the docs against the newly connected repo straight away.
    if BACKGROUND_SYNC:
        await maybe_sync_team_drift(db, ctx.team_id, timedelta(0))
    return _status(doc)


@router.delete("/teams/{team_id}/repo", status_code=204, response_model=None)
async def disconnect_repo(ctx: TeamCtx, db: Db) -> None:
    ensure_role(ctx.role, Role.admin)
    await db.repos.delete_one({"teamId": ctx.team_id})
    # Without the repo there is no code evidence, for or against. Docs go back to the age rule.
    await db.memories.update_many(
        {"teamId": ctx.team_id},
        {"$unset": {"codeCheckedAt": "", "codeCitedCount": ""}},
    )
    await db.memories.update_many(
        {"teamId": ctx.team_id, "review.reason": REASON_CODE_CHANGED}, {"$unset": {"review": ""}}
    )
    # Review comments nobody has looked at yet go with the repo. Settled ones stay: they
    # are the record of where a lesson came from.
    await db.review_comments.delete_many({"teamId": ctx.team_id, "state": STATE_NEW})


async def coverage_report(db, repo: dict, team_id: str) -> dict:
    """Compute documented-vs-undocumented coverage + drifted docs for a connected repo.
    Shared by the human coverage endpoint and the agent drift endpoint. Raises RepoError
    on a provider failure (callers translate to the right HTTP status)."""
    cfg = _cfg(repo)
    tree = await list_tree(cfg)
    files = list(tree)
    fileset = set(files)

    # gather active docs (content + verification time + which files each cites)
    docs = [
        d async for d in db.memories.find(
            {"teamId": team_id, "deletedAt": None},
            {"title": 1, "content": 1, "lastVerifiedAt": 1},
        )
    ]
    referenced = referenced_files((d.get("content", "") for d in docs), fileset)
    coverage = compute_coverage(files, referenced)

    # drift: for the files docs actually cite, fetch last-commit dates and compare
    commit_dates = await last_commit_dates(cfg, sorted(referenced)) if referenced else {}
    drifted: list[dict] = []
    for d in docs:
        cited = referenced_files([d.get("content", "")], fileset)

        verified = d.get("lastVerifiedAt")
        if verified is None:
            continue
        if verified.tzinfo is None:
            verified = verified.replace(tzinfo=timezone.utc)
        changed = []
        for path in cited:
            cd = commit_dates.get(path)
            if cd and cd > verified:
                changed.append({"file": path, "url": web_file_url(cfg, path), "changedAt": cd.isoformat()})
        if changed:
            drifted.append({"id": d["_id"], "title": d["title"], "changedFiles": changed})

    return {
        **coverage,
        "provider": repo["provider"],
        "projectPath": repo["projectPath"],
        "defaultBranch": repo.get("defaultBranch"),
        "drifted": drifted,
    }


# --- Drift sync: turn the drift check into stored state on each doc ---

# How many cited files one sync asks the Git host about. Docs whose cited files were
# not all dated get no "current" evidence, so the cap can only make the result weaker,
# never wrong.
DRIFT_SYNC_FILE_CAP = 300
# A project is synced at most this often when agent activity triggers it.
DRIFT_SYNC_MIN_INTERVAL = timedelta(minutes=30)
# The background sweep visits every connected project this often.
DRIFT_SWEEP_INTERVAL = timedelta(hours=6)
MAX_CHANGED_FILES_STORED = 10


async def sync_team_drift(db, repo: dict, team_id: str) -> dict:
    """Compare every doc's cited files with the repo and store the verdict on the doc:
    `review` when a cited file changed after the doc was verified, `codeCheckedAt` and
    `codeCitedCount` when all of them are unchanged. See app.core.freshness for how the
    fields are read. Raises RepoError when the Git host cannot be reached; nothing is
    written in that case, so a host outage never clears a flag."""
    cfg = _cfg(repo)
    fileset = set(await list_tree(cfg))
    docs = [
        d async for d in db.memories.find(
            {"teamId": team_id, "deletedAt": None},
            {"content": 1, "lastVerifiedAt": 1, "review": 1},
        )
    ]
    cited_by_doc = {d["_id"]: referenced_files([d.get("content", "")], fileset) for d in docs}
    all_cited = sorted(set().union(*cited_by_doc.values())) if cited_by_doc else []
    commit_dates = await last_commit_dates(cfg, all_cited, cap=DRIFT_SYNC_FILE_CAP) if all_cited else {}

    now = datetime.now(timezone.utc)
    flagged = cleared = current = 0
    for d in docs:
        cited = cited_by_doc[d["_id"]]
        review = d.get("review") or {}
        was_code_flag = review.get("state") == REVIEW_NEEDED and review.get("reason") == REASON_CODE_CHANGED
        verified = d.get("lastVerifiedAt")
        if verified is not None and verified.tzinfo is None:
            verified = verified.replace(tzinfo=timezone.utc)

        changed = []
        for path in sorted(cited):
            cd = commit_dates.get(path)
            if cd and (verified is None or cd > verified):
                changed.append({"file": path, "url": web_file_url(cfg, path), "changedAt": cd.isoformat()})

        if changed:
            changed.sort(key=lambda c: c["changedAt"], reverse=True)
            await db.memories.update_one(
                {"_id": d["_id"]},
                {
                    "$set": {
                        "review": {
                            "state": REVIEW_NEEDED,
                            "reason": REASON_CODE_CHANGED,
                            "changedFiles": changed[:MAX_CHANGED_FILES_STORED],
                            "changedCount": len(changed),
                            "flaggedAt": review.get("flaggedAt") if was_code_flag else now,
                        }
                    },
                    "$unset": {"codeCheckedAt": "", "codeCitedCount": ""},
                },
            )
            flagged += 1
            continue

        update: dict = {}
        if was_code_flag:
            update["$unset"] = {"review": ""}
            cleared += 1
        # Evidence only when every cited file was dated, and none is newer than the doc.
        if cited and all(path in commit_dates for path in cited):
            update["$set"] = {"codeCheckedAt": now, "codeCitedCount": len(cited)}
            current += 1
        else:
            update.setdefault("$unset", {}).update({"codeCheckedAt": "", "codeCitedCount": ""})
        await db.memories.update_one({"_id": d["_id"]}, update)

    await db.repos.update_one({"_id": repo["_id"]}, {"$set": {"driftSyncedAt": now, "driftSyncError": None}})
    return {"docs": len(docs), "needsReview": flagged, "cleared": cleared, "current": current}


# --- Review comments: queue what reviewers said on merged pull requests ---

# The first sync of a project looks this far back.
REVIEW_LOOKBACK = timedelta(days=30)


async def sync_review_comments(db, repo: dict, team_id: str) -> dict:
    """Read the review comments of pull requests merged since the last sync and queue
    the new ones as candidate lessons (state "new"). A comment already in the queue is
    left as it is, so a settled one never comes back. Raises RepoError when the Git host
    cannot be read; the cursor does not move in that case."""
    now = datetime.now(timezone.utc)
    since = repo.get("reviewSyncedThrough") or now - REVIEW_LOOKBACK
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    threads, through = await merged_review_threads(_cfg(repo), since)
    added = 0
    for t in threads:
        result = await db.review_comments.update_one(
            {"teamId": team_id, "externalId": t["externalId"]},
            {
                "$setOnInsert": {
                    "_id": str(ObjectId()),
                    "orgId": repo["orgId"],
                    "provider": repo["provider"],
                    "state": STATE_NEW,
                    "memoryId": None,
                    "fetchedAt": now,
                    **t,
                }
            },
            upsert=True,
        )
        added += 1 if result.upserted_id is not None else 0
    await db.repos.update_one(
        {"_id": repo["_id"]},
        {"$set": {"reviewSyncedAt": now, "reviewSyncedThrough": through, "reviewSyncError": None}},
    )
    return {"threads": len(threads), "added": added}


async def _sync_quietly(db, repo: dict, team_id: str) -> None:
    try:
        await sync_team_drift(db, repo, team_id)
    except RepoError as e:
        await db.repos.update_one({"_id": repo["_id"]}, {"$set": {"driftSyncError": str(e)[:300]}})
    except Exception:  # noqa: BLE001 - a background check must never take the app down
        logger.exception("Drift sync failed for team %s", team_id)
    # A change whose pull request was merged (app/specs/merges.py).
    from app.specs.merges import maybe_check_merges

    try:
        await maybe_check_merges(db, team_id)
    except Exception:  # noqa: BLE001
        logger.exception("Merge check failed for team %s", team_id)
    # Review comments are read only for a project that asked for it (`reviewLessons`).
    if not await db.teams.count_documents({"_id": team_id, "reviewLessons": True}, limit=1):
        return
    try:
        await sync_review_comments(db, repo, team_id)
    except RepoError as e:
        await db.repos.update_one({"_id": repo["_id"]}, {"$set": {"reviewSyncError": str(e)[:300]}})
    except Exception:  # noqa: BLE001
        logger.exception("Review comment sync failed for team %s", team_id)


_sync_tasks: set[asyncio.Task] = set()


async def maybe_sync_team_drift(db, team_id: str, min_interval: timedelta = DRIFT_SYNC_MIN_INTERVAL) -> bool:
    """Start a drift sync in the background if this project's last one is older than
    `min_interval`. Called when an agent primes context, so docs are re-checked while
    work is going on. Returns True when a sync was started. Claiming the slot is one
    atomic update, so two requests (or two app instances) do not both start one."""
    now = datetime.now(timezone.utc)
    repo = await db.repos.find_one_and_update(
        {
            "teamId": team_id,
            "$or": [
                {"driftSyncClaimedAt": None},
                {"driftSyncClaimedAt": {"$exists": False}},
                {"driftSyncClaimedAt": {"$lt": now - min_interval}},
            ],
        },
        {"$set": {"driftSyncClaimedAt": now}},
    )
    if repo is None:
        return False
    task = asyncio.create_task(_sync_quietly(db, repo, team_id))
    _sync_tasks.add(task)
    task.add_done_callback(_sync_tasks.discard)
    return True


async def drift_sweep_loop(db) -> None:
    """Background loop started with the app: re-check every connected project now and
    then, so docs are flagged even when no agent is active in the project."""
    await asyncio.sleep(60)  # let startup settle first
    while True:
        try:
            team_ids = [r["teamId"] async for r in db.repos.find({}, {"teamId": 1})]
            for team_id in team_ids:
                if await maybe_sync_team_drift(db, team_id, DRIFT_SWEEP_INTERVAL):
                    await asyncio.sleep(5)  # spread the Git host calls out
        except Exception:  # noqa: BLE001
            logger.exception("Drift sweep failed")
        await asyncio.sleep(DRIFT_SWEEP_INTERVAL.total_seconds() / 4)


@router.post("/teams/{team_id}/repo/drift-sync")
async def run_drift_sync(ctx: TeamCtx, db: Db) -> dict:
    """Run the drift check now and store the result on the docs. The workspace calls it
    from the "Check now" button; it otherwise runs by itself."""
    ensure_role(ctx.role, Role.editor)
    repo = await db.repos.find_one({"teamId": ctx.team_id})
    if repo is None:
        raise HTTPException(status_code=404, detail="No repo connected for this project")
    try:
        return await sync_team_drift(db, repo, ctx.team_id)
    except RepoError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.get("/teams/{team_id}/repo/coverage")
async def repo_coverage(ctx: TeamCtx, db: Db) -> dict:
    """Documented-vs-undocumented files (per directory) + docs that have drifted (a doc
    references a file whose last commit is newer than the doc's last verification)."""
    repo = await db.repos.find_one({"teamId": ctx.team_id})
    if repo is None:
        raise HTTPException(status_code=404, detail="No repo connected for this team")
    try:
        report = await coverage_report(db, repo, ctx.team_id)
    except RepoError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    report["note"] = (
        "documentedCount = repo files a doc cites by exact path. Low coverage isn't bad "
        "per se, use the per-directory breakdown to spot areas agents work in but nobody "
        "has documented. Drifted docs reference code that changed after they were verified."
    )
    return report
