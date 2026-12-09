import { useEffect, useMemo, useState } from "react";
import { apiRequest } from "../../lib/api";
import { Coverage, Requirement, VERDICT_BG, VERDICT_COLOR, Verdict } from "../../lib/specs";
import { timeAgo } from "../shared";
import { RequirementForm } from "./RequirementForm";
import { Coach, HintLevelPrompt, Term } from "../guidance";
import { SetupChecklist } from "../Guide";
import { Guide, GuideTarget } from "../../lib/specs";
import { NewChangeDialog } from "./NewChangeDialog";

export function VerdictPill({ verdict }: { verdict: Verdict | null }) {
  if (!verdict) return <span className="ty-pill" style={{ color: "var(--text-muted)" }}>not verified</span>;
  return <span className="ty-pill" style={{ background: VERDICT_BG[verdict], color: VERDICT_COLOR[verdict] }}>{verdict}</span>;
}

export function StatusPill({ status }: { status: Requirement["status"] }) {
  const cls = status === "active" ? "st-active" : status === "proposed" ? "st-draft" : "st-deprecated";
  return <span className={`st-badge ${cls}`}>{status}</span>;
}

export function RequirementsView({ token, teamId, canEdit, guide, onGoTarget, onOpen, onSetup, onOpenChange, onOpenLearn, initialAction, initialFilter }: {
  token: string;
  teamId: string;
  canEdit: boolean;
  guide: Guide | null;
  onGoTarget: (t: GuideTarget) => void;
  onOpen: (key: string) => void;
  onSetup: () => void;
  onOpenChange: (name: string) => void;
  onOpenLearn: () => void;
  initialAction?: string | null;
  initialFilter?: string | null;
}) {
  const [rows, setRows] = useState<Requirement[] | null>(null);
  const [dialog, setDialog] = useState<"new" | "draft" | "extract" | null>(initialAction === "draft" || initialAction === "extract" || initialAction === "new" ? initialAction : null);
  const [problems, setProblems] = useState<Set<string> | null>(null);
  const [cov, setCov] = useState<Coverage | null>(null);
  const [q, setQ] = useState("");
  const [group, setGroup] = useState("");
  const [status, setStatus] = useState("");
  const [verdict] = useState("");
  const [onlyProblems, setOnlyProblems] = useState(initialFilter === "lint");
  const [error, setError] = useState("");

  function load() {
    apiRequest<{ requirements: Requirement[]; total: number }>(`/api/teams/${teamId}/requirements?limit=500&status=`, { token })
      .then((p) => setRows(p.requirements))
      .catch((e) => setError(e instanceof Error ? e.message : "Could not load requirements"));
    apiRequest<Coverage>(`/api/teams/${teamId}/specs/coverage`, { token }).then(setCov).catch(() => undefined);
    apiRequest<{ findings: { key: string; severity: string }[] }>(`/api/teams/${teamId}/specs/lint`, { token })
      .then((l) => setProblems(new Set(l.findings.filter((f) => f.severity === "error").map((f) => f.key)))).catch(() => undefined);
  }
  useEffect(() => { setRows(null); setError(""); load(); /* eslint-disable-next-line */ }, [teamId, token]);

  const groups = useMemo(() => Array.from(new Set((rows ?? []).map((r) => r.group))).sort(), [rows]);

  const dialogs = (
    <>
      {dialog === "new" && <RequirementForm token={token} teamId={teamId} groups={groups} onClose={() => setDialog(null)} onCreated={(r) => { setDialog(null); load(); onOpen(r.key); }} />}
      {(dialog === "draft" || dialog === "extract") && <NewChangeDialog token={token} teamId={teamId} extract={dialog === "extract"} onClose={() => setDialog(null)} onCreated={(c) => { setDialog(null); onOpenChange(c.name); }} />}
    </>
  );
  const actions = canEdit && (
    <details className="ws-menu">
      <summary className="ws-btn primary">+ Add requirements</summary>
      <div onClick={(e) => { (e.currentTarget.closest("details") as HTMLDetailsElement).open = false; }}>
        <button onClick={() => setDialog("draft")}><b>Describe a feature</b><span>Get a draft to review</span></button>
        <button onClick={() => setDialog("extract")}><b>Extract from the repo</b><span>From README, docs, and tests</span></button>
        <button onClick={onSetup}><b>Import spec files</b><span>OpenSpec, Spec Kit, Kiro, markdown</span></button>
        <button onClick={() => setDialog("new")}><b>Write one by hand</b><span>Group, title, criteria, files</span></button>
      </div>
    </details>
  );

  const filtered = useMemo(() => {
    const needle = q.trim().toLowerCase();
    return (rows ?? []).filter((r) => {
      if (status ? r.status !== status : r.status === "removed") return false;
      if (group && r.group !== group) return false;
      if (verdict === "none" ? r.lastVerdict !== null : verdict && r.lastVerdict !== verdict) return false;
      if (onlyProblems && !(problems?.has(r.key))) return false;
      if (needle && !(r.key + " " + r.title + " " + r.statement + " " + r.criteria.join(" ")).toLowerCase().includes(needle)) return false;
      return true;
    });
  }, [rows, q, group, status, verdict, onlyProblems, problems]);

  if (error) return <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>;
  if (rows === null) return <div className="ws-empty-sm">Loading requirements…</div>;

  if (rows.length === 0) {
    return (
      <>
        {dialogs}
        <div className="hm-empty">
          <HintLevelPrompt onOpenLearn={onOpenLearn} />
          <h2>Set up the loop</h2>
          <p className="ws-lede">Four steps. The first takes five minutes; the rest are one paste each.</p>
          <h3 className="ws-sec-title ws-ways-title">Four ways to get requirements in</h3>
          <p className="ws-lede">All of them end in requirements with stable keys, acceptance criteria, and the files that implement them.</p>
          <div className="ws-ways">
            <div className="ws-card spec-card" onClick={() => canEdit && setDialog("draft")}><b>Describe a feature</b><div className="spec-sub">Write what should change in plain language. A draft with requirements, tasks, and questions comes back for review.</div></div>
            <div className="ws-card spec-card" onClick={() => canEdit && setDialog("extract")}><b>Extract from the repo</b><div className="spec-sub">Turn the README, docs, and tests of a connected repo into candidate requirements for what the code already does.</div></div>
            <div className="ws-card spec-card" onClick={onSetup}><b>Import spec files</b><div className="spec-sub">OpenSpec, Spec Kit, Kiro, or markdown with requirement headings, from the repo or your machine.</div></div>
            <div className="ws-card spec-card" onClick={() => canEdit && setDialog("new")}><b>Write one by hand</b><div className="spec-sub">Group, title, statement, criteria, files, tests.</div></div>
          </div>
          <p className="ws-lede">New to spec-driven development? <button className="ws-linklike" onClick={onOpenLearn}>Take the course</button>. It uses a sample project, so you can try every step in here first.</p>
        </div>
      </>
    );
  }

  const byV = cov?.byVerdict ?? {};
  return (
    <div className="ws-grid" style={{ gap: 18 }}>
      {dialogs}
      <HintLevelPrompt onOpenLearn={onOpenLearn} />
      <Coach id="spec-requirements" title="What lives here">
        A <Term id="requirement">requirement</Term> is one thing the system must do, with <Term id="criterion">acceptance criteria</Term> an
        agent can judge and the <Term id="citedFiles">cited files</Term> that implement it. Editing one goes through a <Term id="change">change</Term>,
        so the spec never moves without review.
      </Coach>
      {cov && (
        <p className="spec-summary">{cov.requirementCount} requirement{cov.requirementCount === 1 ? "" : "s"} · {cov.verifiedCount} verified{byV.contradicted ? <> · <span style={{ color: VERDICT_COLOR.contradicted, fontWeight: 600 }}>{byV.contradicted} contradicted</span></> : null}{cov.byStatus.proposed ? ` · ${cov.byStatus.proposed} proposed in open changes` : ""}</p>
      )}

      <div className="ws-filters" style={{ alignItems: "center" }}>
        <div className="ws-search"><input placeholder="Search key, title, statement, criteria" value={q} onChange={(e) => setQ(e.target.value)} /></div>
        <select className="ws-select" value={group} onChange={(e) => setGroup(e.target.value)}>
          <option value="">All groups</option>
          {groups.map((g) => <option key={g} value={g}>{g}</option>)}
        </select>
        <select className="ws-select" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">Active + proposed</option>
          <option value="active">Active</option>
          <option value="proposed">Proposed</option>
          <option value="removed">Removed</option>
        </select>
        <label className="ws-check" title="Requirements with a lint error: missing or unverifiable criteria">
          <input type="checkbox" checked={onlyProblems} onChange={(e) => setOnlyProblems(e.target.checked)} /> needs work{problems && problems.size ? ` (${problems.size})` : ""}
        </label>
        <span style={{ marginLeft: "auto" }}>{actions}</span>
      </div>

      <table className="ws-table spec-table">
        <thead><tr><th>Requirement</th><th>Status</th><th>Last verdict</th><th>Verified</th></tr></thead>
        <tbody>
          {filtered.map((r) => (
            <tr key={r.id} className="spec-row" onClick={() => onOpen(r.key)}>
              <td>
                <div className="spec-title">{r.title}</div>
                <div className="spec-sub"><code className="spec-key">{r.key}</code> · {r.criteria.length} criteria{r.changeName ? ` · in ${r.changeName}` : ""}</div>
              </td>
              <td><StatusPill status={r.status} /></td>
              <td><VerdictPill verdict={r.lastVerdict} /></td>
              <td style={{ color: "var(--text-muted)", whiteSpace: "nowrap" }}>{r.lastVerifiedAt ? timeAgo(r.lastVerifiedAt) : "never"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
