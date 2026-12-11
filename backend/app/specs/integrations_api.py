"""Integration endpoints for the spec layer: the GitHub App link and webhook, the org's
bring-your-own model key, the team's tracker webhook, and a manual server-side verify."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.deps import Db, OrgCtx, TeamCtx, ensure_role
from app.core.config import is_platform_admin
from app.core.security import encrypt_secret
from app.models.enums import Role
from app.core.security import decrypt_secret
from app.specs import github_app, gitlab_app, hooks, verifier
from app.specs.workflow import resolve_reconciliation

logger = logging.getLogger("app.spec_integrations")
from app.api import repos as repos_api

router = APIRouter(prefix="/api", tags=["spec-integrations"])


# --- GitHub App link (per team) ---


class GitHubLinkIn(BaseModel):
    installationId: int = Field(ge=1)
    repoFullName: str = Field(min_length=3, max_length=200, pattern=r"^[\w.-]+/[\w.-]+$")
    flagCap: int = Field(default=github_app.DEFAULT_FLAG_CAP, ge=1, le=50)
    autoVerify: bool = False  # run server-side verification on every PR event (needs an org model key)
    checkName: str | None = Field(default=None, max_length=60)


def _link_out(link: dict | None) -> dict:
    base = {"appConfigured": github_app.app_configured(), "appSlug": None}
    from app.core.config import settings

    if settings.github_app_slug:
        base["appSlug"] = settings.github_app_slug
        base["installUrl"] = f"https://github.com/apps/{settings.github_app_slug}/installations/new"
    if link is None:
        return {**base, "linked": False}
    return {
        **base,
        "linked": True,
        "installationId": link["installationId"],
        "repoFullName": link["repoFullName"],
        "flagCap": link.get("flagCap", github_app.DEFAULT_FLAG_CAP),
        "autoVerify": bool(link.get("autoVerify")),
        "checkName": link.get("checkName") or github_app.CHECK_NAME,
        "updatedAt": link.get("updatedAt"),
    }


@router.get("/teams/{team_id}/github")
async def get_github_links(ctx: TeamCtx, db: Db) -> dict:
    links = [l async for l in db.github_links.find({"teamId": ctx.team_id}).sort("repoFullName", 1)]
    base = _link_out(None)
    return {**base, "linked": bool(links), "links": [_link_out(l) for l in links],
            # first link kept at top level for older clients
            **({k: v for k, v in _link_out(links[0]).items() if k not in ("appConfigured", "appSlug", "installUrl")} if links else {})}


@router.put("/teams/{team_id}/github")
async def put_github_link(payload: GitHubLinkIn, ctx: TeamCtx, db: Db) -> dict:
    """Link (or update) one repository. A team may link several."""
    ensure_role(ctx.role, Role.admin)
    # The app's token reaches every installation, and nothing here proves that the caller
    # owns the one they typed. Until that is checked, only the platform's admins may link.
    if not is_platform_admin(ctx.user.get("email")):
        raise HTTPException(status_code=403, detail="Only an administrator of this Cognivio server can link a GitHub App installation.")
    if not github_app.app_configured():
        raise HTTPException(status_code=400, detail="The GitHub App is not configured on this server (GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY).")
    try:
        token = await github_app.installation_token(payload.installationId)
        await github_app.github_request("GET", f"/repos/{payload.repoFullName}", token)
    except github_app.GitHubError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    repo = payload.repoFullName.lower()
    doc = {
        "orgId": ctx.org_id, "teamId": ctx.team_id, "installationId": payload.installationId, "repoFullName": repo,
        "flagCap": payload.flagCap, "autoVerify": payload.autoVerify, "checkName": payload.checkName,
        "linkedBy": ctx.user_id, "updatedAt": now,
    }
    await db.github_links.update_one({"teamId": ctx.team_id, "repoFullName": repo}, {"$set": doc, "$setOnInsert": {"createdAt": now}}, upsert=True)
    return await get_github_links(ctx, db)


@router.delete("/teams/{team_id}/github", status_code=204, response_model=None)
async def delete_github_link(ctx: TeamCtx, db: Db, repo: str | None = None) -> None:
    ensure_role(ctx.role, Role.admin)
    q: dict = {"teamId": ctx.team_id}
    if repo:
        q["repoFullName"] = repo.lower()
    await db.github_links.delete_many(q)


@router.get("/teams/{team_id}/github/checks")
async def list_pr_checks(ctx: TeamCtx, db: Db) -> dict:
    rows = [
        {k: v for k, v in c.items() if k not in ("_id", "orgId")}
        async for c in db.pr_checks.find({"teamId": ctx.team_id}).sort("updatedAt", -1).limit(100)
    ]
    return {"checks": rows}


class VerifyPrIn(BaseModel):
    pr: str = Field(min_length=3, max_length=200)


@router.post("/teams/{team_id}/specs/verify-pr")
async def verify_pr(payload: VerifyPrIn, ctx: TeamCtx, db: Db) -> dict:
    """Run server-side verification for one PR now (needs the GitHub link and an org key)."""
    ensure_role(ctx.role, Role.editor)
    parsed = github_app.parse_pr_ref(payload.pr)
    if parsed is None:
        raise HTTPException(status_code=422, detail="Pass a PR as owner/repo#123 or a GitHub PR URL.")
    link = await db.github_links.find_one({"teamId": ctx.team_id, "repoFullName": parsed[0].lower()})
    if link is None:
        raise HTTPException(status_code=404, detail="This team is not linked to that repository.")
    try:
        return await verifier.verify_pr_server_side(db, ctx.org_id, ctx.team_id, link, parsed[0], parsed[1])
    except (RuntimeError, github_app.GitHubError) as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


# --- GitHub webhook (platform-level; no user auth, HMAC-signed) ---


@router.post("/integrations/github/webhook")
async def github_webhook(request: Request, db: Db) -> dict:
    body = await request.body()
    if not github_app.verify_webhook_signature(body, request.headers.get("x-hub-signature-256")):
        raise HTTPException(status_code=401, detail="Bad signature")
    event = request.headers.get("x-github-event", "")
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail="Bad JSON") from e

    if event == "pull_request":
        action = payload.get("action")
        if action not in ("opened", "synchronize", "reopened", "ready_for_review"):
            return {"ok": True, "ignored": action}
        repo = ((payload.get("repository") or {}).get("full_name") or "").lower()
        pr = payload.get("pull_request") or {}
        number = int(pr.get("number") or 0)
        head_sha = (pr.get("head") or {}).get("sha")
        link = await github_app.team_for_repo(db, repo)
        if link is None or not number or not head_sha:
            return {"ok": True, "ignored": "no team linked"}
        team_id = link["teamId"]
        note = (
            "Waiting for a coding agent to post verdicts (verify_plan then record_verification), "
            "or for server-side verification to run."
        )
        try:
            await github_app.create_queued_check(db, link, repo, number, head_sha, note)
        except github_app.GitHubError as e:
            logger.warning("queued check for %s#%s failed: %s", repo, number, e)
            return {"ok": False, "error": str(e)}
        if link.get("autoVerify") and await verifier.org_llm_config(db, link["orgId"]):
            hooks.schedule(verifier.verify_pr_server_side(db, link["orgId"], team_id, link, repo, number))
            return {"ok": True, "queued": True, "serverVerify": True}
        return {"ok": True, "queued": True, "serverVerify": False}

    if event == "check_run" and payload.get("action") == "requested_action":
        ident = (payload.get("requested_action") or {}).get("identifier") or ""
        parsed = github_app.parse_action_identifier(ident)
        repo = ((payload.get("repository") or {}).get("full_name") or "").lower()
        link = await github_app.team_for_repo(db, repo)
        if parsed is None or link is None:
            return {"ok": True, "ignored": "unknown action"}
        decision, suffix = parsed
        recon = await db.reconciliations.find_one({"teamId": link["teamId"], "status": "open", "_id": {"$regex": f"{suffix}$"}})
        if recon is None:
            return {"ok": True, "ignored": "reconciliation not open"}
        actor = f"github:{(payload.get('sender') or {}).get('login') or 'unknown'}"
        resolved = await resolve_reconciliation(db, link["orgId"], link["teamId"], recon["_id"], decision, actor)
        # Re-render the check so the action disappears and the next contradiction surfaces.
        pr_ref = (recon.get("ref") or {}).get("pr")
        if pr_ref:
            hooks.schedule(hooks.after_verification(db, link["orgId"], link["teamId"], {"pr": pr_ref}, {"uncovered": []}))
        return {"ok": True, "resolved": decision, "reconciliation": (resolved or {}).get("_id")}

    return {"ok": True, "ignored": event}


# --- Org model key (bring your own key) ---


class LlmConfigIn(BaseModel):
    provider: str = Field(default="anthropic", pattern="^anthropic$")
    apiKey: str = Field(min_length=8, max_length=400)
    model: str = Field(default=verifier.DEFAULT_MODEL, min_length=3, max_length=80)


def _llm_out(cfg: dict | None) -> dict:
    if not cfg:
        return {"configured": False, "provider": "anthropic", "model": verifier.DEFAULT_MODEL}
    return {"configured": True, "provider": cfg.get("provider", "anthropic"), "model": cfg.get("model") or verifier.DEFAULT_MODEL,
            "keyHint": cfg.get("keyHint"), "updatedAt": cfg.get("updatedAt")}


@router.get("/orgs/{org_id}/llm")
async def get_llm(ctx: OrgCtx, db: Db) -> dict:
    org = await db.organizations.find_one({"_id": ctx.org_id}, {"llm": 1})
    return _llm_out((org or {}).get("llm"))


@router.put("/orgs/{org_id}/llm")
async def put_llm(payload: LlmConfigIn, ctx: OrgCtx, db: Db) -> dict:
    ensure_role(ctx.role, Role.admin)
    from datetime import datetime, timezone

    cfg = {
        "provider": payload.provider,
        "apiKey": encrypt_secret(payload.apiKey.strip()),
        "keyHint": payload.apiKey.strip()[-4:],
        "model": payload.model.strip(),
        "updatedAt": datetime.now(timezone.utc),
        "updatedBy": ctx.user_id,
    }
    await db.organizations.update_one({"_id": ctx.org_id}, {"$set": {"llm": cfg}})
    return _llm_out(cfg)


@router.delete("/orgs/{org_id}/llm", status_code=204, response_model=None)
async def delete_llm(ctx: OrgCtx, db: Db) -> None:
    ensure_role(ctx.role, Role.admin)
    await db.organizations.update_one({"_id": ctx.org_id}, {"$unset": {"llm": ""}})


# --- Tracker webhook (per team) ---


class TrackerIn(BaseModel):
    webhookUrl: str = Field(min_length=8, max_length=500, pattern=r"^https://")
    secret: str | None = Field(default=None, max_length=200)


@router.get("/teams/{team_id}/tracker")
async def get_tracker(ctx: TeamCtx, db: Db) -> dict:
    cfg = (ctx.team.get("tracker") or {})
    return {"configured": bool(cfg.get("webhookUrl")), "webhookUrl": cfg.get("webhookUrl"), "hasSecret": bool(cfg.get("secret"))}


@router.put("/teams/{team_id}/tracker")
async def put_tracker(payload: TrackerIn, ctx: TeamCtx, db: Db) -> dict:
    ensure_role(ctx.role, Role.admin)
    await repos_api.ensure_public_url(payload.webhookUrl.strip())  # the server posts to this URL
    cfg = {"webhookUrl": payload.webhookUrl.strip(), "secret": encrypt_secret(payload.secret.strip()) if payload.secret else None}
    await db.teams.update_one({"_id": ctx.team_id}, {"$set": {"tracker": cfg}})
    return {"configured": True, "webhookUrl": cfg["webhookUrl"], "hasSecret": bool(cfg["secret"])}


@router.delete("/teams/{team_id}/tracker", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_tracker(ctx: TeamCtx, db: Db) -> None:
    ensure_role(ctx.role, Role.admin)
    await db.teams.update_one({"_id": ctx.team_id}, {"$unset": {"tracker": ""}})


@router.post("/teams/{team_id}/tracker/test")
async def test_tracker(ctx: TeamCtx, db: Db) -> dict:
    ensure_role(ctx.role, Role.admin)
    await hooks.notify_tracker(db, ctx.team_id, "test", {"message": "Cognivio tracker webhook test"})
    return {"sent": True}


# --- GitLab merge request statuses (per team, several projects) ---


class GitLabLinkIn(BaseModel):
    projectPath: str = Field(min_length=3, max_length=200)
    token: str = Field(min_length=8, max_length=400)          # needs the `api` scope to post statuses
    baseUrl: str | None = Field(default=None, max_length=200)  # self-hosted; default gitlab.com
    webhookSecret: str = Field(min_length=8, max_length=200)   # X-Gitlab-Token on incoming webhooks
    statusName: str | None = Field(default=None, max_length=60)


def _gl_out(link: dict) -> dict:
    return {"projectPath": link["projectPath"], "baseUrl": link.get("baseUrl"), "statusName": link.get("statusName") or gitlab_app.STATUS_NAME,
            "webhookUrl": "/api/integrations/gitlab/webhook", "updatedAt": link.get("updatedAt")}


@router.get("/teams/{team_id}/gitlab")
async def get_gitlab_links(ctx: TeamCtx, db: Db) -> dict:
    return {"links": [_gl_out(l) for l in await gitlab_app.team_links(db, ctx.team_id)]}


@router.put("/teams/{team_id}/gitlab")
async def put_gitlab_link(payload: GitLabLinkIn, ctx: TeamCtx, db: Db) -> dict:
    ensure_role(ctx.role, Role.admin)
    from datetime import datetime, timezone

    if payload.baseUrl:
        await repos_api.ensure_public_url(payload.baseUrl)  # the server calls this host with the token
    link = {"projectPath": payload.projectPath.strip().strip("/").lower(), "baseUrl": (payload.baseUrl or "").rstrip("/") or None, "token": encrypt_secret(payload.token.strip())}
    try:
        await gitlab_app.gitlab_request("GET", f"{gitlab_app._api(link)}/projects/{gitlab_app._project(link)}", payload.token.strip())
    except gitlab_app.GitLabError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    now = datetime.now(timezone.utc)
    doc = {**link, "orgId": ctx.org_id, "teamId": ctx.team_id, "webhookSecret": encrypt_secret(payload.webhookSecret.strip()),
           "statusName": payload.statusName, "linkedBy": ctx.user_id, "updatedAt": now}
    await db.gitlab_links.update_one({"teamId": ctx.team_id, "projectPath": link["projectPath"]}, {"$set": doc, "$setOnInsert": {"createdAt": now}}, upsert=True)
    return await get_gitlab_links(ctx, db)


@router.delete("/teams/{team_id}/gitlab", status_code=204, response_model=None)
async def delete_gitlab_link(ctx: TeamCtx, db: Db, project: str | None = None) -> None:
    ensure_role(ctx.role, Role.admin)
    q: dict = {"teamId": ctx.team_id}
    if project:
        q["projectPath"] = project.lower()
    await db.gitlab_links.delete_many(q)


@router.post("/integrations/gitlab/webhook")
async def gitlab_webhook(request: Request, db: Db) -> dict:
    """Merge request events. Authenticated by the per-project secret in X-Gitlab-Token."""
    try:
        payload = json.loads(await request.body() or b"{}")
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail="Bad JSON") from e
    if payload.get("object_kind") != "merge_request":
        return {"ok": True, "ignored": payload.get("object_kind")}
    project = ((payload.get("project") or {}).get("path_with_namespace") or "").lower()
    links = await gitlab_app.links_for_project(db, project)
    if not links:
        return {"ok": True, "ignored": "no team linked"}
    import hmac

    token = (request.headers.get("x-gitlab-token") or "").encode()
    link = next((l for l in links if hmac.compare_digest(token, decrypt_secret(l["webhookSecret"]).encode())), None)
    if link is None:
        raise HTTPException(status_code=401, detail="Bad token")
    attrs = payload.get("object_attributes") or {}
    if attrs.get("action") not in ("open", "reopen", "update"):
        return {"ok": True, "ignored": attrs.get("action")}
    iid = int(attrs.get("iid") or 0)
    sha = (attrs.get("last_commit") or {}).get("id")
    if not iid or not sha:
        return {"ok": True, "ignored": "no iid or sha"}
    try:
        await gitlab_app.pending(db, link, iid, sha)
    except gitlab_app.GitLabError as e:
        logger.warning("gitlab pending status for %s!%s failed: %s", project, iid, e)
        return {"ok": False, "error": str(e)}
    return {"ok": True, "pending": True}
