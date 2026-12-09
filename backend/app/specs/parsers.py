"""Parse spec files a team already has into one normalized requirement shape.

Supported layouts (detected from the file path, so a mixed repo imports cleanly):

- OpenSpec:  openspec/specs/<capability>/spec.md (baseline) and
             openspec/changes/<name>/{proposal,design,tasks}.md plus
             openspec/changes/<name>/specs/<capability>/spec.md (ADDED/MODIFIED/REMOVED deltas).
             openspec/changes/archive/<date>-<name>/... imports as an archived change.
- Spec Kit:  specs/<NNN-feature>/spec.md (FR-xxx bullets, user stories with Given/When/Then
             acceptance scenarios, SC-xxx success criteria) and specs/<feature>/tasks.md.
- Kiro:      .kiro/specs/<name>/requirements.md ("### Requirement N", a **User Story:** line,
             "#### Acceptance Criteria" numbered EARS list) and .kiro/specs/<name>/tasks.md.
- Markdown:  any other .md with "### Requirement: <title>" headings or "- **REQ-xxx**:" bullets.

Nothing here touches the database. Keys are stable across re-imports so the importer can
upsert: they derive from the group (capability / feature dir / spec name) plus the
requirement's own id or slugged title, never from position in the file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.utils import slugify

FORMAT_OPENSPEC = "openspec"
FORMAT_SPECKIT = "speckit"
FORMAT_KIRO = "kiro"
FORMAT_MARKDOWN = "markdown"
FORMAT_SDD = "sdd"  # the Spec-Driven Development book layout: .ai/sdd/specs/NNN-feature/{requirements,design,tasks}.md + .status

DELTA_ADDED = "added"
DELTA_MODIFIED = "modified"
DELTA_REMOVED = "removed"
DELTA_RENAMED = "renamed"

# Path-like tokens a requirement cites (backend/app/api/agent.py). Same shape the
# knowledge-base coverage check uses, so a requirement can be matched to a diff by file.
_PATH_RE = re.compile(r"(?<![\w/])[A-Za-z0-9_][A-Za-z0-9_.\-]*(?:/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,8}")

_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.M)
_CHECKBOX_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+\[( |x|X)\]\s+(.+?)\s*$", re.M)


def clean_path(path: str) -> str:
    """Normalize a repo path: trim whitespace, drop a leading './' or '/', collapse '//'.
    (str.lstrip("./") is wrong for this: it also eats the dot in ".kiro/".)"""
    p = (path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    while "//" in p:
        p = p.replace("//", "/")
    return p


@dataclass
class ParsedRequirement:
    key: str
    title: str
    statement: str
    group: str
    source_path: str
    source_format: str
    criteria: list[str] = field(default_factory=list)
    scenarios: list[dict] = field(default_factory=list)
    kind: str = "functional"  # functional | story | success | nonfunctional
    delta: str | None = None  # None for baseline specs; added/modified/removed/renamed in a change
    change_name: str | None = None
    renamed_from: str | None = None
    non_goals: list[str] = field(default_factory=list)  # what this requirement explicitly does not cover

    @property
    def cited_paths(self) -> list[str]:
        text = " ".join([self.statement, *self.criteria])
        seen: list[str] = []
        for tok in _PATH_RE.findall(text):
            if "://" in tok:
                continue
            cand = clean_path(tok)
            if cand not in seen:
                seen.append(cand)
        return seen


@dataclass
class ParsedChange:
    name: str
    title: str
    source_path: str
    source_format: str
    summary: str = ""
    design: str | None = None
    tasks: list[dict] = field(default_factory=list)
    requirements: list[ParsedRequirement] = field(default_factory=list)
    archived: bool = False
    non_goals: list[str] = field(default_factory=list)  # feature-level "Out of Scope" / "Non-Goals"
    status: str | None = None  # the book's .status token, when present


@dataclass
class ParseResult:
    requirements: list[ParsedRequirement] = field(default_factory=list)
    changes: list[ParsedChange] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


# --- Format detection ---


def detect_format(path: str) -> str | None:
    """Which parser handles this path, or None if it is not a spec file we understand."""
    p = clean_path(path)
    if p.endswith("/.status"):
        parts_ = p.split("/")
        if ".ai" in parts_ and len(parts_[parts_.index(".ai") + 1:]) == 4 and parts_[parts_.index(".ai") + 1] == "sdd":
            return FORMAT_SDD
        return None
    if not p.endswith(".md"):
        return None
    parts = p.split("/")
    if ".ai" in parts:
        i = parts.index(".ai")
        rest = parts[i + 1:]
        if len(rest) == 4 and rest[0] == "sdd" and rest[1] == "specs" and rest[3] in ("requirements.md", "design.md", "tasks.md", "review.md"):
            return FORMAT_SDD
        return None
    if "openspec" in parts:
        i = parts.index("openspec")
        rest = parts[i + 1:]
        if len(rest) >= 2 and rest[0] in ("specs", "changes"):
            return FORMAT_OPENSPEC
        return None
    if ".kiro" in parts:
        i = parts.index(".kiro")
        rest = parts[i + 1:]
        if len(rest) == 3 and rest[0] == "specs" and rest[2] in ("requirements.md", "tasks.md", "design.md", "bugfix.md"):
            return FORMAT_KIRO
        return None
    if "specs" in parts:
        i = parts.index("specs")
        rest = parts[i + 1:]
        if len(rest) == 2 and rest[1] in ("spec.md", "tasks.md", "plan.md"):
            return FORMAT_SPECKIT
    return FORMAT_MARKDOWN


# --- Shared helpers ---


def _sections(text: str, level: int) -> list[tuple[str, str]]:
    """Split markdown into (heading, body) at exactly `level` hashes. Text before the
    first heading is returned under an empty heading."""
    pattern = re.compile(rf"^{'#' * level}(?!#)\s+(.+?)\s*$", re.M)
    matches = list(pattern.finditer(text))
    out: list[tuple[str, str]] = []
    if not matches:
        return [("", text)]
    if matches[0].start() > 0:
        out.append(("", text[: matches[0].start()]))
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        out.append((m.group(1).strip(), text[m.end():end]))
    return out


def _first_paragraph(body: str) -> str:
    for block in re.split(r"\n\s*\n", body.strip()):
        block = block.strip()
        if block and not block.startswith("#") and not block.startswith("<!--"):
            return " ".join(block.split())
    return ""


def _bullets(body: str) -> list[str]:
    items: list[str] = []
    for line in body.splitlines():
        m = re.match(r"^\s*(?:[-*]|\d+[.)])\s+(.+?)\s*$", line)
        if m:
            items.append(m.group(1))
    return items


def _strip_md(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text).strip()


def _tasks(text: str) -> list[dict]:
    return [{"text": _strip_md(m.group(2)), "done": m.group(1).lower() == "x"} for m in _CHECKBOX_RE.finditer(text)]


def _title_of(text: str, fallback: str) -> str:
    m = _H1_RE.search(text)
    return m.group(1).strip() if m else fallback


# --- OpenSpec ---


def _openspec_requirement_blocks(body: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    for heading, sub in _sections(body, 3):
        m = re.match(r"^Requirement:\s*(.+)$", heading)
        if m:
            blocks.append((m.group(1).strip(), sub))
    return blocks


_NON_GOALS_LINE_RE = re.compile(r"^\s*Non-goals?:\s*(.+?)\s*$", re.I | re.M)


def _non_goals_line(body: str) -> list[str]:
    """'Non-goals: a; b' as written by export (and by hand)."""
    m = _NON_GOALS_LINE_RE.search(body)
    return [g.strip() for g in m.group(1).split(";") if g.strip()] if m else []


def _openspec_parse_block(title: str, body: str) -> tuple[str, list[dict], list[str]]:
    """statement, scenarios, flat criteria from one '### Requirement:' block."""
    statement_part = body.split("#### ", 1)[0]
    statement = _first_paragraph(statement_part)
    scenarios: list[dict] = []
    criteria: list[str] = []
    for heading, sub in _sections(body, 4):
        m = re.match(r"^Scenario:\s*(.+)$", heading)
        if not m:
            continue
        steps = [_strip_md(b) for b in _bullets(sub)]
        scenarios.append({"title": m.group(1).strip(), "steps": steps})
        if steps:
            criteria.append(f"{m.group(1).strip()}: " + "; ".join(steps))
        else:
            criteria.append(m.group(1).strip())
    return statement, scenarios, criteria


def _openspec_parts(path: str) -> list[str]:
    parts = clean_path(path).split("/")
    return parts[parts.index("openspec") + 1:]


def parse_openspec_spec(path: str, text: str, change_name: str | None = None, archived: bool = False) -> list[ParsedRequirement]:
    file_non_goals = sdd_non_goals(text)
    rest = _openspec_parts(path)
    if change_name is None:
        # openspec/specs/<capability>/spec.md
        capability = rest[1] if len(rest) >= 3 else slugify(_title_of(text, "spec"))
        reqs: list[ParsedRequirement] = []
        for title, body in _openspec_requirement_blocks(text):
            statement, scenarios, criteria = _openspec_parse_block(title, body)
            reqs.append(ParsedRequirement(
                key=f"{capability}/{slugify(title)}", title=title, statement=statement,
                group=capability, source_path=path, source_format=FORMAT_OPENSPEC,
                criteria=criteria, scenarios=scenarios, non_goals=file_non_goals + _non_goals_line(body),
            ))
        return reqs

    # openspec/changes/<name>/specs/<capability>/spec.md with delta sections
    capability = rest[-2] if len(rest) >= 2 else "spec"
    reqs = []
    for heading, body in _sections(text, 2):
        m = re.match(r"^(ADDED|MODIFIED|REMOVED|RENAMED)\s+Requirements?$", heading.strip(), re.I)
        if not m:
            continue
        delta = m.group(1).lower()
        if delta == DELTA_RENAMED:
            # "- FROM: `### Requirement: Old`" / "- TO: `### Requirement: New`" pairs
            froms = re.findall(r"FROM:\s*`?#*\s*Requirement:\s*(.+?)`?\s*$", body, re.M)
            tos = re.findall(r"TO:\s*`?#*\s*Requirement:\s*(.+?)`?\s*$", body, re.M)
            for old, new in zip(froms, tos):
                reqs.append(ParsedRequirement(
                    key=f"{capability}/{slugify(new)}", title=new.strip(), statement="",
                    group=capability, source_path=path, source_format=FORMAT_OPENSPEC,
                    delta=DELTA_RENAMED, change_name=change_name,
                    renamed_from=f"{capability}/{slugify(old)}",
                ))
            continue
        for title, block in _openspec_requirement_blocks(body):
            statement, scenarios, criteria = _openspec_parse_block(title, block)
            reqs.append(ParsedRequirement(
                key=f"{capability}/{slugify(title)}", title=title, statement=statement,
                group=capability, source_path=path, source_format=FORMAT_OPENSPEC,
                criteria=criteria, scenarios=scenarios, delta=delta, change_name=change_name, non_goals=file_non_goals + _non_goals_line(body),
            ))
    return reqs


def _openspec_change_name(path: str) -> tuple[str | None, bool]:
    """(change name, archived) for a path under openspec/changes/, else (None, False)."""
    rest = _openspec_parts(path)
    if len(rest) < 2 or rest[0] != "changes":
        return None, False
    if rest[1] == "archive":
        if len(rest) < 3:
            return None, False
        name = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", rest[2])
        return name, True
    return rest[1], False


# --- Spec Kit ---


_FR_RE = re.compile(r"^\s*[-*]\s+\*\*((?:FR|NFR|SC)-\d+[A-Za-z]?)\*\*\s*:\s*(.+?)\s*$", re.M)
_STORY_RE = re.compile(r"^User Story\s+(\d+)\s*[-–:]\s*(.+?)(?:\s*\(Priority:\s*(P\d)\))?\s*$", re.I)
_GWT_RE = re.compile(r"^\s*\d+[.)]\s+(.*\*\*Given\*\*.+)$", re.M)


def parse_speckit_spec(path: str, text: str) -> list[ParsedRequirement]:
    parts = clean_path(path).split("/")
    feature = parts[parts.index("specs") + 1] if "specs" in parts and parts.index("specs") + 1 < len(parts) else slugify(_title_of(text, "feature"))
    reqs: list[ParsedRequirement] = []

    for m in _FR_RE.finditer(text):
        rid, body = m.group(1), _strip_md(m.group(2))
        kind = "success" if rid.startswith("SC") else ("nonfunctional" if rid.startswith("NFR") else "functional")
        reqs.append(ParsedRequirement(
            key=f"{feature}/{rid}", title=body[:100], statement=body, group=feature,
            source_path=path, source_format=FORMAT_SPECKIT, kind=kind,
            criteria=[body] if kind == "success" else [],
        ))

    for heading, body in _sections(text, 3):
        sm = _STORY_RE.match(heading.strip())
        if not sm:
            continue
        num, title, priority = sm.group(1), sm.group(2).strip(), sm.group(3)
        statement = _first_paragraph(body)
        scenarios = [_strip_md(g.group(1)) for g in _GWT_RE.finditer(body)]
        req = ParsedRequirement(
            key=f"{feature}/US-{num}", title=title, statement=statement, group=feature,
            source_path=path, source_format=FORMAT_SPECKIT, kind="story",
            criteria=scenarios, scenarios=[{"title": f"Scenario {i + 1}", "steps": [s]} for i, s in enumerate(scenarios)],
        )
        if priority:
            req.statement = f"[{priority}] {req.statement}" if req.statement else f"[{priority}]"
        reqs.append(req)
    return reqs


# --- Kiro ---


_KIRO_REQ_RE = re.compile(r"^Requirement\s+(\d+)(?:\s*[:\-–]\s*(.+))?$", re.I)
_EARS_ITEM_RE = re.compile(r"^\s*\d+[.)]\s+(.+?)\s*$", re.M)


def parse_kiro_requirements(path: str, text: str) -> list[ParsedRequirement]:
    parts = clean_path(path).split("/")
    name = parts[parts.index(".kiro") + 2] if ".kiro" in parts and parts.index(".kiro") + 2 < len(parts) else slugify(_title_of(text, "spec"))
    reqs: list[ParsedRequirement] = []
    for heading, body in _sections(text, 3):
        m = _KIRO_REQ_RE.match(heading.strip())
        if not m:
            continue
        num, title = m.group(1), (m.group(2) or "").strip()
        story_m = re.search(r"\*\*User Story:?\*\*:?\s*(.+)", body)
        statement = story_m.group(1).strip() if story_m else _first_paragraph(body)
        criteria: list[str] = []
        for sub_heading, sub in _sections(body, 4):
            if re.match(r"^Acceptance Criteria", sub_heading.strip(), re.I):
                criteria = [_strip_md(c.group(1)) for c in _EARS_ITEM_RE.finditer(sub)]
        reqs.append(ParsedRequirement(
            key=f"{name}/REQ-{num}", title=title or (statement[:100] if statement else f"Requirement {num}"),
            statement=statement, group=name, source_path=path, source_format=FORMAT_KIRO,
            kind="story" if story_m else "functional", criteria=criteria,
        ))
    return reqs


# --- Spec-Driven Development book (.ai/sdd/specs/NNN-feature/) ---

_SDD_FR_RE = re.compile(r"^(FR|NFR|US)-(\d+[A-Za-z]?)\b(?:\s*\(([^)]*)\))?\s*(?:[:\-–—]\s*(.+?))?\s*$")
_SDD_NON_GOAL_HEADINGS = ("out of scope", "non-goals", "non goals", "negative scope", "not in scope")


def _sdd_feature(path: str) -> tuple[str, str]:
    """('001-user-auth', 'user-auth'): the folder and the group slug without the number."""
    parts = clean_path(path).split("/")
    folder = parts[parts.index("sdd") + 2]
    return folder, slugify(re.sub(r"^\d+[-_ ]+", "", folder)) or slugify(folder)


def sdd_non_goals(text: str) -> list[str]:
    for heading, body in _sections(text, 2):
        if heading.strip().lower().startswith(_SDD_NON_GOAL_HEADINGS):
            return [_strip_md(b) for b in _bullets(body)]
    return []


def parse_sdd_requirements(path: str, text: str) -> list[ParsedRequirement]:
    """requirements.md from the book: '### FR-001 (Must Have) — US-001' with an EARS sentence
    as the body, '### US-001: Title' with an 'Acceptance criteria:' checklist, and
    '### NFR-001: Category' with numbered specifics. Feature-level 'Out of Scope' bullets are
    attached to every requirement as non-goals so an agent sees them when it primes."""
    _, group = _sdd_feature(path)
    non_goals = sdd_non_goals(text)
    reqs: list[ParsedRequirement] = []
    for heading, body in _sections(text, 3):
        m = _SDD_FR_RE.match(_strip_md(heading))
        if not m:
            continue
        prefix, num, paren, title = m.group(1), m.group(2), (m.group(3) or "").strip(), (m.group(4) or "").strip()
        rid = f"{prefix}-{num}"
        criteria: list[str] = []
        statement = ""
        if prefix == "US":
            story = re.findall(r"\*\*(As an?|I want to|so that)\*\*:?\s*(.+)", body, re.I)
            statement = " ".join(f"{k} {v.strip()}" for k, v in story) if story else _first_paragraph(body)
            ac = re.split(r"\*\*Acceptance criteria:?\*\*", body, flags=re.I)
            if len(ac) > 1:
                criteria = [_strip_md(re.sub(r"^\[[ xX]\]\s*", "", b)) for b in _bullets(ac[1])]
            kind = "story"
        else:
            statement = _first_paragraph(re.split(r"\*\*Acceptance criteria:?\*\*", body, flags=re.I)[0])
            ac = re.split(r"\*\*Acceptance criteria:?\*\*", body, flags=re.I)
            bullets = _bullets(ac[1] if len(ac) > 1 else body)
            criteria = [_strip_md(re.sub(r"^\[[ xX]\]\s*", "", b)) for b in bullets]
            if not criteria and statement:
                criteria = [statement]  # the EARS sentence is itself the testable criterion
            kind = "nonfunctional" if prefix == "NFR" else "functional"
        if not title:
            title = statement[:100] if statement else rid
        reqs.append(ParsedRequirement(
            key=f"{group}/{rid}", title=title, statement=statement, group=group,
            source_path=path, source_format=FORMAT_SDD, kind=kind, criteria=criteria, non_goals=list(non_goals),
        ))
    return reqs


# --- Generic markdown ---


_MD_ID_BULLET_RE = re.compile(r"^\s*[-*]\s+\*\*([A-Z]{2,6}-\d+[A-Za-z]?)\*\*\s*:\s*(.+?)\s*$", re.M)


def parse_markdown(path: str, text: str) -> list[ParsedRequirement]:
    stem = re.sub(r"\.md$", "", path.strip().split("/")[-1])
    group = slugify(stem) or "spec"
    file_non_goals = sdd_non_goals(text)
    reqs: list[ParsedRequirement] = []
    for title, body in _openspec_requirement_blocks(text):
        statement, scenarios, criteria = _openspec_parse_block(title, body)
        if not criteria:
            # Plain bullets under the heading are criteria; "- **ID-1**:" bullets are their
            # own requirements (parsed below) and must not double as criteria here.
            plain = [b for b in _bullets(body.split("#### ", 1)[0]) if not _MD_ID_BULLET_RE.match("- " + b)]
            criteria = [_strip_md(b) for b in plain]
        reqs.append(ParsedRequirement(
            key=f"{group}/{slugify(title)}", title=title, statement=statement, group=group,
            source_path=path, source_format=FORMAT_MARKDOWN, criteria=criteria, scenarios=scenarios,
            non_goals=file_non_goals + _non_goals_line(body),
        ))
    for m in _MD_ID_BULLET_RE.finditer(text):
        rid, body = m.group(1), _strip_md(m.group(2))
        reqs.append(ParsedRequirement(
            key=f"{group}/{rid}", title=body[:100], statement=body, group=group,
            source_path=path, source_format=FORMAT_MARKDOWN,
        ))
    return reqs


# --- Entry point ---


def parse_files(files: list[dict]) -> ParseResult:
    """`files` is a list of {path, content}. Returns baseline requirements, changes (with
    their delta requirements and tasks), and the paths that were not recognized."""
    result = ParseResult()
    changes: dict[str, ParsedChange] = {}

    def change_for(name: str, path: str, fmt: str, archived: bool = False) -> ParsedChange:
        c = changes.get(name)
        if c is None:
            c = ParsedChange(name=name, title=name, source_path=path, source_format=fmt, archived=archived)
            changes[name] = c
        c.archived = c.archived or archived
        return c

    for f in files:
        path = clean_path(str(f.get("path") or ""))
        content = str(f.get("content") or "")
        fmt = detect_format(path)
        if fmt is None:
            result.skipped.append(path)
            continue
        base = path.split("/")[-1]

        if fmt == FORMAT_OPENSPEC:
            change_name, archived = _openspec_change_name(path)
            if change_name is None:
                if base == "spec.md":
                    result.requirements.extend(parse_openspec_spec(path, content))
                else:
                    result.skipped.append(path)
                continue
            c = change_for(change_name, path, fmt, archived)
            if base == "proposal.md":
                c.title = _title_of(content, change_name).removeprefix("Change:").removeprefix("Proposal:").strip() or change_name
                why = next((b for h, b in _sections(content, 2) if h.strip().lower().startswith("why")), None)
                c.summary = _first_paragraph(why) if why else _first_paragraph(content)
                c.source_path = path
            elif base == "tasks.md":
                c.tasks = _tasks(content)
            elif base == "design.md":
                c.design = content.strip()[:20000]
            elif base == "spec.md":
                c.requirements.extend(parse_openspec_spec(path, content, change_name=change_name, archived=archived))
            else:
                result.skipped.append(path)
            continue

        if fmt == FORMAT_SPECKIT:
            parts = path.split("/")
            feature = parts[parts.index("specs") + 1]
            if base == "spec.md":
                reqs = parse_speckit_spec(path, content)
                result.requirements.extend(reqs)
                c = change_for(feature, path, fmt)
                c.title = _title_of(content, feature).removeprefix("Feature Specification:").strip() or feature
                c.summary = _first_paragraph(next((b for h, b in _sections(content, 2) if not h), "")) or c.summary
            elif base == "tasks.md":
                change_for(feature, path, fmt).tasks = _tasks(content)
            elif base == "plan.md":
                change_for(feature, path, fmt).design = content.strip()[:20000]
            continue

        if fmt == FORMAT_SDD:
            folder, group = _sdd_feature(path)
            c = change_for(group, path, fmt)
            if base == ".status":
                c.status = content.strip().splitlines()[0].strip() if content.strip() else None
            elif base == "requirements.md":
                reqs = parse_sdd_requirements(path, content)
                result.requirements.extend(reqs)
                c.title = _title_of(content, folder).removeprefix("Feature:").strip() or folder
                overview = next((b for h, b in _sections(content, 2) if h.strip().lower().startswith("overview")), "")
                c.summary = _first_paragraph(overview) if overview else _first_paragraph(content)
                c.non_goals = sdd_non_goals(content)
                c.source_path = path
            elif base == "tasks.md":
                c.tasks = _tasks(content)
            elif base == "design.md":
                c.design = content.strip()[:20000]
            else:
                result.skipped.append(path)
            continue

        if fmt == FORMAT_KIRO:
            parts = path.split("/")
            name = parts[parts.index(".kiro") + 2]
            if base in ("requirements.md", "bugfix.md"):
                reqs = parse_kiro_requirements(path, content)
                result.requirements.extend(reqs)
                c = change_for(name, path, fmt)
                c.title = _title_of(content, name).removeprefix("Requirements Document").strip() or name
                intro = next((b for h, b in _sections(content, 2) if h.strip().lower().startswith("introduction")), "")
                c.summary = _first_paragraph(intro) if intro else c.summary
            elif base == "tasks.md":
                change_for(name, path, fmt).tasks = _tasks(content)
            elif base == "design.md":
                change_for(name, path, fmt).design = content.strip()[:20000]
            continue

        reqs = parse_markdown(path, content)
        if reqs:
            result.requirements.extend(reqs)
        else:
            result.skipped.append(path)

    result.changes = list(changes.values())
    return result
