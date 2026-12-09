import { useEffect, useState } from "react";
import { apiRequest } from "../../lib/api";
import { Change, Evidence, HistoryVersion, Lint, LintFinding, Requirement, prUrl } from "../../lib/specs";
import { timeAgo } from "../shared";
import { AgentPrompt } from "../Guide";
import { Term } from "../guidance";
import { StatusPill, VerdictPill } from "./RequirementsView";

type Detail = Requirement & { evidence: Evidence[]; changes: Change[] };

export function RequirementDetail({ token, teamId, reqKey, canEdit, onOpenChange, onBack }: {
  token: string;
  teamId: string;
  reqKey: string;
  canEdit: boolean;
  onOpenChange: (name: string) => void;
  onBack: () => void;
}) {
  const [data, setData] = useState<Detail | null>(null);
  const [lint, setLint] = useState<LintFinding[]>([]);
  const [versions, setVersions] = useState<HistoryVersion[] | null>(null);
  const [openDiff, setOpenDiff] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState(false);
  const [statement, setStatement] = useState("");
  const [criteria, setCriteria] = useState("");
  const [files, setFiles] = useState("");
  const [tests, setTests] = useState("");
  const [nonGoals, setNonGoals] = useState("");
  const [busy, setBusy] = useState(false);

  function load() {
    apiRequest<Detail>(`/api/teams/${teamId}/requirements/${reqKey}`, { token })
      .then((d) => { setData(d); setStatement(d.statement); setCriteria(d.criteria.join("\n")); setFiles(d.citedPaths.join("\n")); setTests((d.citedTests ?? []).join("\n")); setNonGoals((d.nonGoals ?? []).join("\n")); })
      .catch((e) => setError(e instanceof Error ? e.message : "Could not load"));
    apiRequest<Lint>(`/api/teams/${teamId}/specs/lint`, { token })
      .then((l) => setLint(l.findings.filter((f) => f.key === reqKey))).catch(() => undefined);
    apiRequest<{ versions: HistoryVersion[] }>(`/api/teams/${teamId}/requirements/${reqKey}/history`, { token })
      .then((h) => setVersions(h.versions)).catch(() => setVersions([]));
  }
  useEffect(() => { setData(null); setEditing(false); load(); /* eslint-disable-next-line */ }, [teamId, reqKey, token]);

  async function save() {
    setBusy(true); setError("");
    try {
      await apiRequest(`/api/teams/${teamId}/requirements/${reqKey}`, {
        method: "PATCH", token,
        body: {
          statement,
          criteria: criteria.split("\n").map((s) => s.trim()).filter(Boolean),
          citedPaths: files.split("\n").map((s) => s.trim()).filter(Boolean),
          citedTests: tests.split("\n").map((s) => s.trim()).filter(Boolean),
          nonGoals: nonGoals.split("\n").map((s) => s.trim()).filter(Boolean),
        },
      });
      setEditing(false); load();
    } catch (e) { setError(e instanceof Error ? e.message : "Could not save"); }
    finally { setBusy(false); }
  }

  async function setStatus(status: Requirement["status"]) {
    await apiRequest(`/api/teams/${teamId}/requirements/${reqKey}`, { method: "PATCH", token, body: { status } });
    load();
  }
  async function remove() {
    if (!confirm(data?.status === "proposed" ? "Delete this proposed requirement?" : "Mark this requirement removed? History is kept.")) return;
    const r = await apiRequest<{ outcome: string }>(`/api/teams/${teamId}/requirements/${reqKey}`, { method: "DELETE", token });
    if (r.outcome === "deleted") onBack(); else load();
  }

  if (error && !data) return <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>;
  if (!data) return <div className="ws-empty-sm">Loading…</div>;

  return (
    <div className="ws-grid" style={{ gap: 16, maxWidth: 1100 }}>
      <div className="spec-head">
        <div>
          <button className="ws-linklike" onClick={onBack}>← All requirements</button>
          <h2 style={{ margin: "6px 0 4px" }}><code className="spec-key">{data.key}</code> {data.title}</h2>
          <div className="spec-sub">
            <StatusPill status={data.status} /> <VerdictPill verdict={data.lastVerdict} />
            <span> · {data.criteria.length} criteria{data.citedPaths.length ? ` · ${data.citedPaths.length} file${data.citedPaths.length === 1 ? "" : "s"}` : ""}</span>
            {data.changeName && <span> · proposed in <button className="ws-linklike" onClick={() => onOpenChange(data.changeName!)}>{data.changeName}</button></span>}
          </div>
        </div>
        {canEdit && (
          <div style={{ display: "flex", gap: 8 }}>
            {!editing ? <button className="ws-btn sm" onClick={() => setEditing(true)}>Edit</button> : (
              <>
                <button className="ws-btn sm primary" disabled={busy} onClick={save}>{busy ? "Saving…" : "Save"}</button>
                <button className="ws-btn sm" disabled={busy} onClick={() => { setEditing(false); setStatement(data.statement); setCriteria(data.criteria.join("\n")); setFiles(data.citedPaths.join("\n")); setTests((data.citedTests ?? []).join("\n")); setNonGoals((data.nonGoals ?? []).join("\n")); }}>Cancel</button>
              </>
            )}
            {data.status !== "removed" ? (
              <button className="ws-btn sm danger" onClick={remove}>{data.status === "proposed" ? "Delete" : "Remove"}</button>
            ) : (
              <button className="ws-btn sm" onClick={() => setStatus("active")}>Restore</button>
            )}
          </div>
        )}
      </div>
      {error && <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>}

      <div className="ws-grid ws-cols2" style={{ alignItems: "start" }}>
        <div className="ws-card spec-main">
          <section>
            <h3 className="ws-sec-title">Statement</h3>
            {editing ? <textarea className="ws-input spec-textarea" rows={3} value={statement} onChange={(e) => setStatement(e.target.value)} />
              : <p className="spec-statement">{data.statement || <em style={{ color: "var(--text-muted)" }}>No statement</em>}</p>}
          </section>
          <section>
            <h3 className="ws-sec-title"><Term id="criterion">Acceptance criteria</Term></h3>
            {editing ? (
              <>
                <textarea className="ws-input spec-textarea" rows={6} value={criteria} onChange={(e) => setCriteria(e.target.value)} placeholder="One criterion per line: WHEN … THEN …" />
                <p className="spec-hint">One per line. WHEN/THEN wording makes the verifier's job unambiguous.</p>
              </>
            ) : data.criteria.length === 0 ? (
              <div className="ws-empty-sm">No criteria yet.</div>
            ) : (
              <ol className="spec-criteria">{data.criteria.map((c, i) => <li key={i}>{c}</li>)}</ol>
            )}
          </section>
          {(editing || (data.nonGoals ?? []).length > 0) && (
            <section>
              <h3 className="ws-sec-title"><Term id="nonGoals">Non-goals</Term></h3>
              {editing ? (
                <>
                  <textarea className="ws-input spec-textarea" rows={2} value={nonGoals} onChange={(e) => setNonGoals(e.target.value)} placeholder="One per line: what this requirement deliberately does not cover" />
                  <p className="spec-hint">Agents that prime on this requirement are told not to build these.</p>
                </>
              ) : <ul className="spec-nongoals">{(data.nonGoals ?? []).map((g, i) => <li key={i}>{g}</li>)}</ul>}
            </section>
          )}
          {(editing || data.citedPaths.length > 0) && (
            <section>
              <h3 className="ws-sec-title"><Term id="citedFiles">Cited files</Term></h3>
              {editing ? (
                <>
                  <textarea className="ws-input spec-textarea" rows={3} value={files} onChange={(e) => setFiles(e.target.value)} placeholder="backend/app/api/auth.py" />
                  <p className="spec-hint">One repo path per line. A PR touching any of these is checked against this requirement.</p>
                </>
              ) : <div className="ws-tagchips">{data.citedPaths.map((p) => <span className="ws-tagchip" key={p}><code>{p}</code></span>)}</div>}
            </section>
          )}
          {(editing || (data.citedTests ?? []).length > 0) && (
            <section>
              <h3 className="ws-sec-title">Tests that prove it</h3>
              {editing ? (
                <>
                  <textarea className="ws-input spec-textarea" rows={2} value={tests} onChange={(e) => setTests(e.target.value)} placeholder="tests/test_auth.py::test_expiry" />
                  <p className="spec-hint">Test ids or name fragments. CI results for these become verdicts. A requirement key inside a test name also matches.</p>
                </>
              ) : <div className="ws-tagchips">{data.citedTests.map((t) => <span className="ws-tagchip" key={t}><code>{t}</code></span>)}</div>}
            </section>
          )}
          {lint.some((f) => f.severity !== "info") && (
            <section>
              <h3 className="ws-sec-title"><Term id="lint">Spec lint</Term></h3>
              {lint.filter((f) => f.severity !== "info").map((f, i) => (
                <div className="spec-lint" key={i} data-sev={f.severity}>
                  <b>{f.severity}</b> {f.message} <span className="spec-hint">{f.suggestion}</span>
                </div>
              ))}
            </section>
          )}
        </div>
        <div className="ws-grid" style={{ gap: 16 }}>
          {!editing && <RequirementGuidance data={data} lintErrors={lint.filter((f) => f.severity === "error").length} canEdit={canEdit} onEdit={() => setEditing(true)} onOpenChange={onOpenChange} />}
          <div className="ws-card">
            <h3 className="ws-sec-title">Verified <span className="spec-sub">({data.evidence.length} verdict{data.evidence.length === 1 ? "" : "s"})</span></h3>
            {data.evidence.length === 0 ? (
              <div className="ws-empty-sm">No verdicts yet. An agent posts them with record_verification before a PR.</div>
            ) : data.evidence.map((e, i) => <EvidenceRow key={e.id} e={e} collapsed={i > 0} />)}
          </div>
          <details className="ws-fold">
            <summary>Related changes and history <span className="spec-sub">({data.changes.length} change{data.changes.length === 1 ? "" : "s"}, {versions?.length ?? 0} revision{versions?.length === 1 ? "" : "s"})</span></summary>
            <div className="ws-fold-body">
              {data.changes.length > 0 && <>
                <h4>Changes touching this requirement</h4>
                {data.changes.map((c) => {
                  const d = c.deltas.find((x) => x.key === data.key);
                  return (
                    <div className="ws-attn-row" key={c.id} onClick={() => onOpenChange(c.name)}>
                      <span className="t">{c.title}</span>
                      <span className="meta">{d?.delta ?? ""} · {c.status.replace("_", " ")}</span>
                    </div>
                  );
                })}
              </>}
              <h4>History</h4>
              {!versions || versions.length === 0 ? <div className="ws-empty-sm">No earlier revisions.</div> : versions.map((v) => (
                <div className="spec-evidence" key={v.id}>
                  <div className="spec-evidence-head">
                    <span className="st-badge st-draft">{v.reason}</span>
                    <span className="spec-sub">{v.actor ?? "system"} · {timeAgo(v.supersededAt)}</span>
                    <button className="ws-linklike" style={{ marginLeft: "auto", fontSize: 12 }} onClick={() => setOpenDiff(openDiff === v.id ? null : v.id)}>{openDiff === v.id ? "Hide diff" : "Show diff"}</button>
                  </div>
                  {openDiff === v.id && <pre className="spec-diff">{v.diff.split("\n").map((line, i) => <span key={i} className={line.startsWith("+") && !line.startsWith("+++") ? "add" : line.startsWith("-") && !line.startsWith("---") ? "del" : line.startsWith("@@") ? "hunk" : ""}>{line}{"\n"}</span>)}</pre>}
                </div>
              ))}
            </div>
          </details>
        </div>
      </div>
    </div>
  );
}

export function EvidenceRow({ e, collapsed = false }: { e: Evidence; collapsed?: boolean }) {
  const [open, setOpen] = useState(!collapsed);
  const [full, setFull] = useState(false);
  const url = prUrl(e.ref.pr);
  const long = (e.evidence?.length ?? 0) > 220;
  return (
    <div className={`spec-evidence${open ? "" : " closed"}`}>
      <button className="spec-evidence-head spec-evidence-toggle" onClick={() => setOpen((o) => !o)}>
        <VerdictPill verdict={e.verdict} />
        <span className="spec-sub">
          {url ? <a href={url} target="_blank" rel="noreferrer" onClick={(ev) => ev.stopPropagation()}>{e.ref.pr}</a> : (e.ref.pr ?? e.ref.commit?.slice(0, 8) ?? "no ref")}
          {" · "}{e.actor}{e.keyName ? ` (${e.keyName})` : ""} · {timeAgo(e.at)}
        </span>
        <span className="spec-sub" style={{ marginLeft: "auto" }}>{open ? "▾" : "▸"}</span>
      </button>
      {open && (
        <div className="spec-evidence-body">
          {e.criterion && <div className="spec-sub"><b>criterion:</b> {e.criterion}</div>}
          {e.evidence && <div className={`spec-sub${long && !full ? " clamp3" : ""}`}><b>evidence:</b> {e.evidence}</div>}
          {long && <button className="ws-linklike" style={{ fontSize: 12 }} onClick={() => setFull((f) => !f)}>{full ? "show less" : "show full evidence"}</button>}
          {e.files.length > 0 && <div className="ws-tagchips" style={{ marginTop: 6 }}>{e.files.map((f) => <span className="ws-tagchip" key={f}><code>{f}</code></span>)}</div>}
        </div>
      )}
    </div>
  );
}

// What to do with this requirement right now. One box, one recommendation, in order of what
// blocks the loop: it must be live, it must be testable, then it must be verified.
function RequirementGuidance({ data, lintErrors, canEdit, onEdit, onOpenChange }: {
  data: Detail; lintErrors: number; canEdit: boolean; onEdit: () => void; onOpenChange: (name: string) => void;
}) {
  const verifyPrompt = `Verify requirement ${data.key} against the current code. Call verify_plan for the files it cites, check every acceptance criterion, then record_verification with a verdict per criterion and the evidence you found.`;
  if (data.status === "removed") return null;
  if (data.status === "proposed") {
    return (
      <div className="gd-box slim">
        <p><b>Not live yet.</b> Proposed in a change; agents see it as pending until that merges.</p>
        {data.changeName && <button className="ws-btn sm primary" onClick={() => onOpenChange(data.changeName!)}>Open the change</button>}
      </div>
    );
  }
  if (data.criteria.length === 0 || lintErrors > 0) {
    return (
      <div className="gd-box">
        <h3>Make it testable</h3>
        <p>{data.criteria.length === 0 ? "There are no acceptance criteria, so nothing can be verified. " : `${lintErrors} lint error${lintErrors === 1 ? "" : "s"} below. `}
          Write one criterion per line as WHEN … THEN …, with a number or a named outcome the verifier can check.</p>
        {canEdit && <div className="acts"><button className="ws-btn sm primary" onClick={onEdit}>Edit criteria</button></div>}
      </div>
    );
  }
  if (data.lastVerdict === "contradicted") {
    return (
      <div className="gd-box slim">
        <p><b>Code and spec disagree.</b> The last verdict was a contradiction. Decide in Review which side is right.</p>
      </div>
    );
  }
  if (data.evidence.length === 0) {
    return (
      <div className="gd-box">
        <h3>Never verified</h3>
        <p>Paste this into your coding agent, or wait for the next task that touches the cited files.</p>
        <AgentPrompt label="Ask your agent" text={verifyPrompt} />
      </div>
    );
  }
  if (data.citedPaths.length === 0) {
    return (
      <div className="gd-box slim">
        <p><b>Cite the files.</b> Without paths, a PR that changes this behavior is not matched to it. The next verdict that names files fills this in; add them now if you know them.</p>
        {canEdit && <button className="ws-btn sm primary" onClick={onEdit}>Add files</button>}
      </div>
    );
  }
  return null;
}
