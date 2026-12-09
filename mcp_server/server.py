"""MCP server exposing the agent knowledge base to coding agents.

It is a thin client over the platform's `/api/v1` REST API, authenticated with
an API key. Configure via environment:

    KB_BASE_URL   e.g. http://localhost:8000   (no trailing /api/v1)
    KB_API_KEY    an ak_... key minted in the platform UI

Run (stdio transport, the default for Claude Code):

    KB_BASE_URL=http://localhost:8000 KB_API_KEY=ak_... python -m mcp_server.server
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone

import httpx
from mcp.server.fastmcp import FastMCP

BASE_URL = os.environ.get("KB_BASE_URL", "http://localhost:8000").rstrip("/")
API_KEY = os.environ.get("KB_API_KEY", "")

mcp = FastMCP("cognivio")

_client = httpx.AsyncClient(
    base_url=f"{BASE_URL}/api/v1",
    headers={"Authorization": f"Bearer {API_KEY}"},
    timeout=30.0,
)


async def _get(path: str, **params: object) -> object:
    resp = await _client.get(path, params={k: v for k, v in params.items() if v is not None})
    resp.raise_for_status()
    return resp.json()


async def _post(path: str, body: dict) -> object:
    resp = await _client.post(path, json=body)
    resp.raise_for_status()
    return resp.json()


async def _delete(path: str) -> object:
    resp = await _client.delete(path)
    resp.raise_for_status()
    return {"ok": True}


@mcp.tool()
async def prime_context(query: str, limit: int = 6, files: list[str] | None = None) -> object:
    """START HERE. One call that returns everything you need to begin a task:
    the knowledge-base index map(s) for orientation PLUS the most relevant
    docs as excerpts (with their file/class pointers and [[links]]) for your query. Prefer
    this over list_teams/read_map/search_memory/get_memory chains, it gathers
    the same context in a single round-trip. Pass a short description of the task,
    e.g. 'add a new federated endpoint' or 'how aggregation gates on calculation'."""
    return await _get("/context", q=query, limit=limit, files=",".join(files or []) or None)


@mcp.tool()
async def knowledge_gaps(days: int = 30, limit: int = 20) -> object:
    """List queries agents searched for but the KB had nothing for, a backlog of
    docs worth writing. Useful for maintaining the knowledge base."""
    return await _get("/insights/gaps", days=days, limit=limit)


@mcp.tool()
async def setup_rule(tool: str = "cursor") -> object:
    """Return the always-on rule file to install so this agent uses Cognivio on EVERY
    task (prime_context before, write_memory after), not just the first. `tool` is your
    editor: 'claude', 'cursor', or 'codex'. Write the returned `path` with the returned
    `content` VERBATIM (create parent dirs); for CLAUDE.md / AGENTS.md (`append: true`)
    add it as a new section rather than overwriting. This replaces manual copy-paste and
    gets the per-editor format right. Cursor needs `alwaysApply: true` frontmatter to
    load every turn, which is the usual reason the rule silently stops working."""
    return await _get("/agent-rule", tool=tool)


@mcp.tool()
async def seed_plan(team_id: str) -> object:
    """Call this FIRST when asked to initialize or seed a team's knowledge base. Returns a
    concrete plan, existing docs (don't duplicate), undocumented repo areas, whether writes
    are held for review, and the exact ordered steps. Then scan the repo and write the docs
    via write_memory in the order it gives."""
    return await _get(f"/teams/{team_id}/seed-plan")


@mcp.tool()
async def plan_project_docs(team_id: str) -> object:
    """Call this FIRST when asked to write or update the project's DEVELOPER DOCUMENTATION, a
    human-facing handbook (Overview, Architecture, Setup, …) kept SEPARATE from the agent
    knowledge base and never used in retrieval. Returns the recommended section outline, the
    sections that already exist, and (if a repo is connected) the least-documented areas. Then
    scan the repo and publish with write_project_docs."""
    return await _get(f"/teams/{team_id}/project-docs/plan")


@mcp.tool()
async def write_project_docs(team_id: str, summary: str, sections: list[dict]) -> object:
    """Publish the project's developer documentation as a new VERSION snapshot (requires a
    memory:write key). `sections` is a list of {slug, title, order, content}, content in
    Markdown; send the COMPLETE handbook each time, re-publishing archives the prior version
    and keeps history. This documentation is for humans and is never used in agent retrieval."""
    return await _post(f"/teams/{team_id}/project-docs", {"summary": summary, "sections": sections})


@mcp.tool()
async def delete_memory(memory_id: str) -> object:
    """Trash a memory by id, use to remove a DUPLICATE or OBSOLETE doc (requires a
    memory:write key). Soft delete: it's removed from results but restorable in the
    UI. To replace a doc's content instead of removing it, use write_memory (same
    title updates in place). Get ids from search_memory, prime_context, or check_drift."""
    return await _delete(f"/memories/{memory_id}")


@mcp.tool()
async def whoami() -> object:
    """Identify which organization this API key belongs to and what it can do."""
    return await _get("/whoami")


@mcp.tool()
async def list_teams() -> object:
    """List the teams whose memory this key can read."""
    return await _get("/teams")


@mcp.tool()
async def read_map(team_id: str) -> object:
    """Read a team's map FIRST to orient yourself before searching. Returns the
    team's map memory plus the full graph of memories (nodes) and links (edges).
    Use this to skip blind exploration."""
    return await _get(f"/teams/{team_id}/map")


@mcp.tool()
async def search_memory(
    team_id: str,
    query: str = "",
    type: str | None = None,
    tag: str | None = None,
    limit: int = 25,
) -> object:
    """Search a team's memories by free text, optionally filtered by type
    (map, architecture, playbook, incident, decision, lesson, note) or tag.
    Returns lightweight items without full content; call get_memory for the body."""
    return await _get(
        f"/teams/{team_id}/memories", q=query or None, type=type, tag=tag, limit=limit
    )


@mcp.tool()
async def get_memory(memory_id: str) -> object:
    """Fetch one memory in full, including its Markdown content and links."""
    return await _get(f"/memories/{memory_id}")


@mcp.tool()
async def get_related(memory_id: str) -> object:
    """Get memories linked to or from this one (its neighbors in the graph)."""
    return await _get(f"/memories/{memory_id}/related")


@mcp.tool()
async def mark_helpful(
    memory_id: str, helpful: bool = True, note: str | None = None,
) -> object:
    """Tell the KB whether a doc you read actually helped with the task. Helpful docs
    rank higher in future prime_context results; ones marked unhelpful sink and surface
    in the low-signal report. Call this after acting on a doc to keep retrieval sharp."""
    return await _post(
        f"/memories/{memory_id}/feedback",
        {"helpful": helpful, "note": note},
    )


@mcp.tool()
async def verify_memory(
    memory_id: str, checked_files: list[str] | None = None, outcome: str = "current", note: str | None = None,
) -> object:
    """Settle a doc that prime_context marked `needsReview`, after you have read the code
    it describes. outcome="current": the doc is still accurate; list the repo files you
    read in checked_files (every file in the doc's `changedFiles` is required).
    outcome="deprecated": what it describes no longer exists. If the doc is out of date,
    do not call this: fix it with write_memory using the same title instead."""
    return await _post(
        f"/memories/{memory_id}/verify",
        {"checkedFiles": checked_files or [], "outcome": outcome, "note": note},
    )


@mcp.tool()
async def review_feedback(team_id: str, limit: int = 10, path: str | None = None) -> object:
    """Review comments from merged pull requests that are waiting to be turned into
    lessons, with instructions. Call it when prime_context returns `reviewFeedback`, once
    your task is done. Pass `path` to get only comments on files under a directory."""
    return await _get(f"/teams/{team_id}/review-comments", limit=limit, path=path)


@mcp.tool()
async def settle_review_comment(
    comment_id: str, outcome: str, memory_id: str | None = None, note: str | None = None,
) -> object:
    """Say what became of a review comment from review_feedback. outcome="captured": a
    doc now holds its rule; pass that doc's id as memory_id (write or update the doc with
    write_memory first). outcome="dismissed": it holds no rule that applies beyond its
    pull request."""
    return await _post(
        f"/review-comments/{comment_id}/settle",
        {"outcome": outcome, "memoryId": memory_id, "note": note},
    )


@mcp.tool()
async def write_memory(
    team_id: str,
    title: str,
    content: str,
    type: str = "lesson",
    tags: list[str] | None = None,
) -> object:
    """Write a memory to the team (requires a memory:write key). Use this to
    capture a lesson/incident/decision or to keep a doc current. Safe to re-run:
    writing an existing title UPDATES that doc instead of creating a duplicate
    (upsert by title). Reference other memories in the content with [[Their Title]]."""
    return await _post(
        f"/teams/{team_id}/memories",
        {"title": title, "content": content, "type": type, "tags": tags or []},
    )


_PATH_RE = re.compile(r"[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,6}")


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _referenced_files(content: str, root: str) -> list[str]:
    """File paths mentioned in a doc that actually exist in the repo."""
    found: list[str] = []
    seen: set[str] = set()
    for token in _PATH_RE.findall(content or ""):
        if "://" in token or "/" not in token or token in seen:
            continue
        seen.add(token)
        if os.path.isfile(os.path.join(root, token)):
            found.append(token)
    return found


@mcp.tool()
async def check_drift(team_id: str | None = None, repo_path: str = ".") -> object:
    """Find docs that may be OUT OF DATE: a doc has 'drifted' if a code file it
    references was modified AFTER the doc was last verified. Runs locally, call it
    from the repo root (the connector reads your working files). This catches the
    case where code changed but the doc didn't (which time-based staleness misses).
    For each drifted doc: re-read the changed file, fix the doc, and write_memory it
    (that re-verifies). Note: a fresh git clone resets file timestamps, which can
    cause false positives until you re-verify."""
    root = os.path.abspath(repo_path)
    teams = await _get("/teams")
    team_ids = [team_id] if team_id else [t["id"] for t in (teams or [])]

    drifted: list[dict] = []
    checked = 0
    for tid in team_ids:
        listing = await _get(f"/teams/{tid}/memories", limit=100)
        items = listing.get("memories", []) if isinstance(listing, dict) else (listing or [])
        for item in items:
            doc = await _get(f"/memories/{item['id']}")
            checked += 1
            verified = _parse_iso(doc.get("lastVerifiedAt"))
            if verified is None:
                continue
            changed = []
            for rel in _referenced_files(doc.get("content", ""), root):
                try:
                    mtime = datetime.fromtimestamp(
                        os.path.getmtime(os.path.join(root, rel)), tz=timezone.utc
                    )
                except OSError:
                    continue
                if mtime > verified:
                    changed.append({"file": rel, "changedAt": mtime.isoformat()})
            if changed:
                drifted.append({
                    "id": doc["id"],
                    "title": doc["title"],
                    "teamId": tid,
                    "lastVerifiedAt": doc.get("lastVerifiedAt"),
                    "changedFiles": changed,
                })

    return {
        "repoPath": root,
        "checked": checked,
        "driftedCount": len(drifted),
        "drifted": drifted,
        "note": (
            "Each drifted doc references a file modified after the doc was last verified. "
            "Re-read the changed file, update the doc, and write_memory it (re-verifies). "
            "If a doc is fine as-is, open it and click Verify to clear the flag."
        ),
    }


# --- Spec layer (app/specs): requirements, changes, verification ---


_SPEC_ROOTS = ("openspec", "specs", ".kiro/specs", ".ai/sdd/specs")
_SPEC_SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__"}


def _local_spec_files(root: str, max_files: int = 300) -> list[dict]:
    """Spec markdown under the known roots of a local checkout, as {path, content}."""
    out: list[dict] = []
    for rel_root in _SPEC_ROOTS:
        base = os.path.join(root, rel_root)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in _SPEC_SKIP_DIRS]
            for fn in filenames:
                if not (fn.endswith(".md") or fn == ".status"):
                    continue
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                try:
                    with open(full, encoding="utf-8") as fh:
                        content = fh.read(2_000_000)
                except (OSError, UnicodeDecodeError):
                    continue
                out.append({"path": rel, "content": content})
                if len(out) >= max_files:
                    return out
    return out


@mcp.tool()
async def import_specs(team_id: str, repo_path: str = ".", source: str | None = None) -> object:
    """Import this repo's spec files into the requirement store (requires spec:write).
    Scans openspec/, specs/, .kiro/specs/, and .ai/sdd/specs/ under `repo_path` (call from the repo root):
    OpenSpec specs and changes, Spec Kit spec.md/tasks.md, Kiro requirements.md/tasks.md,
    or any markdown with '### Requirement:' sections. Idempotent: re-importing updates in
    place and retires requirements that disappeared. Run it when onboarding a repo and
    again whenever spec files change."""
    root = os.path.abspath(repo_path)
    files = _local_spec_files(root)
    if not files:
        return {"created": 0, "updated": 0, "skipped": [], "note": (
            f"No spec files found under {root}/openspec, specs, .kiro/specs, or .ai/sdd/specs. Pass repo_path "
            "to the repo root, or write specs in one of the supported layouts first."
        )}
    return await _post(f"/teams/{team_id}/specs/import", {"files": files, "source": source or f"local:{root}"})


@mcp.tool()
async def list_requirements(
    team_id: str, query: str | None = None, status: str | None = None,
    group: str | None = None, verdict: str | None = None, limit: int = 50,
) -> object:
    """Browse the team's requirements. Filter by free text, status (active | proposed |
    removed), group (capability / feature), or last verdict (satisfied | contradicted |
    unclear | none). Each has a stable key like 'auth/FR-003'."""
    return await _get(
        f"/teams/{team_id}/requirements", q=query, status=status, group=group, verdict=verdict, limit=limit,
    )


@mcp.tool()
async def get_requirement(team_id: str, key: str) -> object:
    """One requirement in full: statement, acceptance criteria, scenarios, cited files, and
    its recent verification evidence."""
    return await _get(f"/teams/{team_id}/requirements/{key}")


@mcp.tool()
async def verify_plan(
    team_id: str, changed_files: list[str], description: str = "", change_name: str | None = None,
) -> object:
    """CALL BEFORE OPENING A PR. Returns the requirements this diff must be checked against:
    every requirement that cites one of `changed_files`, plus the most relevant others for
    `description`, each with acceptance criteria and the verdict protocol. Judge each against
    the diff, then post verdicts with record_verification.
    When the diff implements a spec change, pass its name as `change_name`: all of its
    requirements are then in the plan, including new ones that cite no files yet."""
    return await _get(f"/teams/{team_id}/verify-plan", files=",".join(changed_files), q=description, change=change_name)


@mcp.tool()
async def record_verification(
    team_id: str, results: list[dict], changed_files: list[str] | None = None,
    pr: str | None = None, commit: str | None = None, branch: str | None = None,
) -> object:
    """Store per-requirement verdicts for a diff (requires spec:write). `results` is a list
    of {key, verdict, criterion?, evidence?, files?}; verdict is 'satisfied', 'contradicted',
    or 'unclear'. Pass ALL changed files so unassessed requirements show as uncovered. Returns
    a summary for the PR description and the next step for any contradiction."""
    return await _post(f"/teams/{team_id}/verifications", {
        "ref": {"pr": pr, "commit": commit, "branch": branch},
        "results": results,
        "changedFiles": changed_files or [],
    })


@mcp.tool()
async def spec_coverage(team_id: str) -> object:
    """How much of the spec has been verified: counts by status and verdict, per-group coverage,
    and change counts."""
    return await _get(f"/teams/{team_id}/specs/coverage")


@mcp.tool()
async def spec_report(team_id: str, days: int = 30) -> object:
    """The loop's health: verdicts per PR, flag accept rate, requirements changed, never
    verified, currently contradicted, changes merged, open work."""
    return await _get(f"/teams/{team_id}/specs/report", days=days)


@mcp.tool()
async def propose_change(
    team_id: str, name: str, title: str, summary: str = "",
    requirements: list[dict] | None = None, tasks: list[str] | None = None, design: str | None = None,
    non_goals: list[str] | None = None,
) -> object:
    """Propose a spec change (requires spec:write): a named bundle of requirement deltas plus
    tasks. `requirements` items are {title, statement, criteria: [..], delta: 'added'|'modified'|
    'removed', key?, group?}. Use 'modified' with an existing key when the code is right and
    the spec must follow; 'added' for new behavior."""
    return await _post(f"/teams/{team_id}/changes", {
        "name": name, "title": title, "summary": summary, "design": design, "nonGoals": non_goals or [],
        "requirements": requirements or [], "tasks": tasks or [],
    })


@mcp.tool()
async def list_changes(team_id: str, status: str | None = None) -> object:
    """List proposed / in-progress / merged / archived changes with their deltas, tasks, and PRs."""
    return await _get(f"/teams/{team_id}/changes", status=status)


@mcp.tool()
async def analyze_change(team_id: str, change_name: str) -> object:
    """CHALLENGE A CHANGE BEFORE WRITING CODE. Returns its requirement deltas, the baseline
    text they modify, deterministic lint findings (missing criteria, vague words, unresolved
    markers, weak modals, no file pointers), and the questions already asked. Then write the
    clarifying questions a product owner must answer and post them with ask_questions."""
    return await _get(f"/teams/{team_id}/changes/{change_name}/analysis")


@mcp.tool()
async def ask_questions(team_id: str, questions: list[dict]) -> object:
    """Post clarifying questions for a human to answer (requires spec:write). Each item is
    {question, options?: [..], changeName?, requirementKey?}. Keep each to one decision with
    2 to 4 concrete options. Poll list_questions(status='answered') before implementing."""
    return await _post(f"/teams/{team_id}/questions", {"questions": questions})


@mcp.tool()
async def list_questions(team_id: str, status: str | None = None, change_name: str | None = None) -> object:
    """Clarifying questions and their answers. status: open | answered | dismissed."""
    return await _get(f"/teams/{team_id}/questions", status=status, change=change_name)


@mcp.tool()
async def list_tasks(team_id: str, open_only: bool = True, kind: str | None = None) -> object:
    """Tasks across live changes, corrective ones first (a reviewer decided the spec is right
    and the code must change). kind: plan | corrective. Claim one with claim_task first."""
    return await _get(f"/teams/{team_id}/tasks", open=open_only, kind=kind)


@mcp.tool()
async def add_task(team_id: str, change_name: str, text: str, requirement_keys: list[str] | None = None, kind: str = "plan") -> object:
    """Add a task to a change (requires spec:write), citing the requirement keys it implements."""
    return await _post(f"/teams/{team_id}/changes/{change_name}/tasks", {"text": text, "requirementKeys": requirement_keys or [], "kind": kind})


@mcp.tool()
async def claim_task(team_id: str, change_name: str, task_id: str) -> object:
    """Claim a task before working on it (requires spec:write) so parallel agents do not collide."""
    return await _post(f"/teams/{team_id}/changes/{change_name}/tasks/{task_id}", {"action": "claim"})


@mcp.tool()
async def complete_task(team_id: str, change_name: str, task_id: str, note: str | None = None) -> object:
    """Mark a task done (requires spec:write), only after its requirements verified as satisfied."""
    return await _post(f"/teams/{team_id}/changes/{change_name}/tasks/{task_id}", {"action": "complete", "note": note})


@mcp.tool()
async def release_task(team_id: str, change_name: str, task_id: str, note: str | None = None) -> object:
    """Hand a claimed task back unfinished (requires spec:write), with a note on where it stands."""
    return await _post(f"/teams/{team_id}/changes/{change_name}/tasks/{task_id}", {"action": "release", "note": note})


@mcp.tool()
async def open_reconciliations(team_id: str) -> object:
    """Contradictions awaiting a human decision (code is right, or spec is right). Read-only
    for agents: surface them to the user, never resolve them yourself."""
    return await _get(f"/teams/{team_id}/reconciliations", status="open")


@mcp.tool()
async def draft_change(team_id: str, description: str, group: str | None = None) -> object:
    """DRAFT A SPEC CHANGE FROM A DESCRIPTION. Returns the related existing requirements
    (modify them rather than duplicate), the writing rules, and the calls to make. You do the
    drafting, then call propose_change and ask_questions as the protocol says."""
    return await _get(f"/teams/{team_id}/draft-plan", description=description, group=group)


@mcp.tool()
async def extract_requirements(team_id: str) -> object:
    """BOOTSTRAP A REPO THAT HAS NO SPECS. Returns the protocol for turning the README, docs,
    and tests into candidate requirements. Read the files, then propose_change once (name
    'extracted-requirements') and ask_questions for ambiguities."""
    return await _get(f"/teams/{team_id}/extract-plan")


@mcp.tool()
async def export_specs(team_id: str, format: str = "openspec", write_to: str | None = None) -> object:
    """Get the live spec as files (OpenSpec layout by default, or 'markdown'). If `write_to`
    is a directory, the files are written there directly; otherwise they are returned for you
    to write. Commit them so the repository stays the source of truth."""
    data = await _get(f"/teams/{team_id}/specs/export", format=format)
    if write_to and isinstance(data, dict):
        root = os.path.abspath(write_to)
        written = []
        for f in data.get("files", []):
            full = os.path.join(root, f["path"])
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(f["content"])
            written.append(f["path"])
        return {"written": written, "root": root}
    return data


@mcp.tool()
async def record_test_results(
    team_id: str, results: list[dict], changed_files: list[str] | None = None,
    pr: str | None = None, commit: str | None = None, branch: str | None = None,
) -> object:
    """Post test outcomes as evidence (requires spec:write). `results` is a list of {test,
    status: passed|failed|skipped, message?}. Tests map to requirements through cited tests
    or a requirement key in the test name. Recorded as actor 'ci'."""
    return await _post(f"/teams/{team_id}/test-results", {
        "ref": {"pr": pr, "commit": commit, "branch": branch}, "results": results, "changedFiles": changed_files or [],
    })


@mcp.tool()
async def comment_on_change(team_id: str, change_name: str, body: str, requirement_key: str | None = None) -> object:
    """Leave a review comment on a change (requires spec:write), optionally tied to one requirement key."""
    return await _post(f"/teams/{team_id}/changes/{change_name}/comments", {"body": body, "requirementKey": requirement_key})


@mcp.tool()
async def list_comments(team_id: str, change_name: str) -> object:
    """The review thread on a change, oldest first."""
    return await _get(f"/teams/{team_id}/changes/{change_name}/comments")


@mcp.tool()
async def requirement_history(team_id: str, key: str) -> object:
    """Revisions of a requirement, newest first, each with a diff and the write that caused it."""
    return await _get(f"/teams/{team_id}/requirements/{key}/history")


def main() -> None:
    """Console entrypoint (stdio transport), exposed as `cognivio-mcp`."""
    mcp.run()


if __name__ == "__main__":
    main()
