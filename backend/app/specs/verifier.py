"""Server-side verification with the customer's own model key (bring your own key).

The default path is agent-side: the coding agent judges the diff and posts verdicts.
This module is the opt-in alternative for PRs no agent touched (a human-authored PR, a
dependabot bump). It fetches the PR's patches, builds the same verify plan the agent
would get, asks the org's configured model for one verdict per requirement as strict
JSON, and records the result as actor "server". The key is stored encrypted per org
and only ever used from here.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.security import decrypt_secret
from app.specs import service
from app.specs.models import VerificationIn, VerificationRef, VerificationResult, Verdict

logger = logging.getLogger("app.verifier")

DEFAULT_MODEL = "claude-opus-5"
MAX_PATCH_CHARS = 160_000  # keep the prompt well inside context; large PRs are truncated per file

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["satisfied", "contradicted", "unclear"]},
                    "criterion": {"type": "string"},
                    "evidence": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["key", "verdict", "criterion", "evidence", "files"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

SYSTEM = (
    "You verify a code diff against written requirements. For each requirement you are given, "
    "decide whether the diff satisfies every acceptance criterion it touches (satisfied), breaks one "
    "(contradicted), or does not give enough information to tell (unclear). Judge only what the diff "
    "shows; do not assume code you cannot see. Be precise and conservative: a contradiction must name "
    "the criterion and quote or paraphrase the specific hunk. Prefer 'unclear' to guessing. Return one "
    "result per requirement key, and no keys that were not given."
)


async def org_llm_config(db: AsyncIOMotorDatabase, org_id: str) -> dict | None:
    org = await db.organizations.find_one({"_id": org_id}, {"llm": 1})
    cfg = (org or {}).get("llm")
    if not cfg or not cfg.get("apiKey"):
        return None
    return cfg


def _render_requirements(reqs: list[dict]) -> str:
    blocks = []
    for r in reqs:
        crit = "\n".join(f"  - {c}" for c in r.get("criteria", [])) or "  - (no criteria; judge against the statement)"
        files = ", ".join(r.get("citedPaths", [])) or "(none)"
        blocks.append(f"### {r['key']}\nTitle: {r.get('title')}\nStatement: {r.get('statement')}\nCriteria:\n{crit}\nCited files: {files}")
    return "\n\n".join(blocks)


def _render_diff(files: list[dict]) -> str:
    budget = MAX_PATCH_CHARS
    per_file = max(4000, budget // max(1, len(files)))
    parts = []
    for f in files:
        patch = f.get("patch") or "(no textual patch: binary or too large)"
        if len(patch) > per_file:
            patch = patch[:per_file] + f"\n... ({len(f.get('patch') or '') - per_file} chars truncated)"
        parts.append(f"--- {f.get('filename')} ({f.get('status')})\n{patch}")
        budget -= len(patch)
        if budget <= 0:
            parts.append("... remaining files omitted for length")
            break
    return "\n\n".join(parts)


async def judge_diff(cfg: dict, requirements: list[dict], files: list[dict], title: str, body: str) -> list[dict]:
    """Ask the configured model for verdicts. Returns the parsed results list."""
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=decrypt_secret(cfg["apiKey"]))
    model = cfg.get("model") or DEFAULT_MODEL
    user = (
        f"Pull request: {title}\n\n{body or '(no description)'}\n\n"
        f"## Requirements to check\n\n{_render_requirements(requirements)}\n\n"
        f"## Diff\n\n{_render_diff(files)}"
    )
    try:
        response = await client.messages.create(
            model=model,
            max_tokens=16000,
            system=SYSTEM,
            messages=[{"role": "user", "content": user}],
            output_config={"format": {"type": "json_schema", "schema": _SCHEMA}},
        )
    except anthropic.AuthenticationError as e:
        raise RuntimeError("The stored model API key was rejected. Update it in Settings.") from e
    except anthropic.RateLimitError as e:
        raise RuntimeError("The model provider rate-limited the request. Try again shortly.") from e
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Model provider error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise RuntimeError("Could not reach the model provider.") from e
    if response.stop_reason == "refusal":
        raise RuntimeError("The model declined to assess this diff.")
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError("The model returned malformed JSON.") from e
    return list(data.get("results", []))


async def verify_pr_server_side(db: AsyncIOMotorDatabase, org_id: str, team_id: str, link: dict, repo: str, number: int) -> dict:
    """Fetch the PR, build the plan, judge, record, and complete the check run."""
    from app.specs import github_app

    cfg = await org_llm_config(db, org_id)
    if cfg is None:
        raise RuntimeError("No model key configured for this organization.")
    meta = await github_app.pr_meta(link, repo, number)
    files = await github_app.pr_changed_files(link, repo, number)
    paths = [f["filename"] for f in files if f.get("filename")]
    citing = await service.requirements_citing(db, team_id, paths)
    citing_keys = {r["key"] for r in citing}
    relevant = await service.relevant_requirements(db, team_id, org_id, f"{meta.get('title') or ''} {meta.get('body') or ''}", paths, 20)
    plan = [service.requirement_out(r).model_dump(mode="json") for r in citing]
    for item in relevant:
        if item["key"] not in citing_keys and len(plan) < 25:
            plan.append(item)
    pr_ref = f"{repo}#{number}"
    if not plan:
        result = {"recorded": 0, "counts": {}, "uncovered": [], "unknownKeys": [], "evidence": [], "note": "No requirement matched this PR."}
    else:
        results = await judge_diff(cfg, plan, files, meta.get("title") or pr_ref, meta.get("body") or "")
        payload = VerificationIn(
            ref=VerificationRef(pr=pr_ref, commit=(meta.get("head") or {}).get("sha"), branch=(meta.get("head") or {}).get("ref")),
            results=[VerificationResult(
                key=r["key"], verdict=Verdict(r["verdict"]), criterion=r.get("criterion") or None,
                evidence=r.get("evidence") or None, files=[f for f in r.get("files", []) if f][:20],
            ) for r in results if r.get("key")] or [VerificationResult(key=plan[0]["key"], verdict=Verdict.unclear, evidence="Model returned no results")],
            changedFiles=paths,
        )
        result = await service.record_verification(db, org_id, team_id, payload, actor="server", actor_name=f"server:{cfg.get('model') or DEFAULT_MODEL}")
    from app.specs.workflow import list_reconciliations

    recons = [r for r in await list_reconciliations(db, team_id, "open") if (r.get("ref") or {}).get("pr") == pr_ref]
    check = await github_app.complete_check(db, link, repo, number, result.get("evidence", []), result.get("uncovered", []), recons)
    return {**result, "check": check, "plannedRequirements": len(plan), "files": len(files)}
