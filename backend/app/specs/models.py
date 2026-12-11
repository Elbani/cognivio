from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class RequirementStatus(str, Enum):
    active = "active"       # in the baseline spec
    proposed = "proposed"   # only exists in an unmerged change
    removed = "removed"     # dropped from the spec (kept for history)


class Verdict(str, Enum):
    satisfied = "satisfied"
    contradicted = "contradicted"
    unclear = "unclear"
    uncovered = "uncovered"  # the diff touched cited files but the requirement was not assessed


class ChangeStatus(str, Enum):
    proposed = "proposed"
    in_progress = "in_progress"
    merged = "merged"
    archived = "archived"


class SpecFile(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(default="", max_length=2_000_000)


class SpecImportIn(BaseModel):
    files: list[SpecFile] = Field(min_length=1, max_length=500)
    # Free-text label for where these came from (a branch, a commit, "local working tree").
    source: str | None = Field(default=None, max_length=200)


class RequirementOut(BaseModel):
    id: str
    teamId: str
    key: str
    group: str
    title: str
    statement: str
    criteria: list[str]
    scenarios: list[dict[str, Any]]
    kind: str
    status: RequirementStatus
    sourcePath: str
    sourceFormat: str
    citedPaths: list[str]
    citedTests: list[str] = Field(default_factory=list)
    nonGoals: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    changeName: str | None = None
    lastVerdict: Verdict | None = None
    lastVerifiedAt: datetime | None = None
    verdictCounts: dict[str, int] = Field(default_factory=dict)
    createdAt: datetime
    updatedAt: datetime


class RequirementListOut(BaseModel):
    requirements: list[RequirementOut]
    total: int


class RequirementUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    statement: str | None = Field(default=None, max_length=20_000)
    criteria: list[str] | None = Field(default=None, max_length=100)
    status: RequirementStatus | None = None
    tags: list[str] | None = Field(default=None, max_length=30)
    citedPaths: list[str] | None = Field(default=None, max_length=200)
    citedTests: list[str] | None = Field(default=None, max_length=200)
    nonGoals: list[str] | None = Field(default=None, max_length=50)
    group: str | None = Field(default=None, min_length=1, max_length=120)


class RequirementCreate(BaseModel):
    """A requirement written by hand in the app. Key is derived from group + title unless
    given. Lands as `proposed` inside a change (so it is reviewed like any other delta) or
    directly as `active` when `direct` is set."""

    group: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    statement: str = Field(default="", max_length=20_000)
    criteria: list[str] = Field(default_factory=list, max_length=100)
    citedPaths: list[str] = Field(default_factory=list, max_length=200)
    citedTests: list[str] = Field(default_factory=list, max_length=200)
    nonGoals: list[str] = Field(default_factory=list, max_length=50)
    tags: list[str] = Field(default_factory=list, max_length=30)
    key: str | None = Field(default=None, max_length=300)
    changeName: str | None = Field(default=None, max_length=120)
    direct: bool = False


class DraftIn(BaseModel):
    description: str = Field(min_length=10, max_length=20_000)
    group: str | None = Field(default=None, max_length=120)
    name: str | None = Field(default=None, max_length=120)
    # False returns the draft for review in the UI; True creates the change immediately.
    apply: bool = False


class DraftApplyIn(BaseModel):
    draft: dict[str, Any]
    name: str | None = Field(default=None, max_length=120)


class VerificationResult(BaseModel):
    key: str = Field(min_length=1, max_length=300)
    verdict: Verdict
    # Which acceptance criterion the verdict is about (verbatim or paraphrased).
    criterion: str | None = Field(default=None, max_length=2000)
    # The evidence: the hunk, test name, or one-line reasoning. Kept short on purpose so a
    # reviewer can read it in a PR check.
    evidence: str | None = Field(default=None, max_length=4000)
    files: list[str] = Field(default_factory=list, max_length=50)


class VerificationRef(BaseModel):
    pr: str | None = Field(default=None, max_length=200)      # "owner/repo#123" or a URL
    commit: str | None = Field(default=None, max_length=64)
    branch: str | None = Field(default=None, max_length=200)


class VerificationIn(BaseModel):
    ref: VerificationRef = Field(default_factory=VerificationRef)
    results: list[VerificationResult] = Field(min_length=1, max_length=200)
    # Files the diff touched. Lets the server list requirements that cite those files but
    # received no verdict (the "uncovered" list), so silence is visible, not hidden.
    changedFiles: list[str] = Field(default_factory=list, max_length=2000)


class EvidenceOut(BaseModel):
    id: str
    requirementKey: str
    verdict: Verdict
    criterion: str | None = None
    evidence: str | None = None
    files: list[str]
    ref: dict[str, Any]
    actor: str
    keyName: str | None = None
    at: datetime


class ChangeRequirementIn(BaseModel):
    key: str | None = Field(default=None, max_length=300)
    title: str = Field(min_length=1, max_length=200)
    statement: str = Field(default="", max_length=20_000)
    criteria: list[str] = Field(default_factory=list, max_length=100)
    delta: str = Field(default="added", pattern="^(added|modified|removed)$")
    group: str | None = Field(default=None, max_length=120)
    nonGoals: list[str] = Field(default_factory=list, max_length=50)


class ChangeProposeIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=20_000)
    requirements: list[ChangeRequirementIn] = Field(default_factory=list, max_length=200)
    tasks: list[str] = Field(default_factory=list, max_length=200)
    design: str | None = Field(default=None, max_length=50_000)
    # What this change explicitly does not do. Shown to agents when they prime on its requirements.
    nonGoals: list[str] = Field(default_factory=list, max_length=50)


class ChangeOut(BaseModel):
    id: str
    teamId: str
    name: str
    title: str
    summary: str
    status: ChangeStatus
    sourcePath: str | None = None
    sourceFormat: str | None = None
    deltas: list[dict[str, Any]]
    tasks: list[dict[str, Any]]
    design: str | None = None
    nonGoals: list[str] = Field(default_factory=list)
    prRefs: list[str] = Field(default_factory=list)
    issueUrl: str | None = None
    issueKey: str | None = None
    approvals: list[dict[str, Any]] = Field(default_factory=list)
    # User ids of the people who wrote or edited the text. See Team.blockSelfApproval.
    authors: list[str] = Field(default_factory=list)
    commentCount: int = 0
    # Set while an agent builds this change. See app/specs/builds.py.
    build: dict[str, Any] | None = None
    createdAt: datetime
    updatedAt: datetime


class ChangeUpdate(BaseModel):
    status: ChangeStatus | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=20_000)
    design: str | None = Field(default=None, max_length=50_000)
    nonGoals: list[str] | None = Field(default=None, max_length=50)
    # Full replacement of the delta list (editing a proposed change in the app).
    deltas: list[ChangeRequirementIn] | None = Field(default=None, max_length=200)
    # Link to the tracker issue this change implements (Linear, Jira, GitHub issue).
    issueUrl: str | None = Field(default=None, max_length=500)
    issueKey: str | None = Field(default=None, max_length=60)


class TestResultIn(BaseModel):
    test: str = Field(min_length=1, max_length=500)
    status: str = Field(min_length=1, max_length=20)
    message: str | None = Field(default=None, max_length=2000)


class TestResultsIn(BaseModel):
    ref: VerificationRef = Field(default_factory=VerificationRef)
    results: list[TestResultIn] = Field(min_length=1, max_length=5000)
    changedFiles: list[str] = Field(default_factory=list, max_length=2000)
