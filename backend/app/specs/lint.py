"""Deterministic spec lint: the part of the challenge stage that needs no model.

Finds the requirement-level problems that reliably cause bad implementations: missing
acceptance criteria, vague or unmeasurable words, unresolved clarification markers,
non-normative wording, and requirements with no pointer into the code. The agent-side
analyze step layers clarifying questions on top of these findings.
"""

from __future__ import annotations

import re

SEVERITY_ERROR = "error"
SEVERITY_WARN = "warn"
SEVERITY_INFO = "info"

# Words that hide a number or a decision. Each is a question the implementer will have
# to answer alone, which is exactly the ambiguity the spec exists to remove.
_VAGUE = (
    "fast", "quickly", "quick", "slow", "soon", "appropriate", "appropriately", "reasonable",
    "reasonably", "adequate", "sufficient", "efficient", "efficiently", "robust", "scalable",
    "user-friendly", "intuitive", "easy", "easily", "seamless", "seamlessly", "flexible",
    "as needed", "if necessary", "when possible", "etc", "and so on", "some", "several",
    "many", "few", "various", "large", "small", "minimal", "maximum possible", "best effort",
    "normally", "usually", "typically", "generally", "properly", "correctly", "handle",
    "support", "optimize", "improve", "enhance", "better", "modern", "state of the art",
)
_VAGUE_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in _VAGUE) + r")\b", re.I)
_MARKER_RE = re.compile(r"\[?\b(NEEDS CLARIFICATION|TBD|TODO|TBC|FIXME|\?\?\?)\b", re.I)
_NORMATIVE_RE = re.compile(r"\b(SHALL|MUST|MUST NOT|SHALL NOT|WILL|REQUIRED)\b")
_WEAK_RE = re.compile(r"\b(should|could|might|may want to|ideally|preferably)\b", re.I)
_STRUCTURED_RE = re.compile(r"\b(WHEN|THEN|GIVEN|IF|AND)\b")
_NUMBER_RE = re.compile(r"\d")


def lint_requirement(r: dict) -> list[dict]:
    """Findings for one requirement dict (the stored shape). Pure."""
    key = r.get("key", "")
    statement = r.get("statement") or ""
    criteria = list(r.get("criteria") or [])
    findings: list[dict] = []

    def add(code: str, severity: str, message: str, suggestion: str) -> None:
        findings.append({"key": key, "code": code, "severity": severity, "message": message, "suggestion": suggestion})

    if not statement.strip():
        add("empty-statement", SEVERITY_ERROR, "The requirement has no statement.",
            "Write one sentence saying what the system SHALL do.")
    if not criteria:
        add("no-criteria", SEVERITY_ERROR, "No acceptance criteria: nothing to verify a diff against.",
            "Add at least one WHEN ... THEN ... scenario that a reviewer could check.")
    else:
        unstructured = [c for c in criteria if not _STRUCTURED_RE.search(c)]
        if len(unstructured) == len(criteria):
            add("criteria-unstructured", SEVERITY_WARN,
                "Criteria have no WHEN/THEN or GIVEN/WHEN/THEN structure, so the trigger and the expected result are implicit.",
                "Rewrite each criterion as WHEN <event> THEN the system SHALL <observable result>.")
        if not any(_NUMBER_RE.search(c) for c in criteria) and _VAGUE_RE.search(" ".join(criteria) + " " + statement):
            add("no-numbers", SEVERITY_INFO, "Criteria contain qualitative words but no numbers or limits.",
                "If a limit exists (time, count, size), state it; if not, say the behavior is unbounded on purpose.")

    for m in _MARKER_RE.finditer(statement + " " + " ".join(criteria)):
        add("unresolved-marker", SEVERITY_ERROR, f"Unresolved marker '{m.group(1)}' in the text.",
            "Answer the open question and remove the marker before implementation starts.")
        break

    vague = sorted({m.group(1).lower() for m in _VAGUE_RE.finditer(statement + " " + " ".join(criteria))})
    if vague:
        add("vague-words", SEVERITY_WARN, "Vague or unmeasurable wording: " + ", ".join(vague[:6]) + ".",
            "Replace each with a number, a named behavior, or a list of the cases meant.")

    if statement and not _NORMATIVE_RE.search(statement) and _WEAK_RE.search(statement):
        add("weak-modal", SEVERITY_WARN, "The statement uses 'should' or similar instead of SHALL or MUST.",
            "Use SHALL for required behavior; move preferences to a design note.")

    if not r.get("citedPaths"):
        add("no-files", SEVERITY_INFO, "No file paths cited, so diffs cannot be matched to this requirement by file.",
            "Add a 'Files:' line naming the modules that implement it (paths relative to the repo root).")

    return findings


def lint_requirements(reqs: list[dict]) -> dict:
    findings: list[dict] = []
    seen_titles: dict[str, str] = {}
    for r in reqs:
        findings.extend(lint_requirement(r))
        t = (r.get("title") or "").strip().lower()
        if t:
            if t in seen_titles and seen_titles[t] != r.get("key"):
                findings.append({
                    "key": r.get("key", ""), "code": "duplicate-title", "severity": SEVERITY_WARN,
                    "message": f"Same title as {seen_titles[t]}.",
                    "suggestion": "Merge them or make the titles say how they differ.",
                })
            seen_titles.setdefault(t, r.get("key", ""))
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    order = {SEVERITY_ERROR: 0, SEVERITY_WARN: 1, SEVERITY_INFO: 2}
    findings.sort(key=lambda f: (order[f["severity"]], f["key"], f["code"]))
    return {"findings": findings, "counts": counts, "requirementCount": len(reqs)}
