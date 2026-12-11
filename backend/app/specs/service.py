"""Database operations for requirements, changes, and verification evidence.

Collections:
  requirements  one row per (teamId, key); upserted by the importer, edited by humans
  changes       one row per (teamId, name); a proposal bundling requirement deltas + tasks
  evidence      append-only verification verdicts, one per (requirement, verdict, ref)
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import OperationFailure

from app.models.schemas import document_id
from app.specs.models import (
    ChangeOut,
    ChangeProposeIn,
    ChangeStatus,
    EvidenceOut,
    RequirementOut,
    RequirementStatus,
    VerificationIn,
    Verdict,
)
from app.specs.fingerprint import spec_hash, valid_approvals
from app.specs.history import snapshot
from app.specs.parsers import (
    DELTA_ADDED,
    DELTA_MODIFIED,
    DELTA_REMOVED,
    DELTA_RENAMED,
    ParsedChange,
    ParsedRequirement,
    ParseResult,
    clean_path,
    parse_files,
)
from app.utils import slugify


async def create_indexes(db: AsyncIOMotorDatabase) -> None:
    async def unique_or_plain(coll, keys, name: str) -> None:
        try:
            await coll.create_index(keys, unique=True, name=name)
        except OperationFailure:
            await coll.create_index(keys)

    await unique_or_plain(db.requirements, [("teamId", ASCENDING), ("key", ASCENDING)], "uniq_team_req_key")
    await db.requirements.create_index([("teamId", ASCENDING), ("status", ASCENDING), ("group", ASCENDING)])
    await db.requirements.create_index([("teamId", ASCENDING), ("citedPaths", ASCENDING)])
    await unique_or_plain(db.changes, [("teamId", ASCENDING), ("name", ASCENDING)], "uniq_team_change_name")
    await db.changes.create_index([("teamId", ASCENDING), ("status", ASCENDING), ("updatedAt", DESCENDING)])
    await db.evidence.create_index([("teamId", ASCENDING), ("requirementKey", ASCENDING), ("at", DESCENDING)])
    await db.evidence.create_index([("teamId", ASCENDING), ("at", DESCENDING)])


# --- Output shaping ---


def requirement_out(r: dict) -> RequirementOut:
    return RequirementOut(
        id=document_id(r),
        teamId=r["teamId"],
        key=r["key"],
        group=r.get("group", ""),
        title=r.get("title", ""),
        statement=r.get("statement", ""),
        criteria=r.get("criteria", []),
        scenarios=r.get("scenarios", []),
        kind=r.get("kind", "functional"),
        status=RequirementStatus(r.get("status", "active")),
        sourcePath=r.get("sourcePath", ""),
        sourceFormat=r.get("sourceFormat", "markdown"),
        citedPaths=r.get("citedPaths", []),
        citedTests=r.get("citedTests", []),
        nonGoals=r.get("nonGoals", []),
        tags=r.get("tags", []),
        changeName=r.get("changeName"),
        lastVerdict=Verdict(r["lastVerdict"]) if r.get("lastVerdict") else None,
        lastVerifiedAt=r.get("lastVerifiedAt"),
        verdictCounts=r.get("verdictCounts", {}),
        createdAt=r["createdAt"],
        updatedAt=r["updatedAt"],
    )


def change_out(c: dict) -> ChangeOut:
    return ChangeOut(
        id=document_id(c),
        teamId=c["teamId"],
        name=c["name"],
        title=c.get("title", c["name"]),
        summary=c.get("summary", ""),
        status=ChangeStatus(c.get("status", "proposed")),
        sourcePath=c.get("sourcePath"),
        sourceFormat=c.get("sourceFormat"),
        deltas=c.get("deltas", []),
        tasks=_tasks_out(c),
        design=c.get("design"),
        nonGoals=c.get("nonGoals", []),
        prRefs=c.get("prRefs", []),
        issueUrl=c.get("issueUrl"),
        issueKey=c.get("issueKey"),
        approvals=valid_approvals(c),
        authors=c.get("authors", []),
        commentCount=int(c.get("commentCount") or 0),
        build=c.get("build"),
        createdAt=c["createdAt"],
        updatedAt=c["updatedAt"],
    )


def _tasks_out(c: dict) -> list[dict]:
    from app.specs.workflow import ensure_task_ids

    return ensure_task_ids(c)


def evidence_out(e: dict) -> EvidenceOut:
    return EvidenceOut(
        id=document_id(e),
        requirementKey=e["requirementKey"],
        verdict=Verdict(e["verdict"]),
        criterion=e.get("criterion"),
        evidence=e.get("evidence"),
        files=e.get("files", []),
        ref=e.get("ref", {}),
        actor=e.get("actor", "agent"),
        keyName=e.get("keyName"),
        at=e["at"],
    )


# --- Import ---


def _req_doc(org_id: str, team_id: str, r: ParsedRequirement, now: datetime, status: str) -> dict:
    return {
        "orgId": org_id,
        "teamId": team_id,
        "key": r.key,
        "group": r.group,
        "title": r.title,
        "statement": r.statement,
        "criteria": r.criteria,
        "scenarios": r.scenarios,
        "kind": r.kind,
        "status": status,
        "sourcePath": r.source_path,
        "sourceFormat": r.source_format,
        "citedPaths": r.cited_paths,
        "nonGoals": r.non_goals,
        "changeName": r.change_name,
        "updatedAt": now,
    }


async def import_specs(
    db: AsyncIOMotorDatabase, org_id: str, team_id: str, files: list[dict], source: str | None,
    actor: str, actor_name: str | None, author: str | None = None,
) -> dict:
    """Parse and upsert. Baseline requirements from a re-imported source path that are no
    longer present are marked `removed` (never deleted). Change deltas never overwrite a
    baseline requirement: they live on the change until the baseline spec is re-imported
    with the merged text."""
    parsed: ParseResult = parse_files(files)
    now = datetime.now(timezone.utc)
    created = updated = removed = 0

    # Baseline requirements, grouped by source path so we can retire what disappeared.
    by_path: dict[str, list[ParsedRequirement]] = {}
    for r in parsed.requirements:
        by_path.setdefault(r.source_path, []).append(r)

    for path, reqs in by_path.items():
        seen_keys = {r.key for r in reqs}
        for r in reqs:
            doc = _req_doc(org_id, team_id, r, now, RequirementStatus.active.value)
            existing = await db.requirements.find_one({"teamId": team_id, "key": r.key})
            if existing is None:
                doc.update({"_id": str(ObjectId()), "tags": [], "createdAt": now, "verdictCounts": {}})
                await db.requirements.insert_one(doc)
                created += 1
            else:
                doc.pop("changeName", None)  # a baseline import clears any proposed-change link
                await snapshot(db, existing, "import", actor_name or actor)
                await db.requirements.update_one(
                    {"_id": existing["_id"]}, {"$set": {**doc, "changeName": None}}
                )
                updated += 1
        # Anything previously imported from this path that is gone now: retire it.
        async for old in db.requirements.find(
            {"teamId": team_id, "sourcePath": path, "status": RequirementStatus.active.value,
             "key": {"$nin": list(seen_keys)}},
        ):
            await snapshot(db, old, "import", actor_name or actor)
            await db.requirements.update_one(
                {"_id": old["_id"]},
                {"$set": {"status": RequirementStatus.removed.value, "updatedAt": now}},
            )
            removed += 1

    # Changes (proposals with deltas + tasks).
    changes_written = 0
    for c in parsed.changes:
        await _upsert_change(db, org_id, team_id, c, now, author)
        changes_written += 1

    await db.audit_log.insert_one({
        "_id": str(ObjectId()),
        "orgId": org_id,
        "teamId": team_id,
        "actor": actor,
        "keyName": actor_name,
        "action": "spec.import",
        "source": source,
        "resultCount": created + updated,
        "at": now,
    })
    return {
        "created": created,
        "updated": updated,
        "removed": removed,
        "changes": changes_written,
        "skipped": parsed.skipped,
        "formats": sorted({r.source_format for r in parsed.requirements} | {c.source_format for c in parsed.changes}),
        "requirementCount": await db.requirements.count_documents(
            {"teamId": team_id, "status": {"$ne": RequirementStatus.removed.value}}
        ),
    }


async def _upsert_change(db: AsyncIOMotorDatabase, org_id: str, team_id: str, c: ParsedChange, now: datetime, author: str | None = None) -> dict:
    deltas: list[dict] = []
    for r in c.requirements:
        deltas.append({
            "key": r.key,
            "delta": r.delta or DELTA_ADDED,
            "title": r.title,
            "statement": r.statement,
            "criteria": r.criteria,
            "group": r.group,
            "renamedFrom": r.renamed_from,
            "nonGoals": r.non_goals,
        })
        # An ADDED requirement that has no baseline row yet becomes a `proposed` row so
        # the agent can prime on it and verify against it before the change merges.
        if r.delta in (DELTA_ADDED, None):
            existing = await db.requirements.find_one({"teamId": team_id, "key": r.key})
            if existing is None:
                doc = _req_doc(org_id, team_id, r, now, RequirementStatus.proposed.value)
                doc.update({"_id": str(ObjectId()), "tags": [], "createdAt": now, "verdictCounts": {},
                            "changeName": c.name})
                await db.requirements.insert_one(doc)

    existing = await db.changes.find_one({"teamId": team_id, "name": c.name})
    status = ChangeStatus.archived.value if c.archived else (
        existing.get("status") if existing and existing.get("status") in (ChangeStatus.in_progress.value, ChangeStatus.merged.value)
        else ChangeStatus.proposed.value
    )
    # The book's .status token is the gate: implementation may only start after tasks:approved.
    if c.status and not c.archived and status == ChangeStatus.proposed.value:
        if c.status.startswith(("tasks:approved", "implementation:")):
            status = ChangeStatus.in_progress.value
        elif c.status.startswith("review:done"):
            # A status file must not be a way around the approvals a project asks for.
            team = await db.teams.find_one({"_id": team_id}, {"requiredApprovals": 1}) or {}
            status = (ChangeStatus.in_progress if int(team.get("requiredApprovals") or 0) else ChangeStatus.merged).value
    doc = {
        "orgId": org_id,
        "teamId": team_id,
        "name": c.name,
        "title": c.title,
        "summary": c.summary,
        "status": status,
        "sourcePath": c.source_path,
        "sourceFormat": c.source_format,
        "deltas": deltas,
        "tasks": c.tasks,
        "design": c.design,
        "nonGoals": c.non_goals,
        "updatedAt": now,
    }
    if existing is None:
        doc.update({"_id": str(ObjectId()), "prRefs": [], "createdAt": now, "authors": [author] if author else []})
        await db.changes.insert_one(doc)
        return doc
    ops: dict = {"$set": doc}
    authors = existing.get("authors", [])
    # Sending the same text again does not make someone its author.
    if author and author not in authors and spec_hash(existing) != spec_hash({**existing, **doc}):
        ops["$addToSet"] = {"authors": author}
        authors = [*authors, author]
    await db.changes.update_one({"_id": existing["_id"]}, ops)
    return {**existing, **doc, "authors": authors}


async def add_author(db: AsyncIOMotorDatabase, team_id: str, name: str | None, user_id: str) -> None:
    """Remember that this person wrote some of the change's text."""
    if name:
        await db.changes.update_one({"teamId": team_id, "name": name}, {"$addToSet": {"authors": user_id}})


async def create_requirement(db: AsyncIOMotorDatabase, org_id: str, team_id: str, payload, actor: str | None) -> dict:
    """A requirement authored in the app. Returns the stored row. Raises ValueError when the
    key already exists."""
    group = slugify(payload.group)
    key = payload.key or f"{group}/{slugify(payload.title)}"
    if await db.requirements.find_one({"teamId": team_id, "key": key}):
        raise ValueError(f"A requirement with key {key} already exists")
    now = datetime.now(timezone.utc)
    if payload.direct:
        status, change_name = RequirementStatus.active.value, None
    else:
        change_name = slugify(payload.changeName) if payload.changeName else f"authored-{now.strftime('%Y-%m-%d')}"
        status = RequirementStatus.proposed.value
        existing = await db.changes.find_one({"teamId": team_id, "name": change_name})
        delta = {"key": key, "delta": DELTA_ADDED, "title": payload.title.strip(), "statement": payload.statement.strip(),
                 "criteria": payload.criteria, "group": group, "renamedFrom": None}
        if existing is None:
            await _upsert_change(db, org_id, team_id, ParsedChange(
                name=change_name, title=f"Authored requirements ({now.date().isoformat()})" if not payload.changeName else payload.changeName,
                source_path=f"changes/{change_name}", source_format="authored", summary="Requirements written in the app.",
            ), now)
        await db.changes.update_one({"teamId": team_id, "name": change_name}, {"$push": {"deltas": delta}, "$set": {"updatedAt": now}})
    doc = {
        "_id": str(ObjectId()), "orgId": org_id, "teamId": team_id, "key": key, "group": group,
        "title": payload.title.strip(), "statement": payload.statement.strip(), "criteria": [c.strip() for c in payload.criteria if c.strip()],
        "scenarios": [], "kind": "functional", "status": status, "sourcePath": f"changes/{change_name}" if change_name else "authored",
        "sourceFormat": "authored", "citedPaths": [clean_path(p) for p in payload.citedPaths if p.strip()],
        "citedTests": [t.strip() for t in payload.citedTests if t.strip()], "nonGoals": [g.strip() for g in payload.nonGoals if g.strip()], "tags": [t.strip().lower() for t in payload.tags if t.strip()],
        "changeName": change_name, "verdictCounts": {}, "createdBy": actor, "createdAt": now, "updatedAt": now,
    }
    await db.requirements.insert_one(doc)
    return doc


async def delete_requirement(db: AsyncIOMotorDatabase, team_id: str, key: str) -> str | None:
    """Hard-delete a proposed requirement with no evidence (a draft nobody acted on);
    otherwise retire it so history stays intact. Returns 'deleted', 'removed', or None."""
    r = await db.requirements.find_one({"teamId": team_id, "key": key})
    if r is None:
        return None
    has_evidence = await db.evidence.find_one({"teamId": team_id, "requirementKey": key}) is not None
    if r.get("status") == RequirementStatus.proposed.value and not has_evidence:
        await db.requirements.delete_one({"_id": r["_id"]})
        await db.changes.update_many({"teamId": team_id, "deltas.key": key}, {"$pull": {"deltas": {"key": key}}})
        return "deleted"
    await snapshot(db, r, "remove", None)
    await db.requirements.update_one({"_id": r["_id"]}, {"$set": {"status": RequirementStatus.removed.value, "updatedAt": datetime.now(timezone.utc)}})
    return "removed"


class KeyTaken(ValueError):
    """A change tries to add a requirement under a key that is already in use."""


async def _claim_added_key(db: AsyncIOMotorDatabase, team_id: str, change_name: str, r: ParsedRequirement, now: datetime) -> None:
    """Make sure an "added" requirement can have its key, before the change is stored.

    Without this, a second change adding an existing key was accepted silently: the
    stored requirement kept the first change's criteria, so the spec people read and the
    spec the change was built from were two different texts.

    - The key is live, or proposed by another open change: refused (KeyTaken).
    - The key is a leftover of an archived change that never merged: this change takes
      it over, and what was recorded against the old text is cleared.
    - The key is this change's own proposed row (the change is being proposed again):
      the row is brought in step with the new text.
    """
    row = await db.requirements.find_one({"teamId": team_id, "key": r.key})
    if row is None:
        return
    text = {"title": r.title, "statement": r.statement, "criteria": r.criteria, "group": r.group,
            "nonGoals": r.non_goals, "changeName": change_name, "updatedAt": now}
    if row.get("status") == RequirementStatus.proposed.value and row.get("changeName") == change_name:
        await db.requirements.update_one({"_id": row["_id"]}, {"$set": text})
        return
    owner = None
    if row.get("status") == RequirementStatus.proposed.value and row.get("changeName"):
        owner = await db.changes.find_one({"teamId": team_id, "name": row["changeName"]}, {"status": 1, "title": 1})
    if row.get("status") == RequirementStatus.proposed.value and (owner is None or owner.get("status") == ChangeStatus.archived.value):
        await snapshot(db, row, "replace", change_name)
        await db.requirements.update_one(
            {"_id": row["_id"]},
            {"$set": {**text, "verdictCounts": {}, "citedPaths": [], "citedTests": []},
             "$unset": {"lastVerdict": "", "lastVerifiedAt": ""}},
        )
        await db.reconciliations.update_many(
            {"teamId": team_id, "requirementKey": r.key, "status": "open"},
            {"$set": {"status": "resolved", "decision": "dismissed", "resolvedAt": now,
                      "note": f"The requirement was replaced by the change {change_name}."}},
        )
        return
    if row.get("status") == RequirementStatus.removed.value:
        raise KeyTaken(f"{r.key} was used by a requirement that has been removed. Pick a new key for this one.")
    if owner is not None:
        raise KeyTaken(
            f"{r.key} is already proposed by the change \"{owner.get('title') or row['changeName']}\". "
            "Edit that change, archive it, or pick a new key."
        )
    raise KeyTaken(f"{r.key} already exists in the spec. Mark it as modified in this change to replace its text, or pick a new key.")


async def propose_change(db: AsyncIOMotorDatabase, org_id: str, team_id: str, payload: ChangeProposeIn, author: str | None = None) -> dict:
    """An agent (or human) proposes a change directly, without files on disk."""
    name = slugify(payload.name)
    reqs: list[ParsedRequirement] = []
    for r in payload.requirements:
        group = slugify(r.group) if r.group else name
        key = r.key or f"{group}/{slugify(r.title)}"
        reqs.append(ParsedRequirement(
            key=key, title=r.title, statement=r.statement, group=group,
            source_path=f"changes/{name}", source_format="proposal", criteria=r.criteria,
            delta=r.delta, change_name=name, non_goals=[g.strip() for g in r.nonGoals if g.strip()],
        ))
    now = datetime.now(timezone.utc)
    for r in reqs:
        if r.delta in (DELTA_ADDED, None):
            await _claim_added_key(db, team_id, name, r, now)
    parsed = ParsedChange(
        name=name, title=payload.title, source_path=f"changes/{name}", source_format="proposal",
        summary=payload.summary, design=payload.design, non_goals=[g.strip() for g in payload.nonGoals if g.strip()],
        tasks=[{"text": t, "done": False} for t in payload.tasks], requirements=reqs,
    )
    return await _upsert_change(db, org_id, team_id, parsed, datetime.now(timezone.utc), author)


async def apply_merge(db: AsyncIOMotorDatabase, org_id: str, team_id: str, change: dict, now: datetime) -> None:
    """Fold a change's deltas into the live requirement set. Added and modified deltas
    become (or overwrite) active rows, removed deltas retire rows. Used when a change is
    marked merged in the UI and there is no baseline spec file to re-import."""
    for d in change.get("deltas", []):
        key = d.get("key")
        if not key:
            continue
        if d.get("delta") == DELTA_REMOVED:
            old = await db.requirements.find_one({"teamId": team_id, "key": key})
            if old:
                await snapshot(db, old, "merge", change.get("name"))
            await db.requirements.update_one(
                {"teamId": team_id, "key": key},
                {"$set": {"status": RequirementStatus.removed.value, "updatedAt": now}},
            )
            continue
        if d.get("delta") == DELTA_RENAMED:
            old = d.get("renamedFrom")
            if old:
                await db.requirements.update_one(
                    {"teamId": team_id, "key": old},
                    {"$set": {"key": key, "title": d.get("title") or key, "updatedAt": now}},
                )
            continue
        fields = {
            "status": RequirementStatus.active.value,
            "title": d.get("title") or key,
            "statement": d.get("statement", ""),
            "criteria": d.get("criteria", []),
            "nonGoals": d.get("nonGoals", []),
            "group": d.get("group") or key.split("/")[0],
            "changeName": None,
            "updatedAt": now,
        }
        existing = await db.requirements.find_one({"teamId": team_id, "key": key})
        if existing is None:
            await db.requirements.insert_one({
                "_id": str(ObjectId()), "orgId": org_id, "teamId": team_id, "key": key,
                "scenarios": [], "kind": "functional", "sourcePath": change.get("sourcePath") or "",
                "sourceFormat": change.get("sourceFormat") or "proposal", "citedPaths": [], "tags": [],
                "verdictCounts": {}, "createdAt": now, **fields,
            })
        else:
            await snapshot(db, existing, "merge", change.get("name"))
            await db.requirements.update_one({"_id": existing["_id"]}, {"$set": fields})


# --- Queries ---


def _stem(word: str) -> str:
    """Crude suffix stripping so 'tokens' matches 'token' and 'expiry' matches 'expire'.
    Deliberately tiny: this is a ranking hint, not search."""
    for suffix in ("ing", "ies", "ed", "es", "s", "y"):
        if len(word) - len(suffix) >= 4 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def _terms(text: str) -> list[str]:
    seen: list[str] = []
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(w) >= 3:
            st = _stem(w)
            if st not in seen:
                seen.append(st)
    return seen


def _score(r: dict, terms: list[str], files: list[str]) -> int:
    """Lexical relevance plus file overlap. Cited-path overlap dominates on purpose: a
    requirement that names the file a diff touches is the one the reviewer must see."""
    title = (r.get("title") or "").lower()
    body = " ".join([r.get("statement") or "", *r.get("criteria", [])]).lower()
    score = 0
    for t in terms:
        # Stem-prefix match with a short tail, so "token" hits "tokens" and "expir" hits "expiry".
        word = re.compile(r"\b" + re.escape(t) + r"\w{0,3}\b")
        if word.search(title):
            score += 6
        hits = len(word.findall(body))
        if hits:
            score += min(hits, 3) * 2
    cited = r.get("citedPaths", [])
    for f in files:
        f = clean_path(f)
        if not f:
            continue
        for c in cited:
            if c == f:
                score += 20
            elif "/" in c and f.startswith(c.rsplit("/", 1)[0] + "/"):
                score += 4  # same directory as a cited file: probably related
    return score


async def relevant_requirements(
    db: AsyncIOMotorDatabase, team_id: str | None, org_id: str, query: str, files: list[str], limit: int = 8,
    include_proposed: bool = True,
) -> list[dict]:
    q: dict = {"orgId": org_id, "status": {"$ne": RequirementStatus.removed.value}}
    if team_id:
        q["teamId"] = team_id
    if not include_proposed:
        q["status"] = RequirementStatus.active.value
    terms = _terms(query)
    scored: list[tuple[int, dict]] = []
    async for r in db.requirements.find(q):
        s = _score(r, terms, files)
        if s > 0:
            scored.append((s, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [{**requirement_out(r).model_dump(mode="json"), "score": s} for s, r in scored[:limit]]


async def requirements_citing(db: AsyncIOMotorDatabase, team_id: str, files: list[str]) -> list[dict]:
    """Requirements whose cited paths include any of `files` (exact path match)."""
    clean = [clean_path(f) for f in files if f and f.strip()]
    if not clean:
        return []
    cursor = db.requirements.find({
        "teamId": team_id, "status": {"$ne": RequirementStatus.removed.value},
        "citedPaths": {"$in": clean},
    })
    return [r async for r in cursor]


async def list_requirements(
    db: AsyncIOMotorDatabase, team_id: str, q: str | None, status: str | None, group: str | None,
    verdict: str | None, limit: int, offset: int,
) -> tuple[list[dict], int]:
    query: dict = {"teamId": team_id}
    query["status"] = status if status else {"$ne": RequirementStatus.removed.value}
    if group:
        query["group"] = group
    if verdict:
        query["lastVerdict"] = None if verdict == "none" else verdict
    if q and q.strip():
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        query["$or"] = [{"key": rx}, {"title": rx}, {"statement": rx}, {"criteria": rx}]
    total = await db.requirements.count_documents(query)
    cursor = db.requirements.find(query).sort([("group", 1), ("key", 1)]).skip(offset).limit(limit)
    return [r async for r in cursor], total


async def get_requirement(db: AsyncIOMotorDatabase, team_id: str, key_or_id: str) -> dict | None:
    r = await db.requirements.find_one({"teamId": team_id, "key": key_or_id})
    if r is None:
        r = await db.requirements.find_one({"teamId": team_id, "_id": key_or_id})
    return r


# --- Verification evidence ---


async def record_verification(
    db: AsyncIOMotorDatabase, org_id: str, team_id: str, payload: VerificationIn,
    actor: str, actor_name: str | None,
) -> dict:
    now = datetime.now(timezone.utc)
    ref = payload.ref.model_dump(exclude_none=True)
    recorded: list[dict] = []
    unknown: list[str] = []
    counts: dict[str, int] = {}

    for res in payload.results:
        req = await db.requirements.find_one({"teamId": team_id, "key": res.key})
        if req is None:
            unknown.append(res.key)
            continue
        ev = {
            "_id": str(ObjectId()),
            "orgId": org_id,
            "teamId": team_id,
            "requirementId": req["_id"],
            "requirementKey": res.key,
            "verdict": res.verdict.value,
            "criterion": res.criterion,
            "evidence": res.evidence,
            "files": [clean_path(f) for f in res.files],
            "ref": ref,
            "actor": actor,
            "keyName": actor_name,
            "at": now,
        }
        await db.evidence.insert_one(ev)
        update: dict = {
            "$set": {"lastVerdict": res.verdict.value, "lastVerifiedAt": now, "updatedAt": now},
            "$inc": {f"verdictCounts.{res.verdict.value}": 1},
        }
        # A satisfied or contradicted verdict names the files that implement the requirement.
        # That is better evidence of a cited path than anything typed by hand, so the
        # requirement links itself; the "cite the files" nudge disappears after the first verdict.
        if res.verdict in (Verdict.satisfied, Verdict.contradicted) and ev["files"]:
            update["$addToSet"] = {"citedPaths": {"$each": [f for f in ev["files"] if f and "://" not in f][:20]}}
        await db.requirements.update_one({"_id": req["_id"]}, update)
        counts[res.verdict.value] = counts.get(res.verdict.value, 0) + 1
        recorded.append(evidence_out(ev).model_dump(mode="json"))
        if res.verdict == Verdict.contradicted:
            # A contradiction is a decision for a human: code or spec. Open (or refresh)
            # the reconciliation row the review queue and the PR check both point at.
            from app.specs import notify
            from app.specs.hooks import schedule
            from app.specs.workflow import open_reconciliation

            await open_reconciliation(db, org_id, team_id, ev, req)
            schedule(notify.contradiction(db, team_id, req["key"], ref.get("pr"), res.criterion))

    # Requirements that cite a changed file but got no verdict in this run.
    assessed = {r.key for r in payload.results}
    uncovered: list[dict] = []
    if payload.changedFiles:
        for r in await requirements_citing(db, team_id, payload.changedFiles):
            if r["key"] not in assessed:
                uncovered.append({"key": r["key"], "title": r.get("title"), "citedPaths": r.get("citedPaths", [])})

    if ref.get("pr"):
        # Link the PR to any change whose deltas include a verified requirement.
        keys = list(assessed)
        await db.changes.update_many(
            {"teamId": team_id, "deltas.key": {"$in": keys}},
            {"$addToSet": {"prRefs": ref["pr"]}, "$set": {"updatedAt": now}},
        )

    await db.audit_log.insert_one({
        "_id": str(ObjectId()),
        "orgId": org_id,
        "teamId": team_id,
        "actor": actor,
        "keyName": actor_name,
        "action": "spec.verify",
        "resultCount": len(recorded),
        "verdicts": counts,
        "ref": ref,
        "at": now,
    })
    return {
        "recorded": len(recorded),
        "counts": counts,
        "unknownKeys": unknown,
        "uncovered": uncovered,
        "evidence": recorded,
    }


async def evidence_for(db: AsyncIOMotorDatabase, team_id: str, key: str, limit: int = 50) -> list[dict]:
    cursor = db.evidence.find({"teamId": team_id, "requirementKey": key}).sort("at", -1).limit(limit)
    return [e async for e in cursor]


async def recent_evidence(db: AsyncIOMotorDatabase, team_id: str, limit: int = 100, pr: str | None = None) -> list[dict]:
    q: dict = {"teamId": team_id}
    if pr:
        q["ref.pr"] = pr
    cursor = db.evidence.find(q).sort("at", -1).limit(limit)
    return [e async for e in cursor]


# --- Coverage report ---


async def coverage(db: AsyncIOMotorDatabase, team_id: str) -> dict:
    by_status: dict[str, int] = {}
    by_verdict: dict[str, int] = {"none": 0}
    by_group: dict[str, dict] = {}
    with_files = 0
    async for r in db.requirements.find({"teamId": team_id}, {"status": 1, "lastVerdict": 1, "group": 1, "citedPaths": 1}):
        st = r.get("status", "active")
        by_status[st] = by_status.get(st, 0) + 1
        if st == RequirementStatus.removed.value:
            continue
        v = r.get("lastVerdict") or "none"
        by_verdict[v] = by_verdict.get(v, 0) + 1
        g = by_group.setdefault(r.get("group", ""), {"group": r.get("group", ""), "total": 0, "verified": 0, "contradicted": 0})
        g["total"] += 1
        if r.get("lastVerdict"):
            g["verified"] += 1
        if r.get("lastVerdict") == Verdict.contradicted.value:
            g["contradicted"] += 1
        if r.get("citedPaths"):
            with_files += 1
    live = sum(v for k, v in by_status.items() if k != RequirementStatus.removed.value)
    change_counts: dict[str, int] = {}
    async for c in db.changes.find({"teamId": team_id}, {"status": 1}):
        change_counts[c.get("status", "proposed")] = change_counts.get(c.get("status", "proposed"), 0) + 1
    return {
        "requirementCount": live,
        "byStatus": by_status,
        "byVerdict": by_verdict,
        "verifiedCount": live - by_verdict.get("none", 0),
        "withCitedFiles": with_files,
        "byGroup": sorted(by_group.values(), key=lambda g: (g["verified"] / g["total"] if g["total"] else 0, -g["total"])),
        "changes": change_counts,
    }
