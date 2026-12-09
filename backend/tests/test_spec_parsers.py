from __future__ import annotations

from app.specs.parsers import detect_format, parse_files

OPENSPEC_BASELINE = """# Auth Specification

## Purpose

The auth module SHALL manage sessions.
## Requirements
### Requirement: Session expiry

The system SHALL expire a session after 30 minutes of inactivity. See backend/app/api/auth.py.

#### Scenario: Idle session

- **WHEN** a session has been idle for 30 minutes
- **THEN** the next request returns 401

#### Scenario: Active session

- **WHEN** a request arrives before the idle limit
- **THEN** the session's expiry slides forward

### Requirement: Password rules
Passwords SHALL be at least 8 characters.
"""

OPENSPEC_DELTA = """## ADDED Requirements

### Requirement: Refresh tokens
The system SHALL issue a refresh token on login.

#### Scenario: Refresh
- **WHEN** the access token expires
- **THEN** the client can exchange the refresh token for a new one

## MODIFIED Requirements

### Requirement: Session expiry
The system SHALL expire a session after 60 minutes of inactivity.

#### Scenario: Idle session
- **WHEN** a session has been idle for 60 minutes
- **THEN** the next request returns 401

## REMOVED Requirements

### Requirement: Password rules
**Reason**: moved to the identity provider.
"""

OPENSPEC_PROPOSAL = """# Change: Longer sessions

## Why

Users complained about being logged out mid-task.

## What Changes

- Extend idle timeout.
"""

OPENSPEC_TASKS = """## 1. Implementation

- [x] 1.1 Change the timeout constant
- [ ] 1.2 Add refresh endpoint
"""

SPECKIT = """# Feature Specification: Password reset

**Feature Branch**: `003-password-reset`

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Request a reset (Priority: P1)

A user who forgot their password asks for a reset link.

**Acceptance Scenarios**:

1. **Given** a registered email, **When** the user requests a reset, **Then** an email with a token is sent
2. **Given** an unknown email, **When** the user requests a reset, **Then** the response is identical

### User Story 2 - Complete a reset (Priority: P2)

The user sets a new password with the token.

**Acceptance Scenarios**:

1. **Given** a valid token, **When** the user submits a new password, **Then** the password is changed

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: System MUST send reset tokens that expire in 1 hour (backend/app/api/auth.py)
- **FR-002**: System MUST hash tokens at rest
- **FR-003**: Users MUST be able to [NEEDS CLARIFICATION: rate limit not specified]

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 95% of users complete a reset in under 2 minutes
"""

SPECKIT_TASKS = """# Tasks

- [ ] T001 Add token model
- [x] T002 Add request endpoint
"""

KIRO = """# Requirements Document

## Introduction

This feature lets users export their data.

## Requirements

### Requirement 1

**User Story:** As a user, I want to export my data as CSV, so that I can analyze it elsewhere.

#### Acceptance Criteria

1. WHEN the user clicks Export THEN the system SHALL generate a CSV within 5 seconds
2. IF the dataset exceeds 10000 rows THEN the system SHALL email the file instead

### Requirement 2: Audit trail

**User Story:** As an admin, I want exports logged, so that I can audit access.

#### Acceptance Criteria

1. WHEN an export completes THEN the system SHALL write an audit entry in backend/app/api/activity.py
"""

GENERIC = """# Billing rules

### Requirement: Invoices are immutable

Once issued, an invoice SHALL never change.

- Corrections are issued as credit notes
- The original stays readable

- **BR-004**: Refunds MUST reference the original invoice
"""


def test_detect_format_by_path() -> None:
    assert detect_format("openspec/specs/auth/spec.md") == "openspec"
    assert detect_format("openspec/changes/longer-sessions/proposal.md") == "openspec"
    assert detect_format("openspec/changes/archive/2026-01-02-longer-sessions/tasks.md") == "openspec"
    assert detect_format("specs/003-password-reset/spec.md") == "speckit"
    assert detect_format("specs/003-password-reset/tasks.md") == "speckit"
    assert detect_format(".kiro/specs/export/requirements.md") == "kiro"
    assert detect_format("docs/billing.md") == "markdown"
    assert detect_format("src/main.py") is None
    assert detect_format("openspec/AGENTS.md") is None


def test_openspec_baseline_and_change() -> None:
    result = parse_files([
        {"path": "openspec/specs/auth/spec.md", "content": OPENSPEC_BASELINE},
        {"path": "openspec/changes/longer-sessions/proposal.md", "content": OPENSPEC_PROPOSAL},
        {"path": "openspec/changes/longer-sessions/tasks.md", "content": OPENSPEC_TASKS},
        {"path": "openspec/changes/longer-sessions/specs/auth/spec.md", "content": OPENSPEC_DELTA},
    ])
    keys = {r.key: r for r in result.requirements}
    assert set(keys) == {"auth/session-expiry", "auth/password-rules"}
    expiry = keys["auth/session-expiry"]
    assert expiry.statement.startswith("The system SHALL expire a session after 30 minutes")
    assert len(expiry.scenarios) == 2
    assert expiry.scenarios[0]["title"] == "Idle session"
    assert expiry.scenarios[0]["steps"] == [
        "WHEN a session has been idle for 30 minutes", "THEN the next request returns 401",
    ]
    assert expiry.cited_paths == ["backend/app/api/auth.py"]
    assert expiry.delta is None

    assert len(result.changes) == 1
    change = result.changes[0]
    assert change.name == "longer-sessions"
    assert change.title == "Longer sessions"
    assert change.summary.startswith("Users complained")
    assert change.tasks == [
        {"text": "1.1 Change the timeout constant", "done": True},
        {"text": "1.2 Add refresh endpoint", "done": False},
    ]
    deltas = {(r.key, r.delta) for r in change.requirements}
    assert deltas == {
        ("auth/refresh-tokens", "added"),
        ("auth/session-expiry", "modified"),
        ("auth/password-rules", "removed"),
    }
    modified = next(r for r in change.requirements if r.delta == "modified")
    assert "60 minutes" in modified.statement
    assert all(r.change_name == "longer-sessions" for r in change.requirements)
    assert result.skipped == []


def test_openspec_archive_marks_change_archived() -> None:
    result = parse_files([
        {"path": "openspec/changes/archive/2026-03-01-longer-sessions/proposal.md", "content": OPENSPEC_PROPOSAL},
    ])
    assert result.changes[0].name == "longer-sessions"
    assert result.changes[0].archived is True


def test_speckit_stories_requirements_and_tasks() -> None:
    result = parse_files([
        {"path": "specs/003-password-reset/spec.md", "content": SPECKIT},
        {"path": "specs/003-password-reset/tasks.md", "content": SPECKIT_TASKS},
    ])
    keys = {r.key: r for r in result.requirements}
    assert set(keys) == {
        "003-password-reset/FR-001", "003-password-reset/FR-002", "003-password-reset/FR-003",
        "003-password-reset/SC-001", "003-password-reset/US-1", "003-password-reset/US-2",
    }
    fr1 = keys["003-password-reset/FR-001"]
    assert fr1.statement.startswith("System MUST send reset tokens")
    assert fr1.cited_paths == ["backend/app/api/auth.py"]
    assert fr1.kind == "functional"
    assert keys["003-password-reset/SC-001"].kind == "success"
    us1 = keys["003-password-reset/US-1"]
    assert us1.title == "Request a reset"
    assert us1.kind == "story"
    assert us1.statement.startswith("[P1]")
    assert len(us1.criteria) == 2
    assert us1.criteria[0].startswith("Given a registered email")

    change = result.changes[0]
    assert change.name == "003-password-reset"
    assert change.title == "Password reset"
    assert change.tasks == [{"text": "T001 Add token model", "done": False}, {"text": "T002 Add request endpoint", "done": True}]


def test_kiro_requirements() -> None:
    result = parse_files([{"path": ".kiro/specs/export/requirements.md", "content": KIRO}])
    keys = {r.key: r for r in result.requirements}
    assert set(keys) == {"export/REQ-1", "export/REQ-2"}
    r1 = keys["export/REQ-1"]
    assert r1.statement.startswith("As a user, I want to export")
    assert r1.criteria == [
        "WHEN the user clicks Export THEN the system SHALL generate a CSV within 5 seconds",
        "IF the dataset exceeds 10000 rows THEN the system SHALL email the file instead",
    ]
    assert r1.title.startswith("As a user")
    r2 = keys["export/REQ-2"]
    assert r2.title == "Audit trail"
    assert r2.cited_paths == ["backend/app/api/activity.py"]
    assert result.changes[0].summary.startswith("This feature lets users export")


def test_generic_markdown() -> None:
    result = parse_files([{"path": "docs/billing.md", "content": GENERIC}, {"path": "README.md", "content": "# Hi\n"}])
    keys = {r.key: r for r in result.requirements}
    assert set(keys) == {"billing/invoices-are-immutable", "billing/BR-004"}
    inv = keys["billing/invoices-are-immutable"]
    assert inv.statement == "Once issued, an invoice SHALL never change."
    assert inv.criteria == ["Corrections are issued as credit notes", "The original stays readable"]
    assert result.skipped == ["README.md"]


SDD_REQUIREMENTS = """# Feature: User authentication

## Overview
Email and password sign-in with sessions that expire.

## Out of Scope (v1)
- No single sign-on (SSO)
- No magic links — email and password only

## User Stories

### US-001: Sign in
**As a** registered user
**I want to** sign in with email and password
**so that** I can reach my workspace
**Acceptance criteria:**
- [ ] Valid credentials return a session token
- [ ] Invalid credentials return 401 with `invalid_credentials`

## Functional Requirements (EARS)

### FR-001 (Must Have) — US-001
WHEN a session has had no request for 30 minutes, THE SYSTEM SHALL return 401 on the next request.

### FR-002 (Should Have) — US-001
IF a password is shorter than 8 characters, THE SYSTEM SHALL reject registration with `weak_password`.

## Non-Functional Requirements

### NFR-001: Performance
1. Sign-in completes in under 300 ms at p95
2. Session lookups hit the cache, not the database

## Implementation FAQ
**Q: Do API keys expire like sessions?**
A: No. See FR-001; keys are out of scope here.
"""

SDD_TASKS = """# Tasks: User authentication
**Status:** tasks:approved

## Phase 1: Core (2 days)

### T1.1: Session model
**Estimate:** 3h · **Dependencies:** —
- [x] Add Session table with expiresAt
- [ ] Sliding expiry on each request
**Verification:** pnpm test session.service
"""


def test_sdd_book_layout() -> None:
    result = parse_files([
        {"path": ".ai/sdd/specs/001-user-auth/requirements.md", "content": SDD_REQUIREMENTS},
        {"path": ".ai/sdd/specs/001-user-auth/tasks.md", "content": SDD_TASKS},
        {"path": ".ai/sdd/specs/001-user-auth/.status", "content": "tasks:approved\n"},
        {"path": ".ai/steering/product.md", "content": "# Product\n"},
    ])
    assert detect_format(".ai/sdd/specs/001-user-auth/requirements.md") == "sdd"
    assert detect_format(".ai/sdd/specs/001-user-auth/.status") == "sdd"
    keys = {r.key: r for r in result.requirements}
    assert set(keys) == {"user-auth/US-001", "user-auth/FR-001", "user-auth/FR-002", "user-auth/NFR-001"}
    fr1 = keys["user-auth/FR-001"]
    assert fr1.statement.startswith("WHEN a session has had no request for 30 minutes")
    assert fr1.criteria == [fr1.statement]          # the EARS sentence is the testable criterion
    assert fr1.kind == "functional"
    assert fr1.non_goals == ["No single sign-on (SSO)", "No magic links — email and password only"]
    us = keys["user-auth/US-001"]
    assert us.kind == "story" and us.title == "Sign in"
    assert us.criteria == ["Valid credentials return a session token", "Invalid credentials return 401 with `invalid_credentials`"]
    nfr = keys["user-auth/NFR-001"]
    assert nfr.kind == "nonfunctional" and nfr.criteria[0].startswith("Sign-in completes in under 300 ms")
    assert len(result.changes) == 1
    c = result.changes[0]
    assert c.name == "user-auth" and c.title == "User authentication"
    assert c.summary.startswith("Email and password sign-in")
    assert c.non_goals == fr1.non_goals
    assert c.status == "tasks:approved"
    assert [t["done"] for t in c.tasks] == [True, False]
    assert result.skipped == [".ai/steering/product.md"]


def test_non_goals_line_round_trips_in_openspec() -> None:
    text = "# Auth\n\n## Requirements\n\n### Requirement: Logout\nLogging out SHALL end the session.\n\nNon-goals: No logout from all devices; No admin-forced logout\n\n#### Scenario: Logout\n- WHEN the user logs out\n- THEN the token is revoked\n"
    result = parse_files([{"path": "openspec/specs/auth/spec.md", "content": text}])
    r = result.requirements[0]
    assert r.non_goals == ["No logout from all devices", "No admin-forced logout"]
