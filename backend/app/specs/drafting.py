"""Spec authoring with a model: draft a change from a description, or extract candidate
requirements from an existing repository.

Two paths, same output shape. With an org model key the server drafts directly (this
module). Without one, the endpoints return the drafting protocol so the user's coding
agent does the same job through MCP: the agent reads context, drafts, and calls
propose_change and ask_questions. Either way a person reviews before anything becomes
a live requirement: drafts land as a proposed change.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.security import decrypt_secret
from app.specs import service
from app.specs.models import ChangeProposeIn, ChangeRequirementIn
from app.specs.verifier import DEFAULT_MODEL, org_llm_config
from app.utils import slugify

DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "design": {"type": "string"},
        "requirements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "group": {"type": "string"},
                    "title": {"type": "string"},
                    "statement": {"type": "string"},
                    "criteria": {"type": "array", "items": {"type": "string"}},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "delta": {"type": "string", "enum": ["added", "modified"]},
                    "key": {"type": "string"},
                },
                "required": ["group", "title", "statement", "criteria", "files", "delta", "key"],
                "additionalProperties": False,
            },
        },
        "tasks": {"type": "array", "items": {"type": "string"}},
        "nonGoals": {"type": "array", "items": {"type": "string"}},
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}}},
                "required": ["question", "options"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["title", "summary", "design", "requirements", "tasks", "nonGoals", "questions"],
    "additionalProperties": False,
}

DRAFT_RULES = (
    "Write requirements a reviewer can verify against a diff. Each requirement: one SHALL "
    "statement, 1 to 4 acceptance criteria in WHEN <event> THEN <observable result> form with "
    "numbers where a limit exists, and the repo file paths that will implement it when known. "
    "Use 'modified' with the existing key when you are changing a requirement that already "
    "exists; otherwise 'added' with key '' (the server assigns one). Group by capability using "
    "short lowercase slugs. Tasks are concrete implementation steps, in order. Questions are "
    "the decisions a product owner must make that you could not resolve from the input; give "
    "2 to 4 concrete options each. Do not invent behavior the input does not imply: turn it "
    "into a question instead. Design is a short markdown note on approach, or empty. nonGoals lists "
    "2 to 6 things this change deliberately does not do (adjacent features, edge cases out of scope); "
    "an agent reading the spec is told not to build them."
)

AGENT_DRAFT_PROTOCOL = (
    "Draft this change yourself, then post it. 1) Read `existingRequirements` so you modify "
    "rather than duplicate. 2) Write requirements per the rules in `rules`. 3) Call "
    "propose_change(team_id, name, title, summary, requirements, tasks, design). 4) Call "
    "ask_questions(team_id, questions, changeName=name) for every open decision. 5) Tell the "
    "user the change is proposed and needs review in Changes."
)

AGENT_EXTRACT_PROTOCOL = (
    "Extract candidate requirements from this repository yourself, then post them as ONE "
    "proposed change named 'extracted-requirements'. Read the README, the top-level layout, and "
    "the test files (test names and assertions are the best source of intended behavior). Write "
    "one requirement per behavior a test or a documented feature guarantees, grouped by area, "
    "each with criteria in WHEN/THEN form and the implementing file paths. Do not describe how "
    "the code works; describe what it must do. Call propose_change once with all of them, then "
    "ask_questions for anything the code leaves ambiguous. Tell the user to review them in "
    "Changes and mark the change merged to make them live."
)


def _render_existing(reqs: list[dict]) -> str:
    if not reqs:
        return "(none yet)"
    lines = []
    for r in reqs:
        crit = "; ".join(r.get("criteria", [])[:4])
        lines.append(f"- {r['key']} [{r.get('status')}] {r.get('title')}: {r.get('statement')} | criteria: {crit}")
    return "\n".join(lines)


async def existing_context(db: AsyncIOMotorDatabase, team_id: str, org_id: str, description: str, limit: int = 20) -> list[dict]:
    """Requirements most related to the description, so drafts modify instead of duplicate."""
    rel = await service.relevant_requirements(db, team_id, org_id, description, [], limit)
    keys = {r["key"] for r in rel}
    out = [r for r in rel]
    # Also include the whole group if the description names one existing group.
    async for r in db.requirements.find({"teamId": team_id, "status": {"$ne": "removed"}}).limit(200):
        if r["key"] not in keys and r.get("group", "") and r["group"] in description.lower():
            out.append(service.requirement_out(r).model_dump(mode="json"))
    return out[:40]


async def _call_model(cfg: dict, system: str, user: str) -> dict:
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=decrypt_secret(cfg["apiKey"]))
    try:
        response = await client.messages.create(
            model=cfg.get("model") or DEFAULT_MODEL,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"format": {"type": "json_schema", "schema": DRAFT_SCHEMA}},
        )
    except anthropic.AuthenticationError as e:
        raise RuntimeError("The stored model API key was rejected. Update it in Settings > Repos & checks.") from e
    except anthropic.RateLimitError as e:
        raise RuntimeError("The model provider rate-limited the request. Try again shortly.") from e
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Model provider error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise RuntimeError("Could not reach the model provider.") from e
    if response.stop_reason == "refusal":
        raise RuntimeError("The model declined this request.")
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError("The model returned malformed JSON.") from e


def _normalize_draft(draft: dict, default_group: str | None) -> dict:
    reqs = []
    for r in draft.get("requirements", []):
        group = slugify(r.get("group") or default_group or "spec")
        reqs.append({
            "group": group,
            "title": (r.get("title") or "").strip()[:200] or "Untitled requirement",
            "statement": (r.get("statement") or "").strip(),
            "criteria": [c.strip() for c in r.get("criteria", []) if c and c.strip()][:20],
            "files": [f.strip() for f in r.get("files", []) if f and f.strip()][:20],
            "delta": "modified" if r.get("delta") == "modified" and r.get("key") else "added",
            "key": (r.get("key") or "").strip() or None,
        })
    return {
        "title": (draft.get("title") or "Untitled change").strip()[:200],
        "summary": (draft.get("summary") or "").strip(),
        "design": (draft.get("design") or "").strip() or None,
        "requirements": reqs,
        "tasks": [t.strip() for t in draft.get("tasks", []) if t and t.strip()][:50],
        "questions": [
            {"question": q.get("question", "").strip(), "options": [o.strip() for o in q.get("options", []) if o and o.strip()][:6]}
            for q in draft.get("questions", []) if q.get("question", "").strip()
        ][:30],
    }


async def draft_change(db: AsyncIOMotorDatabase, org_id: str, team_id: str, description: str, group: str | None) -> dict:
    """Draft a change from a description with the org's model key. Raises RuntimeError with
    a user-facing message when no key is configured or the model call fails."""
    cfg = await org_llm_config(db, org_id)
    if cfg is None:
        raise RuntimeError("No model key configured. Add one in Settings > Repos & checks, or paste the agent prompt into your coding agent.")
    existing = await existing_context(db, team_id, org_id, description)
    user = (
        f"## Change to draft\n\n{description.strip()}\n\n"
        f"## Default group\n\n{group or '(choose per requirement)'}\n\n"
        f"## Existing requirements (modify these when relevant, do not duplicate)\n\n{_render_existing(existing)}"
    )
    raw = await _call_model(cfg, DRAFT_RULES, user)
    return _normalize_draft(raw, group)


def _render_files(files: list[dict], budget: int = 120_000) -> str:
    parts = []
    used = 0
    for f in files:
        content = f.get("content") or ""
        cap = max(2000, budget // max(1, len(files)))
        if len(content) > cap:
            content = content[:cap] + f"\n... ({len(f.get('content') or '') - cap} chars truncated)"
        parts.append(f"--- {f['path']}\n{content}")
        used += len(content)
        if used > budget:
            parts.append("... remaining files omitted for length")
            break
    return "\n\n".join(parts)


_TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec|specs)/|[._-](test|spec)\.[a-z]+$|^test_[^/]+\.py$|(^|/)test_[^/]+\.py$", re.I)
_DOC_RE = re.compile(r"(^|/)(readme|architecture|design|docs?/[^/]+)\.(md|rst|txt)$", re.I)


def pick_extraction_files(paths: list[str], max_tests: int = 40, max_docs: int = 8) -> tuple[list[str], list[str]]:
    docs = [p for p in paths if _DOC_RE.search(p)][:max_docs]
    tests = [p for p in paths if _TEST_RE.search(p) and not p.endswith((".png", ".jpg", ".snap", ".lock"))][:max_tests]
    return docs, tests


async def extract_from_repos(db: AsyncIOMotorDatabase, org_id: str, team_id: str, repos: list[dict]) -> dict:
    """Read the connected repos' docs and tests and draft requirements from them."""
    from app.api.repos import repo_cfg
    from app.repo_providers import fetch_file, list_files

    cfg = await org_llm_config(db, org_id)
    if cfg is None:
        raise RuntimeError("No model key configured. Add one in Settings > Repos & checks, or paste the agent prompt into your coding agent.")
    files: list[dict] = []
    tops: set[str] = set()
    for repo in repos:
        rcfg = repo_cfg(repo)
        paths = await list_files(rcfg)
        prefix = f"{repo['projectPath'].split('/')[-1]}/" if len(repos) > 1 else ""
        tops.update(prefix + p.split("/")[0] + ("/" if "/" in p else "") for p in paths)
        docs, tests = pick_extraction_files(paths)
        for p in docs + tests:
            content = await fetch_file(rcfg, p)
            if content:
                files.append({"path": prefix + p, "content": content})
    if not files:
        raise RuntimeError("No README, docs, or test files were found on the default branch to extract from.")
    tree = "\n".join(sorted(tops)[:80])
    existing = [service.requirement_out(r).model_dump(mode="json") async for r in db.requirements.find({"teamId": team_id, "status": {"$ne": "removed"}}).limit(100)]
    user = (
        "## Task\n\nExtract the requirements this repository already satisfies, as a proposed change named "
        "'extracted-requirements'. One requirement per guaranteed behavior, grouped by area. Tests are the "
        "best source; README and docs second. Describe what the system must do, not how the code works.\n\n"
        f"## Repository top level\n\n{tree}\n\n"
        f"## Existing requirements (do not duplicate)\n\n{_render_existing(existing)}\n\n"
        f"## Files\n\n{_render_files(files)}"
    )
    draft = _normalize_draft(await _call_model(cfg, DRAFT_RULES, user), None)
    draft["title"] = draft["title"] or "Extracted requirements"
    draft["sourceFiles"] = [f["path"] for f in files]
    return draft


async def apply_draft(db: AsyncIOMotorDatabase, org_id: str, team_id: str, draft: dict, name: str | None, actor: str, author: str | None = None) -> dict:
    """Turn a draft into a proposed change plus its questions."""
    from app.specs.workflow import ask_questions

    change_name = slugify(name or draft["title"]) or f"change-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}"
    payload = ChangeProposeIn(
        name=change_name,
        title=draft["title"],
        summary=draft["summary"],
        design=draft.get("design"),
        tasks=draft.get("tasks", []),
        nonGoals=[g for g in draft.get("nonGoals", []) if g and g.strip()][:50],
        requirements=[ChangeRequirementIn(
            key=r.get("key"), title=r["title"], statement=r["statement"], criteria=r["criteria"],
            delta=r["delta"], group=r["group"],
        ) for r in draft.get("requirements", [])],
    )
    change = await service.propose_change(db, org_id, team_id, payload, author)
    # Cited files from the draft go on the proposed rows (propose_change derives them from text only).
    for r in draft.get("requirements", []):
        if r.get("files"):
            key = r.get("key") or f"{r['group']}/{slugify(r['title'])}"
            await db.requirements.update_one({"teamId": team_id, "key": key}, {"$addToSet": {"citedPaths": {"$each": r["files"]}}})
    questions = await ask_questions(db, org_id, team_id, [
        {"question": q["question"], "options": q["options"], "changeName": change_name} for q in draft.get("questions", [])
    ], actor=actor)
    return {"change": service.change_out(change).model_dump(mode="json"), "questions": len(questions)}
