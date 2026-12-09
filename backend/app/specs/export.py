"""Write the live spec back out as files, so the repository stays the source of truth.

OpenSpec layout (the most widely used open format, and the one our importer round-trips
best): one spec.md per group with `### Requirement:` blocks and `#### Scenario:` sections,
and one change folder per unmerged change with proposal, tasks, and delta specs. The
generic layout is one markdown file per group with the same requirement blocks.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.specs.models import ChangeStatus, RequirementStatus

_WHEN_THEN = re.compile(r"^\s*(?:WHEN|GIVEN)\b(.*?)\bTHEN\b(.*)$", re.I | re.S)


def _scenario_block(criteria: list[str], scenarios: list[dict]) -> str:
    """Prefer stored scenarios; otherwise turn WHEN/THEN criteria into scenarios and keep
    other criteria as plain bullets under one scenario."""
    out: list[str] = []
    if scenarios:
        for sc in scenarios:
            out.append(f"#### Scenario: {sc.get('title') or 'Scenario'}\n")
            for step in sc.get("steps", []):
                out.append(f"- {_bold_keyword(step)}")
            out.append("")
        return "\n".join(out)
    plain: list[str] = []
    for i, c in enumerate(criteria, 1):
        m = _WHEN_THEN.match(c)
        if m:
            out.append(f"#### Scenario: Criterion {i}\n")
            out.append(f"- **WHEN**{m.group(1).rstrip()}")
            out.append(f"- **THEN**{m.group(2).rstrip()}")
            out.append("")
        else:
            plain.append(c)
    if plain:
        out.append("#### Scenario: Acceptance\n")
        out.extend(f"- {p}" for p in plain)
        out.append("")
    return "\n".join(out)


def _bold_keyword(step: str) -> str:
    return re.sub(r"^(WHEN|THEN|GIVEN|AND|IF)\b", lambda m: f"**{m.group(1)}**", step.strip(), count=1)


def requirement_block(r: dict) -> str:
    lines = [f"### Requirement: {r.get('title') or r['key']}", ""]
    if r.get("statement"):
        lines += [r["statement"].strip(), ""]
    if r.get("citedPaths"):
        lines += ["Files: " + ", ".join(r["citedPaths"]), ""]
    if r.get("citedTests"):
        lines += ["Tests: " + ", ".join(r["citedTests"]), ""]
    if r.get("nonGoals"):
        lines += ["Non-goals: " + "; ".join(r["nonGoals"]), ""]
    block = _scenario_block(r.get("criteria", []), r.get("scenarios", []))
    if block:
        lines.append(block)
    return "\n".join(lines).rstrip() + "\n"


def _group_title(group: str) -> str:
    return group.replace("-", " ").replace("_", " ").title()


async def export_files(db: AsyncIOMotorDatabase, team_id: str, fmt: str = "openspec") -> list[dict]:
    reqs = [r async for r in db.requirements.find({"teamId": team_id, "status": RequirementStatus.active.value}).sort([("group", 1), ("key", 1)])]
    by_group: dict[str, list[dict]] = {}
    for r in reqs:
        by_group.setdefault(r.get("group") or "spec", []).append(r)

    files: list[dict] = []
    for group, rows in by_group.items():
        body = [f"# {_group_title(group)} Specification", "", "## Purpose", "",
                f"Requirements for {_group_title(group).lower()}. Exported from Cognivio on {datetime.now(timezone.utc).date().isoformat()}.", "",
                "## Requirements", ""]
        body += [requirement_block(r) for r in rows]
        path = f"openspec/specs/{group}/spec.md" if fmt == "openspec" else f"specs/{group}.md"
        files.append({"path": path, "content": "\n".join(body)})

    if fmt == "openspec":
        async for c in db.changes.find({"teamId": team_id, "status": {"$in": [ChangeStatus.proposed.value, ChangeStatus.in_progress.value]}}):
            name = c["name"]
            proposal = [f"# Change: {c.get('title') or name}", "", "## Why", "", c.get("summary") or "(no summary)", ""]
            if c.get("prRefs"):
                proposal += ["## Pull requests", ""] + [f"- {p}" for p in c["prRefs"]] + [""]
            files.append({"path": f"openspec/changes/{name}/proposal.md", "content": "\n".join(proposal)})
            tasks = c.get("tasks", [])
            if tasks:
                lines = ["## Tasks", ""] + [f"- [{'x' if t.get('done') else ' '}] {t.get('text', '')}" for t in tasks] + [""]
                files.append({"path": f"openspec/changes/{name}/tasks.md", "content": "\n".join(lines)})
            if c.get("design"):
                files.append({"path": f"openspec/changes/{name}/design.md", "content": c["design"].rstrip() + "\n"})
            deltas_by_group: dict[str, dict[str, list[dict]]] = {}
            for d in c.get("deltas", []):
                g = d.get("group") or (d["key"].split("/")[0] if "/" in d.get("key", "") else "spec")
                deltas_by_group.setdefault(g, {}).setdefault(d.get("delta", "added"), []).append(d)
            for g, kinds in deltas_by_group.items():
                lines = []
                for kind in ("added", "modified", "removed", "renamed"):
                    rows = kinds.get(kind)
                    if not rows:
                        continue
                    lines += [f"## {kind.upper()} Requirements", ""]
                    for d in rows:
                        if kind == "renamed":
                            lines += [f"- FROM: `### Requirement: {d.get('renamedFrom')}`", f"- TO: `### Requirement: {d.get('title')}`", ""]
                            continue
                        lines.append(requirement_block({
                            "key": d["key"], "title": d.get("title"), "statement": d.get("statement"),
                            "criteria": d.get("criteria", []), "scenarios": [],
                        }))
                files.append({"path": f"openspec/changes/{name}/specs/{g}/spec.md", "content": "\n".join(lines)})
    return files


def zip_files(files: list[dict]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.writestr(f["path"], f["content"])
    return buf.getvalue()
