"""Read-only Git host clients (GitHub / GitLab, PAT-auth) + pure coverage logic.

Used by the team repo connection (app/api/repos.py) to: validate a connection, list the
repo's files, find the last-commit date of referenced files (for server-side drift), and
build per-directory coverage from the file paths cited in a team's docs.

The pure functions (`referenced_files`, `compute_coverage`) have no network and are unit
tested; the async client functions hit the provider REST APIs and need a real token.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

# A path-like token: has a dotted extension; we only keep ones that match a real repo file.
_PATH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*\.[A-Za-z0-9]{1,8}")


def referenced_files(doc_contents: Iterable[str], repo_files: set[str]) -> set[str]:
    """File paths cited in docs that actually exist in the repo (exact match, encourages
    citing real, full paths)."""
    refs: set[str] = set()
    for content in doc_contents:
        for tok in _PATH_RE.findall(content or ""):
            if "://" in tok:
                continue
            candidate = tok.lstrip("./")
            if candidate in repo_files:
                refs.add(candidate)
    return refs


def compute_coverage(repo_files: list[str], referenced: set[str], sample: int = 25) -> dict:
    """Per-directory documented-vs-total from the repo's files and the cited subset.
    Directories are ranked least-covered first so the gaps surface at the top."""
    files = list(dict.fromkeys(repo_files))
    by_dir: dict[str, dict] = {}
    for f in files:
        d = f.split("/")[0] if "/" in f else "(root)"
        b = by_dir.setdefault(d, {"dir": d, "total": 0, "documented": 0})
        b["total"] += 1
        if f in referenced:
            b["documented"] += 1
    dirs = sorted(by_dir.values(), key=lambda x: (x["documented"] / x["total"], -x["total"]))
    undocumented = [f for f in files if f not in referenced]
    return {
        "fileCount": len(files),
        "documentedCount": len(referenced & set(files)),
        "byDir": dirs,
        "undocumentedSample": undocumented[:sample],
    }


# --- Provider REST clients (read-only) ---


class RepoError(Exception):
    """A connection/auth/fetch problem worth surfacing to the user."""


def _api_base(cfg: dict) -> str:
    base = (cfg.get("baseUrl") or "").rstrip("/")
    if cfg["provider"] == "github":
        return base or "https://api.github.com"
    return (base or "https://gitlab.com") + "/api/v4"


def _headers(cfg: dict) -> dict:
    if cfg["provider"] == "github":
        return {"Authorization": f"Bearer {cfg['token']}", "Accept": "application/vnd.github+json"}
    return {"PRIVATE-TOKEN": cfg["token"]}


def web_file_url(cfg: dict, path: str) -> str:
    branch = cfg.get("defaultBranch") or "main"
    if cfg["provider"] == "github":
        return f"https://github.com/{cfg['projectPath']}/blob/{branch}/{path}"
    base = (cfg.get("baseUrl") or "https://gitlab.com").rstrip("/")
    return f"{base}/{cfg['projectPath']}/-/blob/{branch}/{path}"


def _gl_project(cfg: dict) -> str:
    return quote(cfg["projectPath"], safe="")


async def verify_and_default_branch(cfg: dict) -> str:
    """Validate token + repo access; return the repo's default branch. Raises RepoError."""
    async with httpx.AsyncClient(timeout=20.0, headers=_headers(cfg)) as c:
        try:
            if cfg["provider"] == "github":
                r = await c.get(f"{_api_base(cfg)}/repos/{cfg['projectPath']}")
            else:
                r = await c.get(f"{_api_base(cfg)}/projects/{_gl_project(cfg)}")
        except httpx.HTTPError as e:  # network/DNS/timeouts
            raise RepoError(f"Could not reach the Git host: {e}") from e
        if r.status_code in (401, 403):
            if cfg["provider"] == "gitlab":
                raise RepoError(
                    "Access denied. A GitLab token needs the read_api scope, read_repository "
                    "only grants Git/clone access, not the REST API the scanner uses."
                )
            raise RepoError("Access denied, check the token has read access to this repo.")
        if r.status_code == 404:
            raise RepoError("Repository not found, check the path (e.g. 'owner/repo').")
        if r.status_code >= 400:
            raise RepoError(f"Git host error {r.status_code}.")
        return r.json().get("default_branch") or "main"


async def list_tree(cfg: dict, max_files: int = 5000) -> dict[str, int]:
    """All blob paths on the default branch → size in bytes. GitHub's recursive tree
    already carries per-blob sizes (free); GitLab's tree API doesn't, so its sizes are 0
    (= unknown), `blob_sizes` fills those in for the few files that matter."""
    branch = cfg.get("defaultBranch") or "main"
    async with httpx.AsyncClient(timeout=30.0, headers=_headers(cfg)) as c:
        if cfg["provider"] == "github":
            r = await c.get(
                f"{_api_base(cfg)}/repos/{cfg['projectPath']}/git/trees/{branch}",
                params={"recursive": "1"},
            )
            if r.status_code >= 400:
                raise RepoError(f"Could not list files (HTTP {r.status_code}).")
            data = r.json()
            blobs = [t for t in data.get("tree", []) if t.get("type") == "blob"][:max_files]
            return {t["path"]: int(t.get("size") or 0) for t in blobs}
        # GitLab: paginate the recursive tree (no sizes here)
        tree: dict[str, int] = {}
        page = 1
        while len(tree) < max_files:
            r = await c.get(
                f"{_api_base(cfg)}/projects/{_gl_project(cfg)}/repository/tree",
                params={"recursive": "true", "per_page": 100, "page": page, "ref": branch},
            )
            if r.status_code >= 400:
                raise RepoError(f"Could not list files (HTTP {r.status_code}).")
            batch = r.json()
            if not batch:
                break
            for e in batch:
                if e.get("type") == "blob" and len(tree) < max_files:
                    tree[e["path"]] = 0
            if r.headers.get("X-Next-Page"):
                page = int(r.headers["X-Next-Page"])
            else:
                break
        return tree


async def list_files(cfg: dict, max_files: int = 5000) -> list[str]:
    """All blob paths on the default branch."""
    return list(await list_tree(cfg, max_files))


async def blob_sizes(cfg: dict, paths: list[str], cap: int = 60) -> dict[str, int]:
    """Byte size per path for providers whose tree listing lacks sizes (GitLab).
    Capped like `last_commit_dates`, callers only need the cited-file subset."""
    branch = cfg.get("defaultBranch") or "main"
    out: dict[str, int] = {}
    async with httpx.AsyncClient(timeout=30.0, headers=_headers(cfg)) as c:
        for path in paths[:cap]:
            try:
                r = await c.get(
                    f"{_api_base(cfg)}/projects/{_gl_project(cfg)}/repository/files/{quote(path, safe='')}",
                    params={"ref": branch},
                )
            except httpx.HTTPError:
                continue
            if r.status_code >= 400:
                continue
            size = r.json().get("size")
            if isinstance(size, int) and size > 0:
                out[path] = size
    return out


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


parse_iso = _parse_iso  # public name, used by the spec layer


async def fetch_file(cfg: dict, path: str, max_bytes: int = 2_000_000) -> str | None:
    """Raw text of one file on the default branch, or None if missing/too large/binary.
    Used by the spec importer to pull spec markdown from a connected repo."""
    branch = cfg.get("defaultBranch") or "main"
    async with httpx.AsyncClient(timeout=30.0, headers=_headers(cfg)) as c:
        try:
            if cfg["provider"] == "github":
                r = await c.get(
                    f"{_api_base(cfg)}/repos/{cfg['projectPath']}/contents/{quote(path)}",
                    params={"ref": branch},
                    headers={"Accept": "application/vnd.github.raw+json"},
                )
            else:
                r = await c.get(
                    f"{_api_base(cfg)}/projects/{_gl_project(cfg)}/repository/files/{quote(path, safe='')}/raw",
                    params={"ref": branch},
                )
        except httpx.HTTPError as e:
            raise RepoError(f"Could not reach the Git host: {e}") from e
    if r.status_code == 404:
        return None
    if r.status_code in (401, 403):
        raise RepoError("Access denied while reading a spec file.")
    if r.status_code >= 400:
        raise RepoError(f"Git host error {r.status_code} reading {path}.")
    if len(r.content) > max_bytes:
        return None
    try:
        return r.content.decode("utf-8")
    except UnicodeDecodeError:
        return None


async def last_commit_dates(cfg: dict, paths: list[str], cap: int = 60) -> dict[str, datetime]:
    """Last-commit timestamp per path (capped), for comparing against doc lastVerifiedAt."""
    branch = cfg.get("defaultBranch") or "main"
    out: dict[str, datetime] = {}
    async with httpx.AsyncClient(timeout=30.0, headers=_headers(cfg)) as c:
        for path in paths[:cap]:
            try:
                if cfg["provider"] == "github":
                    r = await c.get(
                        f"{_api_base(cfg)}/repos/{cfg['projectPath']}/commits",
                        params={"path": path, "per_page": 1},
                    )
                    if r.status_code >= 400 or not r.json():
                        continue
                    dt = _parse_iso(r.json()[0]["commit"]["committer"]["date"])
                else:
                    r = await c.get(
                        f"{_api_base(cfg)}/projects/{_gl_project(cfg)}/repository/commits",
                        params={"path": path, "per_page": 1, "ref_name": branch},
                    )
                    if r.status_code >= 400 or not r.json():
                        continue
                    dt = _parse_iso(r.json()[0].get("committed_date"))
            except httpx.HTTPError:
                continue
            if dt:
                out[path] = dt
    return out


async def merged_pull_request(cfg: dict, branch: str, since: datetime | None) -> dict | None:
    """The pull request from `branch` that was merged into the default branch after
    `since`, as {url, at}, or None. A fork's branch of the same name does not count."""
    base_branch = cfg.get("defaultBranch") or "main"
    async with httpx.AsyncClient(timeout=20.0, headers=_headers(cfg)) as c:
        try:
            if cfg["provider"] == "github":
                owner = cfg["projectPath"].split("/")[0]
                r = await c.get(
                    f"{_api_base(cfg)}/repos/{cfg['projectPath']}/pulls",
                    params={"state": "closed", "head": f"{owner}:{branch}", "base": base_branch, "sort": "updated", "direction": "desc", "per_page": 20},
                )
            else:
                r = await c.get(
                    f"{_api_base(cfg)}/projects/{_gl_project(cfg)}/merge_requests",
                    params={"state": "merged", "source_branch": branch, "target_branch": base_branch, "order_by": "updated_at", "per_page": 20},
                )
        except httpx.HTTPError as e:
            raise RepoError(f"Could not reach the Git host: {e}") from e
    if r.status_code in (401, 403, 404):
        raise RepoError(_PR_ACCESS_HINT)
    if r.status_code >= 400:
        raise RepoError(f"Could not list pull requests (HTTP {r.status_code}).")
    return pick_merged(cfg["provider"], r.json(), branch, base_branch, since)


def pick_merged(provider: str, rows: list[dict], branch: str, base_branch: str, since: datetime | None) -> dict | None:
    """Pure half of `merged_pull_request`: the host's filters are checked again here."""
    for p in rows:
        at = _parse_iso(p.get("merged_at"))
        if at is None or (since is not None and at <= since):
            continue
        if provider == "github":
            head, base = p.get("head") or {}, p.get("base") or {}
            repo_id = (head.get("repo") or {}).get("id")
            ours = repo_id is not None and repo_id == (base.get("repo") or {}).get("id")
            names, url = (head.get("ref"), base.get("ref")), p.get("html_url")
        else:
            ours = p.get("source_project_id") is not None and p.get("source_project_id") == p.get("target_project_id")
            names, url = (p.get("source_branch"), p.get("target_branch")), p.get("web_url")
        if ours and names == (branch, base_branch) and url:
            return {"url": url, "at": at}
    return None


# --- Review comments on merged pull requests ---
#
# A reviewer correcting a change is the team saying "we do not do it this way here".
# These functions read those comments so Cognivio can queue them as candidate lessons
# (app/api/repos.py `sync_review_comments`). Only merged pull requests are read: a merge
# is the sign the discussion is over.

# Shorter than this, a comment is a nit or an acknowledgement, not a rule.
REVIEW_MIN_CHARS = 20
REVIEW_BODY_MAX = 2000
REVIEW_HUNK_MAX = 1200
REVIEW_MAX_REPLIES = 5
_SUGGESTION_RE = re.compile(r"```suggestion.*?```", re.S)


def _is_bot(name: str | None, kind: str | None = None, flag: bool = False) -> bool:
    name = (name or "").lower()
    return flag or kind == "Bot" or name.endswith("[bot]") or name.endswith("-bot") or name.startswith("project_")


# GitHub's words for people the repository trusts. On a public repository anyone can comment,
# and a comment ends up in front of the team's agents.
_TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")


def _keep_thread(body: str, author: str | None, pr_author: str | None, bot: bool) -> bool:
    """Whether a thread's first comment can hold a rule: written by a human reviewer
    (not a bot, not the author annotating their own change) and long enough to say
    something once any suggested-change block is removed."""
    if bot or not author or author == pr_author:
        return False
    return len(_SUGGESTION_RE.sub("", body or "").strip()) >= REVIEW_MIN_CHARS


def github_threads(pr: dict, comments: list[dict]) -> list[dict]:
    """Group a pull request's inline review comments into threads (first comment plus
    replies) and keep the ones worth queueing. Pure, so it is unit tested."""
    pr_author = (pr.get("user") or {}).get("login")
    # On a private repository everyone who can comment was let in by the team.
    if ((pr.get("base") or {}).get("repo") or {}).get("private") is not True:
        comments = [c for c in comments if c.get("author_association") in _TRUSTED]
    roots: dict[int, dict] = {}
    for c in sorted(comments, key=lambda c: c.get("created_at") or ""):
        user = c.get("user") or {}
        parent = c.get("in_reply_to_id")
        if parent is not None:
            root = roots.get(parent)
            if root is not None and len(root["replies"]) < REVIEW_MAX_REPLIES:
                root["replies"].append({"author": user.get("login"), "body": (c.get("body") or "")[:600]})
            continue
        if not _keep_thread(c.get("body") or "", user.get("login"), pr_author, _is_bot(user.get("login"), user.get("type"))):
            continue
        roots[c["id"]] = {
            "externalId": f"github:{c['id']}",
            "prNumber": pr["number"],
            "prTitle": (pr.get("title") or "")[:200],
            "prUrl": pr.get("html_url"),
            "mergedAt": _parse_iso(pr.get("merged_at")),
            "url": c.get("html_url"),
            "path": c.get("path"),
            "line": c.get("line") or c.get("original_line"),
            "body": (c.get("body") or "")[:REVIEW_BODY_MAX],
            "author": user.get("login"),
            "diffHunk": (c.get("diff_hunk") or "")[-REVIEW_HUNK_MAX:],
            "replies": [],
            "commentedAt": _parse_iso(c.get("created_at")),
        }
    return list(roots.values())


def gitlab_threads(mr: dict, discussions: list[dict], members: set[str] | None = None) -> list[dict]:
    """The GitLab counterpart of `github_threads`: one thread per discussion whose first
    note is an inline diff note by a human reviewer. `members` limits it to notes by those
    usernames (None means the project is private, so anyone in it counts)."""
    mr_author = (mr.get("author") or {}).get("username")
    out: list[dict] = []
    for d in discussions:
        notes = [n for n in d.get("notes") or [] if not n.get("system")]
        if members is not None:
            notes = [n for n in notes if (n.get("author") or {}).get("username") in members] if (
                notes and ((notes[0].get("author") or {}).get("username") in members)) else []
        if not notes or notes[0].get("type") != "DiffNote":
            continue
        first = notes[0]
        author = first.get("author") or {}
        if not _keep_thread(first.get("body") or "", author.get("username"), mr_author, _is_bot(author.get("username"), flag=bool(author.get("bot")))):
            continue
        pos = first.get("position") or {}
        out.append({
            "externalId": f"gitlab:{first['id']}",
            "prNumber": mr["iid"],
            "prTitle": (mr.get("title") or "")[:200],
            "prUrl": mr.get("web_url"),
            "mergedAt": _parse_iso(mr.get("merged_at")),
            "url": f"{mr.get('web_url')}#note_{first['id']}",
            "path": pos.get("new_path") or pos.get("old_path"),
            "line": pos.get("new_line") or pos.get("old_line"),
            "body": (first.get("body") or "")[:REVIEW_BODY_MAX],
            "author": author.get("username"),
            "diffHunk": "",
            "replies": [
                {"author": (n.get("author") or {}).get("username"), "body": (n.get("body") or "")[:600]}
                for n in notes[1 : 1 + REVIEW_MAX_REPLIES]
            ],
            "commentedAt": _parse_iso(first.get("created_at")),
        })
    return out


_PR_ACCESS_HINT = (
    "The token cannot read pull requests. GitHub fine-grained tokens need "
    "'Pull requests: read'; GitLab tokens need read_api."
)


async def _gitlab_members(c: httpx.AsyncClient, base: str) -> set[str] | None:
    """Usernames with at least the Reporter role, or None for a private project."""
    r = await c.get(base)
    if r.status_code >= 400:
        raise RepoError(f"Could not read the project (HTTP {r.status_code}).")
    if r.json().get("visibility") == "private":
        return None
    names: set[str] = set()
    for page in range(1, 51):
        r = await c.get(f"{base}/members/all", params={"per_page": 100, "page": page})
        if r.status_code >= 400:
            raise RepoError(f"Could not list the project's members (HTTP {r.status_code}).")
        rows = r.json()
        names |= {m["username"] for m in rows if int(m.get("access_level") or 0) >= 20}
        if len(rows) < 100:
            break
    return names


async def merged_review_threads(cfg: dict, since: datetime, max_prs: int = 20) -> tuple[list[dict], datetime]:
    """Review threads from pull requests merged after `since`, oldest merge first, at
    most `max_prs` pull requests per call. Returns the threads and the merge time of the
    last pull request read, which the caller stores as the next `since`. Raises RepoError."""
    async with httpx.AsyncClient(timeout=30.0, headers=_headers(cfg)) as c:
        try:
            if cfg["provider"] == "github":
                base = f"{_api_base(cfg)}/repos/{cfg['projectPath']}"
                r = await c.get(f"{base}/pulls", params={"state": "closed", "sort": "updated", "direction": "desc", "per_page": 100})
            else:
                base = f"{_api_base(cfg)}/projects/{_gl_project(cfg)}"
                r = await c.get(
                    f"{base}/merge_requests",
                    params={"state": "merged", "updated_after": since.isoformat(), "order_by": "updated_at", "sort": "desc", "per_page": 100},
                )
            if r.status_code in (401, 403, 404):
                raise RepoError(_PR_ACCESS_HINT)
            if r.status_code >= 400:
                raise RepoError(f"Could not list pull requests (HTTP {r.status_code}).")
            merged = [(p, _parse_iso(p.get("merged_at"))) for p in r.json()]
            merged = sorted(((p, at) for p, at in merged if at and at > since), key=lambda x: x[1])[:max_prs]

            members = await _gitlab_members(c, base) if merged and cfg["provider"] == "gitlab" else None
            threads: list[dict] = []
            through = since
            for pr, merged_at in merged:
                if cfg["provider"] == "github":
                    rc = await c.get(f"{base}/pulls/{pr['number']}/comments", params={"per_page": 100})
                else:
                    rc = await c.get(f"{base}/merge_requests/{pr['iid']}/discussions", params={"per_page": 100})
                if rc.status_code >= 400:
                    raise RepoError(f"Could not read review comments (HTTP {rc.status_code}).")
                threads += github_threads(pr, rc.json()) if cfg["provider"] == "github" else gitlab_threads(pr, rc.json(), members)
                through = merged_at
            return threads, through
        except httpx.HTTPError as e:
            raise RepoError(f"Could not reach the Git host: {e}") from e
