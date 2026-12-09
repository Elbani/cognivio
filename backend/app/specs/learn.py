"""Learn: a course on spec-driven development taught inside the product.

Two things live here. A sample project that seeds a team with a small, realistic spec (an
auth capability, a proposed change with tasks, one open question, one contradiction) so a
person can practice every phase without a repo or an agent. And a progress function that
checks each lesson against real team data, so "done" means the person actually did it.
"""

from __future__ import annotations

from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.specs import service, workflow
from app.specs.models import VerificationIn, VerificationRef, VerificationResult

SAMPLE_ACTOR = "learn-sample"

SAMPLE_SPEC = """# Auth

## Purpose
Sign-in, sessions, and the audit trail behind them.

## Out of Scope
- No single sign-on (SSO) in this capability
- No password-less magic links; email plus password only

## Requirements

### Requirement: Session expiry
Sessions SHALL expire after 30 minutes without activity.

#### Scenario: Idle session
- WHEN a session has had no request for 30 minutes
- THEN the next request returns 401 with a `session_expired` error code

#### Scenario: Active session
- WHEN a request arrives inside the 30 minute window
- THEN the window resets and the request succeeds

Files: backend/app/api/auth.py, backend/app/core/session.py

### Requirement: Password rules
Passwords SHALL be at least 8 characters and SHALL NOT match the user's email address.

#### Scenario: Too short
- WHEN a user registers with a 7 character password
- THEN registration is rejected with a `weak_password` error code

Files: backend/app/api/auth.py

### Requirement: Login audit
Every successful login SHALL write an audit event with the client IP and user agent.

#### Scenario: Successful login
- WHEN a login succeeds
- THEN an audit event of type `login` is stored within the same request

Files: backend/app/api/auth.py, backend/app/core/audit.py
"""

SAMPLE_PROPOSAL = """# Change: remember-me sessions

## Why
Users on personal devices are logged out too often. Support tickets mention it weekly.

## What changes
- Add a remember-me option to login that extends the idle limit to 30 days.
- Keep the 30 minute limit as the default.
"""

SAMPLE_TASKS = """## 1. Implementation
- [ ] 1.1 Add `remember` flag to the login request and response
- [ ] 1.2 Extend session TTL to 30 days when the flag is set
- [ ] 1.3 Write tests for both limits
"""

SAMPLE_DELTA = """## MODIFIED Requirements

### Requirement: Session expiry
Sessions SHALL expire after 30 minutes without activity, or after 30 days when the user chose remember-me.

#### Scenario: Idle session
- WHEN a session without remember-me has had no request for 30 minutes
- THEN the next request returns 401 with a `session_expired` error code

#### Scenario: Remember-me session
- WHEN the user chose remember-me at login
- THEN the idle limit is 30 days instead of 30 minutes

Files: backend/app/api/auth.py, backend/app/core/session.py
"""

SAMPLE_FILES = [
    {"path": "openspec/specs/auth/spec.md", "content": SAMPLE_SPEC},
    {"path": "openspec/changes/remember-me-sessions/proposal.md", "content": SAMPLE_PROPOSAL},
    {"path": "openspec/changes/remember-me-sessions/tasks.md", "content": SAMPLE_TASKS},
    {"path": "openspec/changes/remember-me-sessions/specs/auth/spec.md", "content": SAMPLE_DELTA},
]


async def seed_sample(db: AsyncIOMotorDatabase, org_id: str, team_id: str, actor_name: str | None) -> dict:
    """Import the sample spec, ask one question on the change, and record one contradiction so
    the Review inbox has something to decide. Safe to call twice: the import is idempotent and
    the question and contradiction are skipped if already present."""
    imported = await service.import_specs(db, org_id, team_id, SAMPLE_FILES, "learn sample", SAMPLE_ACTOR, actor_name)
    question_text = "Does the 30-day remember-me limit also apply to API keys, or only to browser sessions?"
    questions: list[dict] = []
    if await db.spec_questions.find_one({"teamId": team_id, "changeName": "remember-me-sessions", "question": question_text}) is None:
        questions = await workflow.ask_questions(
            db, org_id, team_id,
            [{"question": question_text, "options": ["Browser sessions only", "Both"], "changeName": "remember-me-sessions"}],
            SAMPLE_ACTOR,
        )
    existing = await db.evidence.find_one({"teamId": team_id, "actor": SAMPLE_ACTOR})
    verification = None
    if existing is None:
        verification = await service.record_verification(
            db, org_id, team_id,
            VerificationIn(ref=VerificationRef(pr="acme/app#412"), results=[
                VerificationResult(key="auth/login-audit", verdict="satisfied", criterion="Successful login: THEN an audit event of type login is stored",
                                   evidence="audit.write('login', ...) is called in login()", files=["backend/app/api/auth.py"]),
                VerificationResult(key="auth/session-expiry", verdict="contradicted", criterion="Idle session: THEN the next request returns 401",
                                   evidence="auth.py returns 403 on an expired session (line 88)", files=["backend/app/api/auth.py"]),
            ], changedFiles=["backend/app/api/auth.py"]),
            actor=SAMPLE_ACTOR, actor_name="sample PR #412",
        )
    return {"imported": imported, "questionsAdded": len(questions), "verificationRecorded": verification is not None}


LESSONS = [
    {"id": "what", "title": "What spec-driven development is", "phase": "Intro"},
    {"id": "specify", "title": "Get requirements into the team", "phase": "Specify"},
    {"id": "author", "title": "Write a testable requirement", "phase": "Specify"},
    {"id": "clarify", "title": "Answer a question before code", "phase": "Clarify"},
    {"id": "plan", "title": "Plan a change with tasks", "phase": "Plan"},
    {"id": "build", "title": "Connect a coding agent", "phase": "Build"},
    {"id": "verify", "title": "Record a verdict", "phase": "Verify"},
    {"id": "decide", "title": "Decide a contradiction", "phase": "Evolve"},
    {"id": "merge", "title": "Merge a change into the spec", "phase": "Evolve"},
]


async def progress(db: AsyncIOMotorDatabase, team_id: str) -> dict:
    """Which lessons the team has actually done, from data. The intro has no data check."""
    team = await db.teams.find_one({"_id": team_id}, {"orgId": 1})
    org_id = (team or {}).get("orgId")
    req_count = await db.requirements.count_documents({"teamId": team_id, "status": {"$ne": "removed"}})
    authored = await db.requirements.find_one({"teamId": team_id, "sourceFormat": "authored", "criteria.1": {"$exists": True}}, {"_id": 1})
    answered = await db.spec_questions.find_one({"teamId": team_id, "status": "answered"}, {"_id": 1})
    planned = await db.changes.find_one({"teamId": team_id, "tasks": {"$elemMatch": {"done": True}}}, {"_id": 1})
    agent = await db.audit_log.find_one({"actor": "agent", "$or": [{"teamId": team_id}, {"orgId": org_id}]}, {"_id": 1})
    if agent is None and org_id:
        agent = await db.api_keys.find_one({"orgId": org_id, "lastUsedAt": {"$ne": None}}, {"_id": 1})
    verified = await db.evidence.find_one({"teamId": team_id, "actor": {"$ne": SAMPLE_ACTOR}}, {"_id": 1})
    decided = await db.reconciliations.find_one({"teamId": team_id, "status": {"$ne": "open"}}, {"_id": 1})
    merged = await db.changes.find_one({"teamId": team_id, "status": "merged"}, {"_id": 1})
    sample = await db.requirements.find_one({"teamId": team_id, "sourcePath": "openspec/specs/auth/spec.md", "key": "auth/session-expiry"}, {"_id": 1})
    done = {
        "what": None,
        "specify": req_count > 0,
        "author": authored is not None,
        "clarify": answered is not None,
        "plan": planned is not None,
        "build": agent is not None,
        "verify": verified is not None,
        "decide": decided is not None,
        "merge": merged is not None,
    }
    lessons = [{**l, "done": done[l["id"]]} for l in LESSONS]
    checkable = [l for l in lessons if l["done"] is not None]
    return {"lessons": lessons, "done": sum(1 for l in checkable if l["done"]), "total": len(checkable), "sampleLoaded": sample is not None}
