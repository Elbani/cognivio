"""Remote MCP endpoint (Streamable HTTP), the zero-local-setup connector.

Coding tools connect to `https://<host>/mcp` with `Authorization: Bearer ak_…` and get
the same tools as the local stdio connector, with no `uv`/`pipx`/PATH on their machine.

It runs *inside* this FastAPI app and reuses the `/api/v1` handlers directly (no HTTP
loopback). Auth is per-request: an ASGI shim validates the Bearer key, stashes the
resolved AgentContext in a contextvar, and the tools read it. `check_drift` is exposed
here too, the remote version is backed by the server-side repo connection (a read-only
Git token), so it needs no local filesystem; the stdio connector's `check_drift` instead
diffs the user's working tree.
"""

from __future__ import annotations

import contextlib
import functools
import json
from contextvars import ContextVar

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel
from starlette.routing import Route

from app.api.agent import (
    AgentContext,
    agent_rule_payload as _agent_rule_payload,
    context_pack as _context,
    create_memory as _create,
    delete_memory as _delete,
    get_map as _get_map,
    get_memory as _get_memory,
    knowledge_gaps as _gaps,
    list_teams as _list_teams,
    project_docs_plan as _pd_plan,
    publish_project_docs as _pd_publish,
    related_memories as _related,
    resolve_api_key,
    search_memories as _search,
    seed_plan as _seed_plan,
    submit_feedback as _feedback,
    verify_memory as _verify,
    team_drift as _drift,
    whoami as _whoami,
)
from app.api.project_docs import ProjectDocsPublishIn
from app.api.review_comments import (
    agent_review_comments as _review_list,
    agent_settle_review_comment as _review_settle,
)
from app.db.database import get_db
from app.specs.gate import any_spec_project, spec_on_agent
from app.models.enums import MemoryType
from app.specs.agent_api import (
    QuestionIn,
    QuestionsIn,
    TaskActionIn,
    TaskIn,
    AgentCommentIn,
    add_comment as _spec_comment,
    add_task as _spec_add_task,
    analyze_change as _spec_analyze,
    list_comments as _spec_comments,
    requirement_history as _spec_history,
    draft_plan as _spec_draft_plan,
    export_specs as _spec_export,
    extract_plan as _spec_extract_plan,
    test_results as _spec_test_results,
    ask_questions as _spec_ask,
    get_requirement as _spec_get,
    import_specs as _spec_import,
    list_changes as _spec_changes,
    list_questions as _spec_questions,
    list_reconciliations as _spec_recons,
    list_requirements as _spec_list,
    list_tasks as _spec_tasks,
    propose_change as _spec_propose,
    record_verification as _spec_record,
    spec_coverage as _spec_coverage,
    spec_report as _spec_report,
    task_action as _spec_task_action,
    verify_plan as _spec_verify_plan,
)
from app.specs.models import (
    ChangeProposeIn,
    ChangeRequirementIn,
    SpecFile,
    SpecImportIn,
    TestResultIn,
    TestResultsIn,
    VerificationIn,
    VerificationRef,
    VerificationResult,
)
from app.models.schemas import MemoryCreate, MemoryFeedback, MemoryVerify, ReviewCommentSettle

# Per-request auth context, set by the ASGI shim before the tool runs.
_agent_ctx: ContextVar[AgentContext | None] = ContextVar("mcp_agent_ctx", default=None)

# DNS-rebinding (Host-header) protection defaults to localhost-only, that's meant for
# local stdio dev servers and would 421 a real deployed domain. This endpoint is a public,
# Bearer-authenticated API reached at arbitrary hostnames, so we turn it off here; auth +
# TLS + CORS are the real controls.
mcp = FastMCP(
    "cognivio",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def _ctx() -> AgentContext:
    ctx = _agent_ctx.get()
    if ctx is None:  # the ASGI shim rejects unauthenticated requests before this runs
        raise RuntimeError("Not authenticated")
    return ctx


def _dump(result: object) -> object:
    if result is None:
        return {"ok": True}
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    if isinstance(result, list):
        return [r.model_dump(mode="json") if isinstance(r, BaseModel) else r for r in result]
    return result


def _spec_tool(fn):
    """Register a spec tool that is refused for a project with the switch off. These tools
    call the route functions directly, so the routes' own check does not run. All of them
    take `team_id` first."""
    @functools.wraps(fn)
    async def checked(team_id: str, *args, **kwargs):
        await spec_on_agent(team_id, _ctx(), get_db())
        return await fn(team_id, *args, **kwargs)

    return mcp.tool()(checked)


# --- Tools (same surface as the stdio connector; check_drift here is server-side) ---


@mcp.tool()
async def prime_context(query: str, limit: int = 6, files: list[str] | None = None) -> object:
    """START HERE. One call that returns everything you need to begin a task: the
    knowledge-base index map(s) plus the most relevant docs (as excerpts, with their
    file/class pointers and [[links]]) for your query. Prefer this over
    list_teams/read_map/search_memory/get_memory chains. Pass a short task description."""
    return _dump(await _context(ctx=_ctx(), db=get_db(), q=query, limit=limit, files=",".join(files or [])))


@mcp.tool()
async def whoami() -> object:
    """Identify which organization this API key belongs to and what it can do."""
    return _dump(await _whoami(ctx=_ctx(), db=get_db()))


@mcp.tool()
async def list_teams() -> object:
    """List the teams whose memory this key can read."""
    return _dump(await _list_teams(ctx=_ctx(), db=get_db()))


@mcp.tool()
async def read_map(team_id: str) -> object:
    """Read a team's map FIRST to orient yourself. Returns the map memory plus the full
    graph of memories (nodes) and links (edges) so you can skip blind exploration."""
    return _dump(await _get_map(team_id=team_id, ctx=_ctx(), db=get_db()))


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
    mt = MemoryType(type) if type else None
    return _dump(
        await _search(
            team_id=team_id, ctx=_ctx(), db=get_db(),
            q=query or None, type=mt, tag=tag, status_=None, limit=limit,
        )
    )


@mcp.tool()
async def get_memory(memory_id: str) -> object:
    """Fetch one memory in full, including its Markdown content and links."""
    return _dump(await _get_memory(memory_id=memory_id, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def get_related(memory_id: str) -> object:
    """Get memories linked to or from this one (its neighbors in the graph)."""
    return _dump(await _related(memory_id=memory_id, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def mark_helpful(
    memory_id: str, helpful: bool = True, note: str | None = None,
) -> object:
    """Tell the KB whether a doc you read actually helped with the task. Helpful docs
    rank higher in future prime_context results; ones marked unhelpful sink and surface
    in the low-signal report. Call this after acting on a doc to keep retrieval sharp."""
    payload = MemoryFeedback(helpful=helpful, note=note)
    return _dump(await _feedback(memory_id=memory_id, payload=payload, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def verify_memory(
    memory_id: str, checked_files: list[str] | None = None, outcome: str = "current", note: str | None = None,
) -> object:
    """Settle a doc that prime_context marked `needsReview`, after you have read the code
    it describes. outcome="current": the doc is still accurate; list the repo files you
    read in checked_files (every file in the doc's `changedFiles` is required).
    outcome="deprecated": what it describes no longer exists. If the doc is out of date,
    do not call this: fix it with write_memory using the same title instead."""
    payload = MemoryVerify(checkedFiles=checked_files or [], outcome=outcome, note=note)
    return _dump(await _verify(memory_id=memory_id, payload=payload, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def review_feedback(team_id: str, limit: int = 10, path: str | None = None) -> object:
    """Review comments from merged pull requests that are waiting to be turned into
    lessons, with instructions. Call it when prime_context returns `reviewFeedback`, once
    your task is done. Pass `path` to get only comments on files under a directory."""
    return _dump(await _review_list(team_id=team_id, ctx=_ctx(), db=get_db(), limit=limit, path=path))


@mcp.tool()
async def settle_review_comment(
    comment_id: str, outcome: str, memory_id: str | None = None, note: str | None = None,
) -> object:
    """Say what became of a review comment from review_feedback. outcome="captured": a
    doc now holds its rule; pass that doc's id as memory_id (write or update the doc with
    write_memory first). outcome="dismissed": it holds no rule that applies beyond its
    pull request."""
    payload = ReviewCommentSettle(outcome=outcome, memoryId=memory_id, note=note)
    return _dump(await _review_settle(comment_id=comment_id, payload=payload, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def write_memory(
    team_id: str,
    title: str,
    content: str,
    type: str = "lesson",
    tags: list[str] | None = None,
) -> object:
    """Write a memory to the team (requires a memory:write key). Safe to re-run: writing
    an existing title UPDATES that doc instead of creating a duplicate (upsert by title).
    Reference other memories in the content with [[Their Title]]."""
    payload = MemoryCreate(title=title, content=content, type=MemoryType(type), tags=tags or [])
    return _dump(await _create(team_id=team_id, payload=payload, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def delete_memory(memory_id: str) -> object:
    """Trash a memory by id, remove a DUPLICATE or OBSOLETE doc (requires memory:write).
    Soft delete: removed from results but restorable in the UI."""
    await _delete(memory_id=memory_id, ctx=_ctx(), db=get_db())
    return {"ok": True, "deleted": memory_id}


@mcp.tool()
async def knowledge_gaps(days: int = 30, limit: int = 20) -> object:
    """List queries agents searched for but the KB had nothing for, a backlog of docs
    worth writing. Useful for maintaining the knowledge base."""
    return _dump(await _gaps(ctx=_ctx(), db=get_db(), days=days, limit=limit))


@mcp.tool()
async def setup_rule(tool: str = "cursor") -> object:
    """Return the always-on rule file to install so this agent uses Cognivio on EVERY
    task (prime_context before, write_memory after), not just the first. `tool` is your
    editor: 'claude', 'cursor', or 'codex'. Write the returned `path` with the returned
    `content` VERBATIM (create parent dirs); for CLAUDE.md / AGENTS.md (`append: true`)
    add it as a new section rather than overwriting. This replaces manual copy-paste and
    gets the per-editor format right. Cursor needs `alwaysApply: true` frontmatter to
    load every turn, which is the usual reason the rule silently stops working."""
    try:
        return _agent_rule_payload(tool)
    except ValueError as e:
        return {"error": str(e)}


@mcp.tool()
async def check_drift(team_id: str) -> object:
    """List docs that have DRIFTED, they cite a repo file whose last commit is newer than
    the doc's last verification, so the doc may be out of date. For each, read the changed
    file(s) and call write_memory with the SAME title to refresh the doc (updates in place
    and re-verifies). Returns an empty list if no repo is connected or nothing drifted."""
    return _dump(await _drift(team_id=team_id, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def plan_project_docs(team_id: str) -> object:
    """Call this FIRST when asked to write or update the project's DEVELOPER DOCUMENTATION, a
    human-facing handbook (Overview, Architecture, Setup, …) kept SEPARATE from the agent
    knowledge base and never used in retrieval. Returns the recommended section outline, the
    sections that already exist, and (if a repo is connected) the least-documented areas. Then
    scan the repo and publish with write_project_docs."""
    return _dump(await _pd_plan(team_id=team_id, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def write_project_docs(team_id: str, summary: str, sections: list[dict]) -> object:
    """Publish the project's developer documentation as a new VERSION snapshot (requires a
    memory:write key). `sections` is a list of {slug, title, order, content}, content in
    Markdown; send the COMPLETE handbook each time, re-publishing archives the prior version
    and keeps history. This documentation is for humans and is never used in agent retrieval."""
    payload = ProjectDocsPublishIn(summary=summary, sections=sections)
    return _dump(await _pd_publish(team_id=team_id, payload=payload, ctx=_ctx(), db=get_db()))


@mcp.tool()
async def seed_plan(team_id: str) -> object:
    """Call this FIRST when asked to initialize or seed a team's knowledge base. Returns a
    concrete plan, existing docs (don't duplicate), undocumented repo areas, whether writes
    are held for review, and the exact ordered steps. Then scan the repo and write the docs
    via write_memory in the order it gives."""
    return _dump(await _seed_plan(team_id=team_id, ctx=_ctx(), db=get_db()))


# --- Spec layer (app/specs): requirements, changes, verification ---


@_spec_tool
async def import_specs(team_id: str, files: list[dict], source: str | None = None) -> object:
    """Import the repo's spec files into the requirement store (requires spec:write).
    `files` is a list of {path, content} read from the repo: OpenSpec (openspec/specs/*/spec.md
    and openspec/changes/*/...), Spec Kit (specs/<feature>/spec.md, tasks.md), Kiro
    (.kiro/specs/<name>/requirements.md, tasks.md), the SDD book layout (.ai/sdd/specs/<NNN-feature>/requirements.md, tasks.md, .status), or any markdown with '### Requirement:'
    sections. Idempotent: re-importing updates in place and retires requirements that
    disappeared. Run it when onboarding a repo and again whenever spec files change."""
    payload = SpecImportIn(files=[SpecFile(**f) for f in files], source=source)
    return _dump(await _spec_import(team_id=team_id, payload=payload, ctx=_ctx(), db=get_db()))


@_spec_tool
async def list_requirements(
    team_id: str, query: str | None = None, status: str | None = None,
    group: str | None = None, verdict: str | None = None, limit: int = 50,
) -> object:
    """Browse the team's requirements. Filter by free text, status (active | proposed |
    removed), group (the capability / feature), or last verdict (satisfied | contradicted |
    unclear | none). Each has a stable key like 'auth/FR-003' or 'cli-init/progress-indicators'."""
    return _dump(await _spec_list(
        team_id=team_id, ctx=_ctx(), db=get_db(), q=query, status_=status, group=group,
        verdict=verdict, limit=limit, offset=0,
    ))


@_spec_tool
async def get_requirement(team_id: str, key: str) -> object:
    """One requirement in full: statement, acceptance criteria, scenarios, cited files, and
    its recent verification evidence."""
    return _dump(await _spec_get(team_id=team_id, key=key, ctx=_ctx(), db=get_db()))


@_spec_tool
async def verify_plan(
    team_id: str, changed_files: list[str], description: str = "", change_name: str | None = None,
) -> object:
    """CALL BEFORE OPENING A PR. Returns the requirements this diff must be checked against:
    every requirement that cites one of `changed_files`, plus the most relevant others for
    `description`, each with its acceptance criteria and the verdict protocol. Then judge each
    one against the diff and post the verdicts with record_verification.
    When the diff implements a spec change, pass its name as `change_name`: all of its
    requirements are then in the plan, including new ones that cite no files yet."""
    return _dump(await _spec_verify_plan(
        team_id=team_id, ctx=_ctx(), db=get_db(), files=",".join(changed_files), q=description, limit=20, change=change_name,
    ))


@_spec_tool
async def record_verification(
    team_id: str, results: list[dict], changed_files: list[str] | None = None,
    pr: str | None = None, commit: str | None = None, branch: str | None = None,
) -> object:
    """Store per-requirement verdicts for a diff (requires spec:write). `results` is a list
    of {key, verdict, criterion?, evidence?, files?} where verdict is 'satisfied',
    'contradicted', or 'unclear'. Pass ALL changed files so requirements you did not assess
    are reported as uncovered rather than silently skipped. Returns a summary to put in the
    PR description and the next step for any contradiction."""
    payload = VerificationIn(
        ref=VerificationRef(pr=pr, commit=commit, branch=branch),
        results=[VerificationResult(**r) for r in results],
        changedFiles=changed_files or [],
    )
    return _dump(await _spec_record(team_id=team_id, payload=payload, ctx=_ctx(), db=get_db()))


@_spec_tool
async def spec_coverage(team_id: str) -> object:
    """How much of the spec has been verified: requirement counts by status and last verdict,
    per-group coverage (least verified first), and change counts."""
    return _dump(await _spec_coverage(team_id=team_id, ctx=_ctx(), db=get_db()))


@_spec_tool
async def spec_report(team_id: str, days: int = 30) -> object:
    """The loop's health: verdicts per PR, flag accept rate (precision of contradictions),
    requirements changed, never verified, currently contradicted, changes merged, open work."""
    return _dump(await _spec_report(team_id=team_id, ctx=_ctx(), db=get_db(), days=days))


@_spec_tool
async def propose_change(
    team_id: str, name: str, title: str, summary: str = "",
    requirements: list[dict] | None = None, tasks: list[str] | None = None, design: str | None = None,
    non_goals: list[str] | None = None,
) -> object:
    """Propose a change to the spec (requires spec:write): a named bundle of requirement
    deltas plus tasks. `requirements` is a list of {title, statement, criteria: [..], delta:
    'added'|'modified'|'removed', key?, group?, nonGoals?: [..]}. `non_goals` lists what the change explicitly does NOT do; agents that prime on these requirements are told not to build them. Use 'modified' with an existing key when the
    code turned out to be right and the spec needs to follow it; 'added' for new behavior.
    Added requirements become 'proposed' immediately so they can be verified against."""
    payload = ChangeProposeIn(
        name=name, title=title, summary=summary, design=design, tasks=tasks or [], nonGoals=non_goals or [],
        requirements=[ChangeRequirementIn(**r) for r in (requirements or [])],
    )
    return _dump(await _spec_propose(team_id=team_id, payload=payload, ctx=_ctx(), db=get_db()))


@_spec_tool
async def list_changes(team_id: str, status: str | None = None) -> object:
    """List proposed / in-progress / merged / archived changes with their requirement deltas,
    tasks, and linked PRs."""
    return _dump(await _spec_changes(team_id=team_id, ctx=_ctx(), db=get_db(), status_=status))


@_spec_tool
async def analyze_change(team_id: str, change_name: str) -> object:
    """CHALLENGE A CHANGE BEFORE WRITING CODE. Returns its requirement deltas, the baseline
    text they modify, deterministic lint findings (missing criteria, vague words, unresolved
    markers, weak modals, no file pointers), and the questions already asked. Then write the
    clarifying questions a product owner must answer and post them with ask_questions."""
    return _dump(await _spec_analyze(team_id=team_id, name=change_name, ctx=_ctx(), db=get_db()))


@_spec_tool
async def ask_questions(team_id: str, questions: list[dict]) -> object:
    """Post clarifying questions for a human to answer (requires spec:write). Each item is
    {question, options?: [..], changeName?, requirementKey?}. Keep each to one decision with
    2 to 4 concrete options. Duplicates of an existing question on the same change are
    skipped. Poll list_questions(status='answered') before implementing."""
    payload = QuestionsIn(questions=[QuestionIn(**q) for q in questions])
    return _dump(await _spec_ask(team_id=team_id, payload=payload, ctx=_ctx(), db=get_db()))


@_spec_tool
async def list_questions(team_id: str, status: str | None = None, change_name: str | None = None) -> object:
    """Clarifying questions and their answers. status: open | answered | dismissed."""
    return _dump(await _spec_questions(team_id=team_id, ctx=_ctx(), db=get_db(), status_=status, change=change_name))


@_spec_tool
async def list_tasks(team_id: str, open_only: bool = True, kind: str | None = None) -> object:
    """Tasks across live changes, corrective ones first (a reviewer decided the spec is right
    and the code must change). kind: plan | corrective. Claim one with claim_task before
    working on it."""
    return _dump(await _spec_tasks(team_id=team_id, ctx=_ctx(), db=get_db(), open=open_only, kind=kind))


@_spec_tool
async def add_task(team_id: str, change_name: str, text: str, requirement_keys: list[str] | None = None, kind: str = "plan") -> object:
    """Add a task to a change (requires spec:write). Cite the requirement keys it
    implements so completion can be checked against them."""
    payload = TaskIn(text=text, requirementKeys=requirement_keys or [], kind=kind)
    return _dump(await _spec_add_task(team_id=team_id, name=change_name, payload=payload, ctx=_ctx(), db=get_db()))


@_spec_tool
async def claim_task(team_id: str, change_name: str, task_id: str) -> object:
    """Claim a task before working on it (requires spec:write) so parallel agents do not
    collide. Refused with the holder's name if someone else holds it."""
    return _dump(await _spec_task_action(team_id=team_id, name=change_name, task_id=task_id, payload=TaskActionIn(action="claim"), ctx=_ctx(), db=get_db()))


@_spec_tool
async def complete_task(team_id: str, change_name: str, task_id: str, note: str | None = None) -> object:
    """Mark a task done (requires spec:write). Do this only after verify_plan and
    record_verification show its requirements satisfied. `note` is a one-line summary."""
    return _dump(await _spec_task_action(team_id=team_id, name=change_name, task_id=task_id, payload=TaskActionIn(action="complete", note=note), ctx=_ctx(), db=get_db()))


@_spec_tool
async def release_task(team_id: str, change_name: str, task_id: str, note: str | None = None) -> object:
    """Hand a claimed task back unfinished (requires spec:write), with a note on where it stands."""
    return _dump(await _spec_task_action(team_id=team_id, name=change_name, task_id=task_id, payload=TaskActionIn(action="release", note=note), ctx=_ctx(), db=get_db()))


@_spec_tool
async def open_reconciliations(team_id: str) -> object:
    """Contradictions awaiting a human decision (code is right, or spec is right). Read-only
    for agents: surface them to the user, never resolve them yourself."""
    return _dump(await _spec_recons(team_id=team_id, ctx=_ctx(), db=get_db(), status_="open"))


@_spec_tool
async def draft_change(team_id: str, description: str, group: str | None = None) -> object:
    """DRAFT A SPEC CHANGE FROM A DESCRIPTION. Returns the related existing requirements
    (modify them rather than duplicate), the writing rules, and the calls to make. You do the
    drafting, then call propose_change and ask_questions as the protocol says. Use this when
    the user describes a feature and no requirements exist for it yet."""
    return _dump(await _spec_draft_plan(team_id=team_id, ctx=_ctx(), db=get_db(), description=description, group=group))


@_spec_tool
async def extract_requirements(team_id: str) -> object:
    """BOOTSTRAP A REPO THAT HAS NO SPECS. Returns the protocol for turning the README, docs,
    and tests into candidate requirements, and what already exists. Read the files, then
    propose_change once (name 'extracted-requirements') and ask_questions for ambiguities."""
    return _dump(await _spec_extract_plan(team_id=team_id, ctx=_ctx(), db=get_db()))


@_spec_tool
async def export_specs(team_id: str, format: str = "openspec") -> object:
    """Get the live spec as files to write into the repo (OpenSpec layout by default, or
    'markdown'), so the repository stays the source of truth after edits made in the app.
    Write each file at its path and commit."""
    return _dump(await _spec_export(team_id=team_id, ctx=_ctx(), db=get_db(), format=format))


@_spec_tool
async def record_test_results(
    team_id: str, results: list[dict], changed_files: list[str] | None = None,
    pr: str | None = None, commit: str | None = None, branch: str | None = None,
) -> object:
    """Post test outcomes as evidence (requires spec:write). `results` is a list of {test,
    status: passed|failed|skipped, message?}. Tests map to requirements through the
    requirement's cited tests or a requirement key in the test name, e.g.
    test_expiry[auth/session-expiry]. Recorded as actor 'ci'."""
    payload = TestResultsIn(
        ref=VerificationRef(pr=pr, commit=commit, branch=branch),
        results=[TestResultIn(**r) for r in results], changedFiles=changed_files or [],
    )
    return _dump(await _spec_test_results(team_id=team_id, payload=payload, ctx=_ctx(), db=get_db()))


@_spec_tool
async def comment_on_change(team_id: str, change_name: str, body: str, requirement_key: str | None = None) -> object:
    """Leave a review comment on a change (requires spec:write): a concern, a finding from
    implementation, or a note for the reviewer. Optionally tied to one requirement key."""
    return _dump(await _spec_comment(team_id=team_id, name=change_name, payload=AgentCommentIn(body=body, requirementKey=requirement_key), ctx=_ctx(), db=get_db()))


@_spec_tool
async def list_comments(team_id: str, change_name: str) -> object:
    """The review thread on a change, oldest first."""
    return _dump(await _spec_comments(team_id=team_id, name=change_name, ctx=_ctx(), db=get_db()))


@_spec_tool
async def requirement_history(team_id: str, key: str) -> object:
    """Revisions of a requirement, newest first, each with a diff to the state that followed
    and the write that caused it (import, edit, merge, reconcile, remove)."""
    return _dump(await _spec_history(team_id=team_id, key=key, ctx=_ctx(), db=get_db()))


# --- ASGI plumbing: Bearer auth + Streamable HTTP, mounted at /mcp ---

# Create the session manager (lazily built by this call); started in mcp_lifespan().
_ = mcp.streamable_http_app()

_UNAUTH = json.dumps(
    {"error": "Missing or invalid API key. Send 'Authorization: Bearer ak_…'."}
).encode()


# Spec driven development is a per-project switch (app/specs/gate.py). A key that cannot
# reach a project with the switch on is not shown these tools at all, so a team that
# only uses the knowledge base does not pay for 25 tool descriptions in every session.
SPEC_TOOLS = frozenset({"import_specs", "list_requirements", "get_requirement", "verify_plan", "record_verification", "spec_coverage", "spec_report", "propose_change", "list_changes", "analyze_change", "ask_questions", "list_questions", "list_tasks", "add_task", "claim_task", "complete_task", "release_task", "open_reconciliations", "draft_change", "extract_requirements", "export_specs", "record_test_results", "comment_on_change", "list_comments", "requirement_history"})


async def _list_tools_for_key() -> list:
    tools = await mcp.list_tools()
    ctx = _agent_ctx.get()
    if ctx is not None and await any_spec_project(get_db(), ctx):
        return tools
    return [t for t in tools if t.name not in SPEC_TOOLS]


try:
    # Replaces FastMCP's own handler. `_mcp_server` is not public API, so if a library
    # update moves it the app must still start: every tool is then listed to every key,
    # and the routes keep refusing spec calls for a project with the switch off.
    mcp._mcp_server.list_tools()(_list_tools_for_key)
except Exception:  # noqa: BLE001
    import logging

    logging.getLogger(__name__).warning("Could not filter the MCP tool list per key; listing all tools.")



class _McpEndpoint:
    """ASGI app: authenticate the Bearer key, stash the AgentContext, then hand off to
    the MCP Streamable-HTTP session manager."""

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await mcp.session_manager.handle_request(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode()
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        ctx = await resolve_api_key(get_db(), token) if token else None
        if ctx is None:
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="cognivio"'),
                ],
            })
            await send({"type": "http.response.body", "body": _UNAUTH})
            return
        reset = _agent_ctx.set(ctx)
        try:
            await mcp.session_manager.handle_request(scope, receive, send)
        finally:
            _agent_ctx.reset(reset)


def mcp_route() -> Route:
    """Exact-path route at /mcp (no trailing-slash redirect). Add before the SPA catch-all."""
    return Route("/mcp", _McpEndpoint(), methods=["GET", "POST", "DELETE"])


@contextlib.asynccontextmanager
async def mcp_lifespan():
    """Runs the Streamable-HTTP session manager; compose into the app lifespan."""
    async with mcp.session_manager.run():
        yield
