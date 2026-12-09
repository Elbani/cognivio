"""GitHub App integration: PR webhooks in, check runs out.

The platform-level app (id, private key, webhook secret) comes from settings. Each team
links one repository to an installation. On a pull request event the check run is
created as queued ("awaiting spec verification"); when verdicts arrive through
record_verification with a PR ref, the run is completed with the per-requirement result.
Two check-run actions let the reviewer resolve the first open contradiction from GitHub.

All GitHub calls go through `github_request` so tests can stub one function.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
import jwt
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import settings

logger = logging.getLogger("app.github")

CHECK_NAME = "Spec check"
MAX_ACTIONS = 3            # GitHub's per-check-run limit
DEFAULT_FLAG_CAP = 10      # flags shown in the check text; the rest are counted


class GitHubError(Exception):
    pass


def app_configured() -> bool:
    return bool(settings.github_app_id and settings.github_app_private_key)


def _private_key() -> str:
    key = settings.github_app_private_key
    if "BEGIN" not in key:
        # Allow a base64-encoded PEM in the environment (multi-line env vars are awkward).
        import base64

        key = base64.b64decode(key).decode("utf-8")
    return key.replace("\\n", "\n")


def app_jwt() -> str:
    now = int(time.time())
    return jwt.encode({"iat": now - 60, "exp": now + 9 * 60, "iss": str(settings.github_app_id)}, _private_key(), algorithm="RS256")


async def github_request(method: str, url: str, token: str, json: dict | None = None, accept: str | None = None) -> dict | list | str | None:
    """One GitHub REST call. `url` is absolute or a path under the API base."""
    base = settings.github_api_base.rstrip("/")
    full = url if url.startswith("http") else f"{base}{url}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept or "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with httpx.AsyncClient(timeout=30.0) as c:
        try:
            r = await c.request(method, full, headers=headers, json=json)
        except httpx.HTTPError as e:
            raise GitHubError(f"Could not reach GitHub: {e}") from e
    if r.status_code == 204:
        return None
    if r.status_code >= 400:
        raise GitHubError(f"GitHub {r.status_code} on {method} {url}: {r.text[:300]}")
    if "json" in r.headers.get("content-type", ""):
        return r.json()
    return r.text


_token_cache: dict[int, tuple[str, float]] = {}


async def installation_token(installation_id: int) -> str:
    cached = _token_cache.get(installation_id)
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    data = await github_request("POST", f"/app/installations/{installation_id}/access_tokens", app_jwt())
    if not isinstance(data, dict) or "token" not in data:
        raise GitHubError("Installation token response was malformed")
    expires = data.get("expires_at")
    exp_ts = time.time() + 55 * 60
    if expires:
        try:
            exp_ts = datetime.fromisoformat(expires.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    _token_cache[installation_id] = (data["token"], exp_ts)
    return data["token"]


def verify_webhook_signature(body: bytes, signature_header: str | None) -> bool:
    secret = settings.github_webhook_secret
    if not secret:
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header[7:])


# --- PR refs ---


_PR_RE = re.compile(r"^(?:https?://github\.com/)?([\w.-]+/[\w.-]+?)(?:/pull/|#)(\d+)/?$")


def parse_pr_ref(ref: str | None) -> tuple[str, int] | None:
    """'owner/repo#12' or 'https://github.com/owner/repo/pull/12' -> ('owner/repo', 12)."""
    if not ref:
        return None
    m = _PR_RE.match(ref.strip())
    if not m:
        return None
    return m.group(1), int(m.group(2))


# --- Team link ---


async def team_link(db: AsyncIOMotorDatabase, team_id: str) -> dict | None:
    return await db.github_links.find_one({"teamId": team_id})


async def team_for_repo(db: AsyncIOMotorDatabase, repo_full_name: str) -> dict | None:
    return await db.github_links.find_one({"repoFullName": repo_full_name.lower()})


# --- Check runs ---


def _conclusion(counts: dict, uncovered: int) -> str:
    if counts.get("contradicted", 0) > 0:
        return "failure"
    if counts.get("unclear", 0) > 0 or uncovered > 0:
        return "neutral"
    if counts.get("satisfied", 0) > 0:
        return "success"
    return "neutral"


def render_check_output(evidence: list[dict], uncovered: list[dict], recons: list[dict], flag_cap: int, base_url: str) -> dict:
    """Title, summary, text for a completed check run. Flags beyond `flag_cap` are counted
    rather than listed, so one noisy diff cannot turn the check into a wall."""
    counts: dict[str, int] = {}
    for e in evidence:
        counts[e["verdict"]] = counts.get(e["verdict"], 0) + 1
    contradicted = [e for e in evidence if e["verdict"] == "contradicted"]
    unclear = [e for e in evidence if e["verdict"] == "unclear"]
    satisfied = [e for e in evidence if e["verdict"] == "satisfied"]

    parts = [f"{v} {k}" for k, v in sorted(counts.items())]
    if uncovered:
        parts.append(f"{len(uncovered)} uncovered")
    summary = ", ".join(parts) if parts else "No requirements matched this diff."
    title = (
        f"{len(contradicted)} requirement(s) contradicted" if contradicted else
        f"{len(unclear) + len(uncovered)} need attention" if (unclear or uncovered) else
        f"{len(satisfied)} requirement(s) satisfied"
    )

    lines: list[str] = []
    shown = 0

    def flag(e: dict, mark: str) -> None:
        nonlocal shown
        if shown >= flag_cap:
            return
        shown += 1
        lines.append(f"{mark} **{e['requirementKey']}**")
        if e.get("criterion"):
            lines.append(f"  - criterion: {e['criterion']}")
        if e.get("evidence"):
            lines.append(f"  - evidence: {e['evidence']}")
        if e.get("files"):
            lines.append("  - files: " + ", ".join(f"`{f}`" for f in e["files"][:5]))

    if contradicted:
        lines.append("### Contradicted")
        for e in contradicted:
            flag(e, "❌")
    if unclear:
        lines.append("### Unclear")
        for e in unclear:
            flag(e, "❔")
    if uncovered:
        lines.append("### Uncovered (cite a changed file, no verdict given)")
        for u in uncovered:
            if shown >= flag_cap:
                break
            shown += 1
            lines.append(f"⚠️ **{u['key']}** {u.get('title') or ''}")
    hidden = len(contradicted) + len(unclear) + len(uncovered) - shown
    if hidden > 0:
        lines.append(f"\n{hidden} more flag(s) not shown. See the full list in Cognivio.")
    if satisfied:
        lines.append("### Satisfied")
        lines.append(", ".join(f"`{e['requirementKey']}`" for e in satisfied[:50]))
    if recons:
        lines.append("\nContradictions await a decision (code is right, or spec is right). "
                     "Use the check-run actions for the first one, or resolve them all in Cognivio.")
    if base_url:
        lines.append(f"\n[Open in Cognivio]({base_url.rstrip('/')}/app?view=review)")
    return {"title": title, "summary": summary, "text": "\n".join(lines)}


def check_actions(recons: list[dict]) -> list[dict]:
    """GitHub allows three actions. Two for the first open contradiction is the most a
    reviewer can act on from the check itself; the rest go through the web app."""
    if not recons:
        return []
    r = recons[0]
    label_key = r["requirementKey"][-24:]
    # Identifiers are capped at 20 characters by GitHub; a 24-char ObjectId does not fit,
    # so the action carries the id's last 16 characters and the webhook matches by suffix.
    suffix = str(r["_id"])[-16:]
    return [
        {"label": "Code is right", "description": f"Spec follows code: {label_key}"[:40], "identifier": f"cr:{suffix}"},
        {"label": "Spec is right", "description": f"Add a fix task: {label_key}"[:40], "identifier": f"sr:{suffix}"},
    ]


def parse_action_identifier(identifier: str) -> tuple[str, str] | None:
    """'cr:<id suffix>' / 'sr:<id suffix>' -> (decision, id suffix)."""
    if ":" not in identifier:
        return None
    kind, rid = identifier.split(":", 1)
    decision = {"cr": "code_right", "sr": "spec_right"}.get(kind)
    if not decision or not rid:
        return None
    return decision, rid


async def head_sha_for_pr(db: AsyncIOMotorDatabase, link: dict, repo: str, number: int) -> str | None:
    doc = await db.pr_checks.find_one({"teamId": link["teamId"], "repo": repo.lower(), "prNumber": number})
    if doc and doc.get("headSha"):
        return doc["headSha"]
    token = await installation_token(int(link["installationId"]))
    data = await github_request("GET", f"/repos/{repo}/pulls/{number}", token)
    if isinstance(data, dict):
        return (data.get("head") or {}).get("sha")
    return None


async def upsert_pr_check(db: AsyncIOMotorDatabase, link: dict, repo: str, number: int, head_sha: str, check_run_id: int | None, status: str, extra: dict | None = None) -> None:
    now = datetime.now(timezone.utc)
    await db.pr_checks.update_one(
        {"teamId": link["teamId"], "repo": repo.lower(), "prNumber": number},
        {"$set": {"headSha": head_sha, "checkRunId": check_run_id, "status": status, "updatedAt": now, **(extra or {})},
         "$setOnInsert": {"orgId": link["orgId"], "createdAt": now}},
        upsert=True,
    )


async def create_queued_check(db: AsyncIOMotorDatabase, link: dict, repo: str, number: int, head_sha: str, note: str) -> int | None:
    token = await installation_token(int(link["installationId"]))
    data = await github_request("POST", f"/repos/{repo}/check-runs", token, json={
        "name": link.get("checkName") or CHECK_NAME,
        "head_sha": head_sha,
        "status": "queued",
        "output": {"title": "Awaiting spec verification", "summary": note},
    })
    run_id = data.get("id") if isinstance(data, dict) else None
    await upsert_pr_check(db, link, repo, number, head_sha, run_id, "queued")
    return run_id


async def complete_check(db: AsyncIOMotorDatabase, link: dict, repo: str, number: int, evidence: list[dict], uncovered: list[dict], recons: list[dict]) -> dict:
    head_sha = await head_sha_for_pr(db, link, repo, number)
    if not head_sha:
        raise GitHubError("Could not determine the PR head commit")
    counts: dict[str, int] = {}
    for e in evidence:
        counts[e["verdict"]] = counts.get(e["verdict"], 0) + 1
    output = render_check_output(evidence, uncovered, recons, int(link.get("flagCap") or DEFAULT_FLAG_CAP), settings.public_url)
    body = {
        "name": link.get("checkName") or CHECK_NAME,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": _conclusion(counts, len(uncovered)),
        "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "output": output,
        "actions": check_actions(recons)[:MAX_ACTIONS],
    }
    token = await installation_token(int(link["installationId"]))
    existing = await db.pr_checks.find_one({"teamId": link["teamId"], "repo": repo.lower(), "prNumber": number})
    run_id = (existing or {}).get("checkRunId")
    if run_id and (existing or {}).get("headSha") == head_sha:
        data = await github_request("PATCH", f"/repos/{repo}/check-runs/{run_id}", token, json={k: v for k, v in body.items() if k != "head_sha"})
    else:
        data = await github_request("POST", f"/repos/{repo}/check-runs", token, json=body)
    run_id = data.get("id") if isinstance(data, dict) else run_id
    await upsert_pr_check(db, link, repo, number, head_sha, run_id, "completed", {"conclusion": body["conclusion"], "counts": counts})
    return {"checkRunId": run_id, "conclusion": body["conclusion"], "output": output}


async def pr_changed_files(link: dict, repo: str, number: int, max_files: int = 300) -> list[dict]:
    """[{filename, status, patch}] for a PR (patches are absent for binary or huge files)."""
    token = await installation_token(int(link["installationId"]))
    out: list[dict] = []
    page = 1
    while len(out) < max_files:
        data = await github_request("GET", f"/repos/{repo}/pulls/{number}/files?per_page=100&page={page}", token)
        if not isinstance(data, list) or not data:
            break
        for f in data:
            out.append({"filename": f.get("filename"), "status": f.get("status"), "patch": f.get("patch"), "additions": f.get("additions"), "deletions": f.get("deletions")})
        if len(data) < 100:
            break
        page += 1
    return out[:max_files]


async def pr_meta(link: dict, repo: str, number: int) -> dict:
    token = await installation_token(int(link["installationId"]))
    data = await github_request("GET", f"/repos/{repo}/pulls/{number}", token)
    return data if isinstance(data, dict) else {}


def stale_after(minutes: int = 30) -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)
