import { Fragment, useEffect, useState } from "react";
import { apiRequest, Member, Org, Team } from "../../lib/api";

// Building blocks composed by Review, Insights, and Settings. Each is self-contained: it loads
// its own data and saves its own settings.
import {
  Evidence, GitHubLink, GitLabLink, ImportResult, LlmConfig, Question, Reconciliation, SpecReport, StaleReport, TrackerConfig, VERDICT_COLOR, prUrl, SpecCan, SpecRole, SPEC_ROLE_DOES, SPEC_ROLE_LABEL, RunnerStatus,
} from "../../lib/specs";
import { timeAgo } from "../shared";
import { Coach, Term, Why } from "../guidance";
import { VerdictPill } from "./RequirementsView";


// --- Needs a decision: open reconciliations and open questions ---

export function DecideTab({ token, teamId, can, onOpenRequirement, onOpenChange }: {
  token: string; teamId: string; can: SpecCan; onOpenRequirement: (k: string) => void; onOpenChange: (n: string) => void;
}) {
  const [recons, setRecons] = useState<Reconciliation[] | null>(null);
  const [questions, setQuestions] = useState<Question[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [editing, setEditing] = useState<Record<string, { note: string; criteria: string; open: boolean }>>({});
  const [answers, setAnswers] = useState<Record<string, string>>({});

  function load() {
    apiRequest<{ reconciliations: Reconciliation[] }>(`/api/teams/${teamId}/reconciliations?status=open`, { token })
      .then((p) => setRecons(p.reconciliations)).catch((e) => setError(e instanceof Error ? e.message : "Could not load"));
    apiRequest<{ questions: Question[] }>(`/api/teams/${teamId}/questions?status=open`, { token })
      .then((p) => setQuestions(p.questions)).catch(() => undefined);
  }
  useEffect(() => { setRecons(null); load(); /* eslint-disable-next-line */ }, [teamId, token]);

  async function resolve(r: Reconciliation, decision: "code_right" | "spec_right" | "dismissed") {
    setBusy(r.id); setError("");
    const ed = editing[r.id];
    const body: Record<string, unknown> = { decision, note: ed?.note || null };
    if (decision === "code_right" && ed?.criteria.trim()) body.criteria = ed.criteria.split("\n").map((s) => s.trim()).filter(Boolean);
    try { await apiRequest(`/api/teams/${teamId}/reconciliations/${r.id}/resolve`, { method: "POST", token, body }); load(); }
    catch (e) { setError(e instanceof Error ? e.message : "Could not resolve"); }
    finally { setBusy(""); }
  }
  async function answer(q: Question, dismiss = false) {
    setBusy(q.id);
    try { await apiRequest(`/api/teams/${teamId}/questions/${q.id}`, { method: "PATCH", token, body: { answer: answers[q.id] ?? "", dismiss } }); load(); }
    catch (e) { setError(e instanceof Error ? e.message : "Could not answer"); }
    finally { setBusy(""); }
  }

  if (error) return <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>;
  if (recons === null) return <div className="ws-empty-sm">Loading…</div>;
  if (recons.length === 0 && questions.length === 0) {
    return (
      <div className="ws-empty">
        <h2>Nothing waiting on you</h2>
        <p>Contradictions found during verification and questions raised before implementation land here. Each one is a decision only a person can make.</p>
      </div>
    );
  }

  return (
    <div className="ws-grid" style={{ gap: 16 }}>
      {recons.length > 0 && (
        <div className="ws-card">
          <h3 className="ws-sec-title"><Term id="contradiction">Contradictions</Term></h3>
          <p className="spec-hint" style={{ marginTop: 0 }}>The code broke a criterion. Decide which side is right. <b>Code is right</b> updates the spec through a reviewed change; <b>Spec is right</b> opens a fix task an agent claims; <b>Dismiss</b> records a false positive and counts against the verifier.</p>
          {recons.map((r) => {
            const ed = editing[r.id] ?? { note: "", criteria: "", open: false };
            const url = prUrl(r.ref.pr);
            return (
              <div className="spec-recon" key={r.id}>
                <div className="spec-recon-head">
                  <button className="ws-linklike" onClick={() => onOpenRequirement(r.requirementKey)}><code className="spec-key">{r.requirementKey}</code></button>
                  <span className="spec-title" style={{ fontWeight: 600 }}>{r.requirementTitle}</span>
                  <span className="spec-sub" style={{ marginLeft: "auto" }}>
                    {url ? <a href={url} target="_blank" rel="noreferrer">{r.ref.pr}</a> : (r.ref.pr ?? r.ref.commit?.slice(0, 8) ?? "")} · {r.raisedBy ?? "agent"} · {timeAgo(r.createdAt)}
                  </span>
                </div>
                {r.criterion && <div className="spec-sub"><b>criterion:</b> {r.criterion}</div>}
                {r.evidence && <div className="spec-sub"><b>evidence:</b> {r.evidence}</div>}
                {r.files.length > 0 && <div className="spec-sub">{r.files.map((f) => <code key={f} style={{ marginRight: 6 }}>{f}</code>)}</div>}
                {!can.decide_spec && !can.decide_code && (
                  <div className="spec-sub">A product owner or a developer decides this. Your spec role can only read it.</div>
                )}
                {(can.decide_spec || can.decide_code) && (
                  <div className="spec-recon-actions">
                    <input className="ws-input" placeholder="Note (optional)" value={ed.note} onChange={(e) => setEditing((s) => ({ ...s, [r.id]: { ...ed, note: e.target.value } }))} />
                    {can.decide_spec && <button className="ws-btn sm" disabled={busy === r.id} onClick={() => setEditing((s) => ({ ...s, [r.id]: { ...ed, open: !ed.open } }))}>{ed.open ? "Hide" : "Edit criteria"}</button>}
                    <button className="ws-btn sm primary" disabled={busy === r.id || !can.decide_spec} title={can.decide_spec ? "The spec changes to match the code" : "Changing the spec is a product owner's decision"} onClick={() => resolve(r, "code_right")}>Code is right</button>
                    <button className="ws-btn sm primary" disabled={busy === r.id || !can.decide_code} title={can.decide_code ? "A task is created to fix the code" : "Sending the code back is a developer's decision"} onClick={() => resolve(r, "spec_right")}>Spec is right</button>
                    <button className="ws-btn sm" disabled={busy === r.id || !can.decide_code} title={can.decide_code ? "Record a false alarm" : "Dismissing a verdict is a developer's decision"} onClick={() => resolve(r, "dismissed")}>Dismiss</button>
                  </div>
                )}
                {ed.open && (
                  <div style={{ marginTop: 8 }}>
                    <textarea className="ws-input spec-textarea" rows={4} placeholder="New acceptance criteria for 'Code is right', one per line" value={ed.criteria} onChange={(e) => setEditing((s) => ({ ...s, [r.id]: { ...ed, criteria: e.target.value } }))} />
                    <p className="spec-hint">Leave empty to keep the current criteria and append your note as a new one.</p>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
      {questions.length > 0 && (
        <div className="ws-card">
          <h3 className="ws-sec-title">Open questions</h3>
          {questions.map((q) => (
            <div className="spec-question" key={q.id}>
              <div className="spec-title">{q.question}</div>
              <div className="spec-sub">
                {q.changeName && <>in <button className="ws-linklike" onClick={() => onOpenChange(q.changeName!)}>{q.changeName}</button> · </>}
                {q.requirementKey && <><code>{q.requirementKey}</code> · </>}
                asked by {q.askedBy ?? "agent"} {timeAgo(q.createdAt)}
              </div>
              {can.discuss && (
                <div className="spec-answer">
                  {q.options.length > 0 && (
                    <div className="ws-tagchips" style={{ marginBottom: 6 }}>
                      {q.options.map((o) => <button key={o} className={`ws-tagchip spec-option${answers[q.id] === o ? " on" : ""}`} onClick={() => setAnswers((a) => ({ ...a, [q.id]: o }))}>{o}</button>)}
                    </div>
                  )}
                  <div style={{ display: "flex", gap: 6 }}>
                    <input className="ws-input" placeholder="Answer" value={answers[q.id] ?? ""} onChange={(e) => setAnswers((a) => ({ ...a, [q.id]: e.target.value }))} />
                    <button className="ws-btn sm primary" disabled={busy === q.id || !(answers[q.id] ?? "").trim()} onClick={() => answer(q)}>Answer</button>
                    <button className="ws-btn sm" disabled={busy === q.id} onClick={() => answer(q, true)}>Dismiss</button>
                  </div>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// --- History: evidence grouped by PR, plus GitHub check state ---

type PrCheck = { repo: string; prNumber: number; headSha: string; checkRunId: number | null; status: string; conclusion?: string; counts?: Record<string, number>; updatedAt: string; lastError?: string };

export function HistoryTab({ token, teamId, onOpenRequirement }: { token: string; teamId: string; onOpenRequirement?: (k: string) => void }) {
  const [evidence, setEvidence] = useState<Evidence[] | null>(null);
  const [checks, setChecks] = useState<PrCheck[]>([]);
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [onlyBad, setOnlyBad] = useState(false);
  const [q, setQ] = useState("");
  useEffect(() => {
    apiRequest<{ evidence: Evidence[] }>(`/api/teams/${teamId}/specs/evidence?limit=300`, { token }).then((p) => setEvidence(p.evidence)).catch(() => setEvidence([]));
    apiRequest<{ checks: PrCheck[] }>(`/api/teams/${teamId}/github/checks`, { token }).then((p) => setChecks(p.checks)).catch(() => undefined);
  }, [teamId, token]);
  if (evidence === null) return <div className="ws-empty-sm">Loading…</div>;
  if (evidence.length === 0) return <div className="ws-empty"><h2>No verdicts yet</h2><p>A <Term id="verdict">verdict</Term> is an agent's judgement of one <Term id="criterion">acceptance criterion</Term> against a diff, recorded before the pull request opens. They will appear here grouped by pull request.</p></div>;

  const needle = q.trim().toLowerCase();
  const shown = evidence.filter((e) => (!onlyBad || e.verdict === "contradicted") && (!needle || `${e.requirementKey} ${e.criterion ?? ""} ${e.evidence ?? ""}`.toLowerCase().includes(needle)));
  const groups = new Map<string, Evidence[]>();
  for (const e of shown) {
    const k = e.ref.pr ?? (e.ref.commit ? `commit ${e.ref.commit.slice(0, 8)}` : "no ref");
    groups.set(k, [...(groups.get(k) ?? []), e]);
  }
  const toggle = (id: string) => setOpen((o) => { const n = new Set(o); if (n.has(id)) n.delete(id); else n.add(id); return n; });

  return (
    <div className="ws-grid" style={{ gap: 14 }}>
      <div className="ws-filters" style={{ alignItems: "center" }}>
        <div className="ws-search"><input placeholder="Search requirement, criterion, evidence" value={q} onChange={(e) => setQ(e.target.value)} /></div>
        <label className="ws-check"><input type="checkbox" checked={onlyBad} onChange={(e) => setOnlyBad(e.target.checked)} /> contradictions only</label>
        <span className="spec-sub">{shown.length} of {evidence.length} verdicts</span>
      </div>
      {checks.length > 0 && (
        <details className="ws-fold">
          <summary>GitHub check runs <span className="spec-sub">({checks.length})</span></summary>
          <div className="ws-fold-body">
            <table className="ws-table">
              <thead><tr><th>PR</th><th>Status</th><th>Verdicts</th><th>Updated</th></tr></thead>
              <tbody>
                {checks.map((c) => (
                  <tr key={`${c.repo}#${c.prNumber}`}>
                    <td><a href={`https://github.com/${c.repo}/pull/${c.prNumber}`} target="_blank" rel="noreferrer">{c.repo}#{c.prNumber}</a></td>
                    <td>{c.conclusion ?? c.status}{c.lastError && <span style={{ color: "#b91c1c" }}> · {c.lastError}</span>}</td>
                    <td className="spec-sub">{c.counts ? Object.entries(c.counts).map(([k, v]) => `${v} ${k}`).join(", ") : "–"}</td>
                    <td className="spec-sub">{timeAgo(c.updatedAt)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
      {Array.from(groups.entries()).map(([k, items]) => {
        const url = prUrl(items[0].ref.pr);
        const counts: Record<string, number> = {};
        items.forEach((e) => { counts[e.verdict] = (counts[e.verdict] ?? 0) + 1; });
        return (
          <div className="ws-card hist-card" key={k}>
            <div className="hist-head">
              <b>{url ? <a href={url} target="_blank" rel="noreferrer">{k}</a> : k}</b>
              <span className="spec-sub">{items.length} verdict{items.length === 1 ? "" : "s"} · {Object.entries(counts).map(([v, n]) => <span key={v} style={{ color: VERDICT_COLOR[v as keyof typeof VERDICT_COLOR], marginRight: 8 }}>{n} {v}</span>)}</span>
              <span className="spec-sub" style={{ marginLeft: "auto" }}>{timeAgo(items[0].at)}</span>
            </div>
            <table className="ws-table hist-table">
              <thead><tr><th style={{ width: 110 }}>Verdict</th><th style={{ width: "30%" }}>Requirement</th><th>Criterion</th><th style={{ width: 190 }}>By</th><th style={{ width: 36 }} /></tr></thead>
              <tbody>
                {items.map((e) => {
                  const isOpen = open.has(e.id);
                  return (
                    <Fragment key={e.id}>
                      <tr className={`hist-row${isOpen ? " open" : ""}`} onClick={() => toggle(e.id)}>
                        <td><VerdictPill verdict={e.verdict} /></td>
                        <td>{onOpenRequirement ? <button className="ws-linklike" onClick={(ev) => { ev.stopPropagation(); onOpenRequirement(e.requirementKey); }}><code className="spec-key">{e.requirementKey}</code></button> : <code className="spec-key">{e.requirementKey}</code>}</td>
                        <td className="hist-crit">{e.criterion ?? <span className="spec-sub">whole requirement</span>}</td>
                        <td className="spec-sub" style={{ whiteSpace: "nowrap" }}>{e.actor}{e.keyName ? ` · ${e.keyName}` : ""}</td>
                        <td className="spec-sub">{isOpen ? "▾" : "▸"}</td>
                      </tr>
                      {isOpen && (
                        <tr className="hist-detail"><td colSpan={5}>
                          {e.evidence ? <p><b>Evidence.</b> {e.evidence}</p> : <p className="spec-sub">No evidence text.</p>}
                          {e.files.length > 0 && <div className="ws-tagchips">{e.files.map((f) => <span className="ws-tagchip" key={f}><code>{f}</code></span>)}</div>}
                          <div className="spec-sub" style={{ marginTop: 6 }}>{timeAgo(e.at)}{e.ref.commit ? ` · commit ${e.ref.commit.slice(0, 8)}` : ""}{e.ref.branch ? ` · ${e.ref.branch}` : ""}</div>
                        </td></tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        );
      })}
    </div>
  );
}

// --- Report ---

export function ReportTab({ token, teamId, onOpenRequirement, onOpenChange }: { token: string; teamId: string; onOpenRequirement: (k: string) => void; onOpenChange: (n: string) => void }) {
  const [days, setDays] = useState(30);
  const [r, setR] = useState<SpecReport | null>(null);
  const [stale, setStale] = useState<StaleReport | null>(null);
  const [checking, setChecking] = useState(false);
  useEffect(() => { setR(null); setStale(null); apiRequest<SpecReport>(`/api/teams/${teamId}/specs/report?days=${days}`, { token }).then(setR).catch(() => undefined); }, [teamId, token, days]);
  async function checkRepo() {
    setChecking(true);
    try { setStale(await apiRequest<StaleReport>(`/api/teams/${teamId}/specs/stale?repo=true`, { token })); } catch { /* keep report figures */ }
    finally { setChecking(false); }
  }
  if (!r) return <div className="ws-empty-sm">Loading…</div>;
  const st = stale ?? r.stale;
  const rate = r.flagAcceptRate;
  const total = Object.values(r.verdictsByActor).reduce((a, b) => a + b, 0);
  return (
    <div className="ws-grid" style={{ gap: 16 }}>
      <div className="ws-filters">
        <select className="ws-select" value={days} onChange={(e) => setDays(Number(e.target.value))}>
          <option value={7}>Last 7 days</option><option value={30}>Last 30 days</option><option value={90}>Last 90 days</option>
        </select>
      </div>
      <div className="ws-grid ws-stats">
        <div className="ws-card ws-stat"><div className="n">{total}</div><div className="l">verdicts</div><div className="sub">{Object.entries(r.verdictsByActor).map(([k, v]) => `${v} by ${k}`).join(", ") || "none yet"}</div></div>
        <div className="ws-card ws-stat"><div className="n">{r.prs.length}</div><div className="l">PRs checked</div><div className="sub">{r.changesMerged.length} changes merged</div></div>
        <div className="ws-card ws-stat" title={r.flagAcceptNote}>
          <div className="n" style={{ color: rate === null ? undefined : rate >= 0.6 ? VERDICT_COLOR.satisfied : VERDICT_COLOR.contradicted }}>{rate === null ? "–" : `${Math.round(rate * 100)}%`}</div>
          <div className="l"><Term id="flagAcceptRate">flag accept rate</Term></div>
          <div className="sub">{Object.entries(r.reconciliations).map(([k, v]) => `${v} ${k.replace("_", " ")}`).join(", ") || "no contradictions resolved yet"}</div>
        </div>
        <div className="ws-card ws-stat"><div className="n">{r.open.reconciliations + r.open.questions}</div><div className="l">waiting on a person</div><div className="sub">{r.open.reconciliations} contradictions, {r.open.questions} questions, {r.open.tasks} open tasks</div></div>
      </div>


      <div className="ws-card">
        <h3 className="ws-sec-title"><Term id="stale">Needs re-verification</Term> <span className="spec-sub">({st.total} · stale after {st.staleAfterDays || "never"} days)</span>
          <button className="ws-btn sm" style={{ marginLeft: "auto" }} disabled={checking} onClick={checkRepo}>{checking ? "Checking repos…" : "Check cited files in repos"}</button>
        </h3>
        {st.total === 0 ? <div className="ws-empty-sm">Every active requirement has a recent verdict.</div> : (
          <>
            {st.citedFileChanged.map((x) => <div className="ws-attn-row" key={"c" + x.key} onClick={() => onOpenRequirement(x.key)}><span className="t"><code>{x.key}</code> {x.title}</span><span className="meta" style={{ color: VERDICT_COLOR.contradicted }}>{x.files.length} cited file{x.files.length === 1 ? "" : "s"} changed since last verdict</span></div>)}
            {st.aged.map((x) => <div className="ws-attn-row" key={"a" + x.key} onClick={() => onOpenRequirement(x.key)}><span className="t"><code>{x.key}</code> {x.title}</span><span className="meta" style={{ color: VERDICT_COLOR.unclear }}>{x.reason}</span></div>)}
            {st.neverVerified.slice(0, 15).map((x) => <div className="ws-attn-row" key={"n" + x.key} onClick={() => onOpenRequirement(x.key)}><span className="t"><code>{x.key}</code> {x.title}</span><span className="meta">never verified</span></div>)}
            {st.neverVerified.length > 15 && <div className="spec-sub">+{st.neverVerified.length - 15} more never verified</div>}
            {stale && <p className="spec-hint">Checked {stale.reposChecked} repo{stale.reposChecked === 1 ? "" : "s"} for cited-file changes.</p>}
          </>
        )}
      </div>
      <div className="ws-grid ws-cols2" style={{ alignItems: "start" }}>
        <div className="ws-card">
          <h3 className="ws-sec-title">Verdicts per PR</h3>
          {r.prs.length === 0 ? <div className="ws-empty-sm">None in this window.</div> : (
            <table className="ws-table"><thead><tr><th>PR</th><th>Requirements</th><th>Verdicts</th><th>Last</th></tr></thead>
              <tbody>{r.prs.map((p) => {
                const u = prUrl(p.pr);
                return <tr key={p.pr}><td>{u ? <a href={u} target="_blank" rel="noreferrer">{p.pr}</a> : p.pr}</td><td>{p.requirements}</td>
                  <td className="spec-sub">{Object.entries(p.verdicts).map(([v, n]) => <span key={v} style={{ color: VERDICT_COLOR[v as keyof typeof VERDICT_COLOR], marginRight: 8 }}>{n} {v}</span>)}</td>
                  <td className="spec-sub">{timeAgo(p.lastAt)}</td></tr>;
              })}</tbody></table>
          )}
        </div>
        <div className="ws-grid" style={{ gap: 16 }}>
          <div className="ws-card">
            <h3 className="ws-sec-title">Currently contradicted <Why>The last verdict recorded for these requirements said the code broke a criterion. Each one is waiting for a person in Review.</Why></h3>
            {r.currentlyContradicted.length === 0 ? <div className="ws-empty-sm">None.</div> : r.currentlyContradicted.map((x) => (
              <div className="ws-attn-row" key={x.key} onClick={() => onOpenRequirement(x.key)}><span className="t"><code>{x.key}</code> {x.title}</span><span className="meta">{x.lastVerifiedAt ? timeAgo(x.lastVerifiedAt) : ""}</span></div>
            ))}
          </div>
          <div className="ws-card">
            <h3 className="ws-sec-title">Never verified <Why>No agent, CI job, or reviewer has recorded a verdict for these yet, so nothing is known about whether the code matches them.</Why></h3>
            {r.neverVerified.length === 0 ? <div className="ws-empty-sm">Every active requirement has at least one verdict.</div> : r.neverVerified.slice(0, 20).map((x) => (
              <div className="ws-attn-row" key={x.key} onClick={() => onOpenRequirement(x.key)}><span className="t"><code>{x.key}</code> {x.title}</span><span className="meta">{x.citedPaths.length ? `${x.citedPaths.length} files` : "no files"}</span></div>
            ))}
            {r.neverVerified.length > 20 && <div className="spec-sub">+{r.neverVerified.length - 20} more</div>}
          </div>
          <div className="ws-card">
            <h3 className="ws-sec-title">Requirements changed</h3>
            {r.requirementsChanged.length === 0 ? <div className="ws-empty-sm">None in this window.</div> : r.requirementsChanged.slice(0, 20).map((x) => (
              <div className="ws-attn-row" key={x.key} onClick={() => onOpenRequirement(x.key)}><span className="t"><code>{x.key}</code> {x.title}</span><span className="meta">{x.status} · {timeAgo(x.updatedAt)}</span></div>
            ))}
          </div>
          <div className="ws-card">
            <h3 className="ws-sec-title">Changes merged</h3>
            {r.changesMerged.length === 0 ? <div className="ws-empty-sm">None in this window.</div> : r.changesMerged.map((c) => (
              <div className="ws-attn-row" key={c.name} onClick={() => onOpenChange(c.name)}><span className="t">{c.title ?? c.name}</span><span className="meta">{c.prRefs.length} PRs · {timeAgo(c.updatedAt)}</span></div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

// --- Setup: import, GitHub App, model key, tracker webhook ---


export function ResultLine({ r }: { r: ImportResult | null }) {
  if (!r) return null;
  return (
    <div className="spec-sub" style={{ marginTop: 8 }}>
      {r.note ?? <>Imported: <b>{r.created}</b> new, <b>{r.updated}</b> updated, <b>{r.removed}</b> retired, <b>{r.changes}</b> change(s){r.formats.length ? ` (${r.formats.join(", ")})` : ""}. {r.requirementCount} live requirements.</>}
      {r.skipped.length > 0 && <div>Skipped {r.skipped.length} unrecognized file(s).</div>}
    </div>
  );
}

export function ImportSection({ token, teamId, canEdit, repoConnected }: { token: string; teamId: string; canEdit: boolean; repoConnected: boolean }) {
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ImportResult | null>(null);
  const [error, setError] = useState("");
  const [files, setFiles] = useState<{ path: string; content: string }[]>([]);

  async function fromRepo() {
    setBusy(true); setError(""); setResult(null);
    try { setResult(await apiRequest<ImportResult>(`/api/teams/${teamId}/specs/import-from-repo`, { method: "POST", token })); }
    catch (e) { setError(e instanceof Error ? e.message : "Import failed"); }
    finally { setBusy(false); }
  }
  async function pick(list: FileList | null) {
    if (!list) return;
    const out: { path: string; content: string }[] = [];
    for (const f of Array.from(list)) {
      const rel = (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name;
      if (!rel.endsWith(".md")) continue;
      out.push({ path: rel, content: await f.text() });
    }
    setFiles(out);
  }
  async function upload() {
    setBusy(true); setError(""); setResult(null);
    try { setResult(await apiRequest<ImportResult>(`/api/teams/${teamId}/specs/import`, { method: "POST", token, body: { files, source: "upload" } })); setFiles([]); }
    catch (e) { setError(e instanceof Error ? e.message : "Import failed"); }
    finally { setBusy(false); }
  }
  return (
    <section className="settings-card">
      <header><h2>Import specs</h2><p>Bring in the spec files the repo already has. Re-importing updates in place and retires what disappeared.</p></header>
      <div className="settings-field">
        <label>From the connected repo</label>
        <span className="settings-hint">Reads <code>openspec/</code>, <code>specs/</code>, <code>.kiro/specs/</code>, and <code>.ai/sdd/specs/</code> on the default branch{repoConnected ? "" : ". Connect a repo under Repo first"}.</span>
        <div className="settings-actions left"><button className="ws-btn" disabled={!canEdit || !repoConnected || busy} onClick={fromRepo}>{busy ? "Importing…" : "Import from repo"}</button></div>
      </div>
      <div className="settings-field">
        <label>From your machine</label>
        <span className="settings-hint">Pick a spec folder (the relative paths tell the importer which format each file is).</span>
        <div className="settings-actions left" style={{ alignItems: "center" }}>
          <input type="file" multiple disabled={!canEdit || busy} onChange={(e) => pick(e.target.files)} {...({ webkitdirectory: "", directory: "" } as Record<string, string>)} />
          <button className="ws-btn" disabled={!canEdit || busy || files.length === 0} onClick={upload}>Import {files.length ? `${files.length} file(s)` : ""}</button>
        </div>
      </div>
      <div className="settings-field">
        <label>From a coding agent</label>
        <span className="settings-hint">Run <code>import_specs</code> from the repo root over MCP. The stdio connector scans the working tree; the remote one takes file contents.</span>
      </div>
      {error && <div className="settings-msg err">{error}</div>}
      <ResultLine r={result} />
    </section>
  );
}

export function GitHubSection({ token, teamId, canManage }: { token: string; teamId: string; canManage: boolean }) {
  const [link, setLink] = useState<GitHubLink | null>(null);
  const [installationId, setInstallationId] = useState("");
  const [repo, setRepo] = useState("");
  const [flagCap, setFlagCap] = useState(10);
  const [autoVerify, setAutoVerify] = useState(false);
  const [pr, setPr] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  function load() {
    apiRequest<GitHubLink>(`/api/teams/${teamId}/github`, { token }).then((l) => {
      setLink(l);
      if (l.linked && l.installationId) setInstallationId(String(l.installationId));
    }).catch(() => setLink({ appConfigured: false, appSlug: null, linked: false, links: [] }));
  }
  useEffect(load, [teamId, token]);

  async function save() {
    setBusy(true); setMsg(null);
    try {
      await apiRequest(`/api/teams/${teamId}/github`, { method: "PUT", token, body: { installationId: Number(installationId), repoFullName: repo.trim(), flagCap, autoVerify } });
      setMsg({ kind: "ok", text: "Linked. New PRs on that repository get a queued Spec check." }); setRepo(""); load();
    } catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Could not link" }); }
    finally { setBusy(false); }
  }
  async function unlink(repoName: string) {
    if (!confirm(`Unlink ${repoName}? Existing check runs stay on GitHub.`)) return;
    await apiRequest(`/api/teams/${teamId}/github?repo=${encodeURIComponent(repoName)}`, { method: "DELETE", token }).catch(() => undefined); load();
  }
  async function verifyNow() {
    setBusy(true); setMsg(null);
    try {
      const r = await apiRequest<{ recorded: number; counts: Record<string, number>; check: { conclusion: string } }>(`/api/teams/${teamId}/specs/verify-pr`, { method: "POST", token, body: { pr: pr.trim() } });
      setMsg({ kind: "ok", text: `Recorded ${r.recorded} verdict(s); check concluded ${r.check.conclusion}.` });
    } catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Verification failed" }); }
    finally { setBusy(false); }
  }

  if (!link) return null;
  return (
    <section className="settings-card">
      <header><h2>GitHub check runs</h2><p>Post a "Spec check" on every pull request, with per-requirement verdicts and one-click reconciliation.</p></header>
      {!link.appConfigured ? (
        <div className="settings-field"><span className="settings-hint">The GitHub App is not configured on this server. Set <code>GITHUB_APP_ID</code>, <code>GITHUB_APP_PRIVATE_KEY</code>, and <code>GITHUB_WEBHOOK_SECRET</code>, and point the app's webhook at <code>/api/integrations/github/webhook</code>.</span></div>
      ) : (
        <>
          <div className="settings-field">
            <label>Installation</label>
            <span className="settings-hint">
              {link.installUrl ? <>Install <a href={link.installUrl} target="_blank" rel="noreferrer">the app</a> on the repository, then paste the installation id from the URL GitHub redirects to.</> : "Install the GitHub App on the repository and paste the installation id."}
            </span>
            <div className="key-form-row" style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              <input className="ws-input" placeholder="Installation id" value={installationId} disabled={!canManage || busy} onChange={(e) => setInstallationId(e.target.value.replace(/\D/g, ""))} style={{ maxWidth: 160 }} />
              <input className="ws-input" placeholder="owner/repo" value={repo} disabled={!canManage || busy} onChange={(e) => setRepo(e.target.value)} style={{ maxWidth: 260 }} />
              <input className="ws-input" type="number" min={1} max={50} title="Flags shown in the check before the rest are counted" value={flagCap} disabled={!canManage || busy} onChange={(e) => setFlagCap(Number(e.target.value))} style={{ maxWidth: 90 }} />
            </div>
            <label className="spec-check"><input type="checkbox" checked={autoVerify} disabled={!canManage || busy} onChange={(e) => setAutoVerify(e.target.checked)} /> Verify every PR server-side with the org's model key (covers PRs no agent touched)</label>
            <div className="settings-actions left">
              <button className="ws-btn primary" disabled={!canManage || busy || !installationId || !repo.includes("/")} onClick={save}>Link repository</button>
            </div>
          </div>
          {link.links.length > 0 && (
            <div className="settings-field">
              <label>Linked repositories</label>
              {link.links.map((l) => (
                <div className="spec-repo-row" key={l.repoFullName}>
                  <span><code>{l.repoFullName}</code> <span className="spec-sub">· installation {l.installationId} · cap {l.flagCap}{l.autoVerify ? " · server verify" : ""}</span></span>
                  {canManage && <button className="ws-btn sm danger" disabled={busy} onClick={() => unlink(l.repoFullName)}>Unlink</button>}
                </div>
              ))}
            </div>
          )}
          {link.linked && (
            <div className="settings-field">
              <label>Verify a PR now</label>
              <div style={{ display: "flex", gap: 8 }}>
                <input className="ws-input" placeholder={`${link.links[0]?.repoFullName ?? "owner/repo"}#123`} value={pr} disabled={busy} onChange={(e) => setPr(e.target.value)} style={{ maxWidth: 320 }} />
                <button className="ws-btn" disabled={busy || !pr.trim()} onClick={verifyNow}>Run</button>
              </div>
            </div>
          )}
        </>
      )}
      {msg && <div className={`settings-msg ${msg.kind}`}>{msg.text}</div>}
    </section>
  );
}

export function LlmSection({ token, org, canManage }: { token: string; org: Org; canManage: boolean }) {
  const [cfg, setCfg] = useState<LlmConfig | null>(null);
  const [key, setKey] = useState("");
  const [model, setModel] = useState("claude-opus-5");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  function load() { apiRequest<LlmConfig>(`/api/orgs/${org.id}/llm`, { token }).then((c) => { setCfg(c); setModel(c.model); }).catch(() => undefined); }
  useEffect(load, [org.id, token]);
  async function save() {
    setBusy(true); setMsg(null);
    try { await apiRequest(`/api/orgs/${org.id}/llm`, { method: "PUT", token, body: { provider: "anthropic", apiKey: key.trim(), model: model.trim() } }); setKey(""); setMsg({ kind: "ok", text: "Saved. The key is encrypted and never shown again." }); load(); }
    catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Could not save" }); }
    finally { setBusy(false); }
  }
  async function remove() {
    if (!confirm("Remove the model key? Server-side verification turns off.")) return;
    await apiRequest(`/api/orgs/${org.id}/llm`, { method: "DELETE", token }).catch(() => undefined); load();
  }
  if (!cfg) return null;
  return (
    <section className="settings-card">
      <header><h2>Model key (bring your own)</h2><p>Optional. Agent-side verification never sends code to this server. Add a key only if you want the server to verify PRs no agent touched.</p></header>
      <div className="settings-field">
        <label>Anthropic API key {cfg.configured && <span className="spec-sub">(configured, ends in {cfg.keyHint})</span>}</label>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          <input className="ws-input" type="password" placeholder={cfg.configured ? "Replace key" : "sk-ant-…"} value={key} disabled={!canManage || busy} onChange={(e) => setKey(e.target.value)} style={{ maxWidth: 320 }} />
          <input className="ws-input" placeholder="Model" value={model} disabled={!canManage || busy} onChange={(e) => setModel(e.target.value)} style={{ maxWidth: 200 }} />
          <button className="ws-btn primary" disabled={!canManage || busy || key.trim().length < 8} onClick={save}>Save</button>
          {cfg.configured && canManage && <button className="ws-btn danger" disabled={busy} onClick={remove}>Remove</button>}
        </div>
      </div>
      {msg && <div className={`settings-msg ${msg.kind}`}>{msg.text}</div>}
    </section>
  );
}

export function TrackerSection({ token, teamId, canManage }: { token: string; teamId: string; canManage: boolean }) {
  const [cfg, setCfg] = useState<TrackerConfig | null>(null);
  const [url, setUrl] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  function load() { apiRequest<TrackerConfig>(`/api/teams/${teamId}/tracker`, { token }).then((c) => { setCfg(c); setUrl(c.webhookUrl ?? ""); }).catch(() => undefined); }
  useEffect(load, [teamId, token]);
  async function save() {
    setBusy(true); setMsg(null);
    try { await apiRequest(`/api/teams/${teamId}/tracker`, { method: "PUT", token, body: { webhookUrl: url.trim(), secret: secret.trim() || null } }); setSecret(""); setMsg({ kind: "ok", text: "Saved." }); load(); }
    catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Could not save" }); }
    finally { setBusy(false); }
  }
  async function test() {
    setBusy(true); setMsg(null);
    try { await apiRequest(`/api/teams/${teamId}/tracker/test`, { method: "POST", token }); setMsg({ kind: "ok", text: "Test event sent." }); }
    catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Send failed" }); }
    finally { setBusy(false); }
  }
  async function remove() { await apiRequest(`/api/teams/${teamId}/tracker`, { method: "DELETE", token }).catch(() => undefined); setUrl(""); load(); }
  if (!cfg) return null;
  return (
    <section className="settings-card">
      <header><h2>Tracker webhook</h2><p>Get change status updates, verifications, and reconciliation decisions as signed JSON events in Linear, Jira automation, Zapier, or anything with a webhook URL. Link a change to its issue from the change page.</p></header>
      <div className="settings-field">
        <label>Webhook URL</label>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          <input className="ws-input" placeholder="https://…" value={url} disabled={!canManage || busy} onChange={(e) => setUrl(e.target.value)} style={{ minWidth: 320 }} />
          <input className="ws-input" type="password" placeholder={cfg.hasSecret ? "Replace signing secret" : "Signing secret (optional)"} value={secret} disabled={!canManage || busy} onChange={(e) => setSecret(e.target.value)} style={{ maxWidth: 220 }} />
          <button className="ws-btn primary" disabled={!canManage || busy || !url.startsWith("https://")} onClick={save}>Save</button>
          {cfg.configured && <button className="ws-btn" disabled={!canManage || busy} onClick={test}>Send test</button>}
          {cfg.configured && canManage && <button className="ws-btn danger" disabled={busy} onClick={remove}>Remove</button>}
        </div>
        <span className="settings-hint">Events carry an <code>X-Cognivio-Event</code> header and, with a secret, an <code>X-Cognivio-Signature</code> HMAC-SHA256 of the body.</span>
      </div>
      {msg && <div className={`settings-msg ${msg.kind}`}>{msg.text}</div>}
    </section>
  );
}


export function ExportSection({ token, teamId }: { token: string; teamId: string }) {
  const [format, setFormat] = useState<"openspec" | "markdown">("openspec");
  const [preview, setPreview] = useState<{ path: string; content: string }[] | null>(null);
  const [busy, setBusy] = useState(false);
  async function load() {
    setBusy(true);
    try { setPreview((await apiRequest<{ files: { path: string; content: string }[] }>(`/api/teams/${teamId}/specs/export?format=${format}`, { token })).files); }
    catch { setPreview([]); }
    finally { setBusy(false); }
  }
  async function download() {
    const r = await fetch(`/api/teams/${teamId}/specs/export.zip?format=${format}`, { headers: { Authorization: `Bearer ${token}` } });
    const blob = await r.blob();
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `cognivio-${format}.zip`; a.click(); URL.revokeObjectURL(a.href);
  }
  return (
    <section className="settings-card">
      <header><h2>Export to the repo</h2><p>Write the live spec back as files so the repository stays the source of truth. Agents can do the same with <code>export_specs</code>.</p></header>
      <div className="settings-field">
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <select className="ws-select" value={format} onChange={(e) => { setFormat(e.target.value as "openspec" | "markdown"); setPreview(null); }}>
            <option value="openspec">OpenSpec layout (specs + change folders)</option>
            <option value="markdown">One markdown file per group</option>
          </select>
          <button className="ws-btn" disabled={busy} onClick={load}>{busy ? "…" : "Preview files"}</button>
          <button className="ws-btn primary" onClick={download}>Download zip</button>
        </div>
        {preview && (
          <div className="spec-sub" style={{ marginTop: 8 }}>
            {preview.length === 0 ? "Nothing to export yet." : preview.map((f) => <div key={f.path}><code>{f.path}</code> · {f.content.length.toLocaleString()} chars</div>)}
          </div>
        )}
      </div>
    </section>
  );
}

export function CiSection({ token, teamId }: { token: string; teamId: string }) {
  const base = typeof window !== "undefined" ? window.location.origin : "https://your-host";
  const snippet = `# .github/workflows/cognivio.yml (after your test step)
- name: Report test results to Cognivio
  if: always()
  run: |
    python - <<'EOF'
    import json, os, xml.etree.ElementTree as ET, urllib.request
    results = []
    for case in ET.parse("junit.xml").iter("testcase"):
        tid = f"{case.get('classname')}::{case.get('name')}"
        status = "failed" if case.find("failure") is not None or case.find("error") is not None else "skipped" if case.find("skipped") is not None else "passed"
        results.append({"test": tid, "status": status})
    body = json.dumps({"ref": {"pr": os.environ.get("PR"), "commit": os.environ["GITHUB_SHA"]}, "results": results}).encode()
    req = urllib.request.Request("${base}/api/v1/teams/${teamId}/test-results", data=body, method="POST",
        headers={"Authorization": "Bearer " + os.environ["COGNIVIO_API_KEY"], "Content-Type": "application/json"})
    print(urllib.request.urlopen(req).read().decode())
    EOF
  env:
    COGNIVIO_API_KEY: \${{ secrets.COGNIVIO_API_KEY }}
    PR: \${{ github.repository }}#\${{ github.event.pull_request.number }}`;
  return (
    <section className="settings-card">
      <header><h2>Test results as evidence</h2><p>Post CI outcomes and they become verdicts without a model: a failing cited test contradicts its requirement, a passing one satisfies it. Tests match a requirement through its cited tests or a requirement key in the test name.</p></header>
      <div className="settings-field">
        <label>Endpoint</label>
        <code>POST {base}/api/v1/teams/{teamId}/test-results</code>
        <span className="settings-hint">Body: <code>{"{ ref: { pr, commit }, results: [{ test, status: passed|failed|skipped, message? }] }"}</code>. Use an API key with <code>spec:write</code>.</span>
      </div>
      <div className="settings-field">
        <label>GitHub Actions example (JUnit XML)</label>
        <pre className="connect-pre"><code>{snippet}</code></pre>
        <div className="settings-actions left"><button className="ws-btn sm" onClick={() => navigator.clipboard?.writeText(snippet)}>Copy</button></div>
      </div>
    </section>
  );
}


export function PolicySection({ token, team, canManage, onTeamUpdated }: { token: string; team: Team; canManage: boolean; onTeamUpdated: (t: Team) => void }) {
  const [approvals, setApprovals] = useState(team.requiredApprovals);
  const [days, setDays] = useState(team.staleAfterDays);
  const [noSelf, setNoSelf] = useState(Boolean(team.blockSelfApproval));
  const [needPlan, setNeedPlan] = useState(Boolean(team.requirePlan));
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  useEffect(() => { setApprovals(team.requiredApprovals); setDays(team.staleAfterDays); setNoSelf(Boolean(team.blockSelfApproval)); setNeedPlan(Boolean(team.requirePlan)); }, [team.id, team.requiredApprovals, team.staleAfterDays, team.blockSelfApproval, team.requirePlan]);
  const dirty = approvals !== team.requiredApprovals || days !== team.staleAfterDays || noSelf !== Boolean(team.blockSelfApproval) || needPlan !== Boolean(team.requirePlan);
  async function save() {
    setBusy(true); setMsg(null);
    try { onTeamUpdated(await apiRequest<Team>(`/api/teams/${team.id}`, { method: "PATCH", token, body: { requiredApprovals: approvals, staleAfterDays: days, blockSelfApproval: noSelf, requirePlan: needPlan } })); setMsg({ kind: "ok", text: "Saved." }); }
    catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Could not save" }); }
    finally { setBusy(false); }
  }
  return (
    <section className="settings-card">
      <header><h2>Review policy</h2><p>Who must sign off before a change merges, and when a verdict is too old to trust.</p></header>
      <div className="settings-field">
        <label>Approvals required to merge a change</label>
        <input className="ws-input" type="number" min={0} max={10} value={approvals} disabled={!canManage || busy} onChange={(e) => setApprovals(Number(e.target.value))} style={{ maxWidth: 120 }} />
        <span className="settings-hint">0 disables the gate. An approval stops counting when the text of the change is edited.</span>
        <label className="spec-check"><input type="checkbox" checked={noSelf} disabled={!canManage || busy} onChange={(e) => setNoSelf(e.target.checked)} /> People cannot approve a change they wrote or edited</label>
        <span className="settings-hint">
          {noSelf && !approvals ? "This does nothing until at least one approval is required." : "What an agent writes counts as written by the person who created its key. Leave this off if you work alone: you could never approve anything."}
        </span>
      </div>
      <div className="settings-field">
        <label>Before a build</label>
        <label className="spec-check"><input type="checkbox" checked={needPlan} disabled={!canManage || busy} onChange={(e) => setNeedPlan(e.target.checked)} /> A build needs an approved plan</label>
        <span className="settings-hint">Removes "Build without a plan".</span>
      </div>
      <div className="settings-field">
        <label>Requirement is stale after (days)</label>
        <input className="ws-input" type="number" min={0} max={3650} value={days} disabled={!canManage || busy} onChange={(e) => setDays(Number(e.target.value))} style={{ maxWidth: 120 }} />
        <span className="settings-hint">A requirement without a verdict in this window shows under Needs re-verification. 0 turns the age rule off; cited-file changes are always reported.</span>
      </div>
      <div className="settings-actions left">
        <button className="ws-btn primary" disabled={!canManage || busy || !dirty} onClick={save}>Save</button>
        {msg && <span className={`settings-msg ${msg.kind}`}>{msg.text}</span>}
      </div>
    </section>
  );
}

const NOTIFY_EVENTS: { id: string; label: string }[] = [
  { id: "contradiction", label: "A verdict contradicts a requirement" },
  { id: "question", label: "A clarifying question is asked" },
  { id: "build.planned", label: "A plan is ready for a developer to approve" },
  { id: "build.review", label: "A build is ready for a developer to review" },
  { id: "build.failed", label: "A plan, build or check failed" },
  { id: "change.proposed", label: "A change is proposed" },
  { id: "change.merged", label: "A change is merged, or its pull request is merged and something is left to decide" },
];

export function NotificationsSection({ token, team, canManage, onTeamUpdated }: { token: string; team: Team; canManage: boolean; onTeamUpdated: (t: Team) => void }) {
  const cur = team.notifications ?? { slackWebhookUrl: null, emailTo: [], events: [] };
  const [slack, setSlack] = useState(cur.slackWebhookUrl ?? "");
  const [emails, setEmails] = useState(cur.emailTo.join(", "));
  const [events, setEvents] = useState<string[]>(cur.events);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  useEffect(() => { const c = team.notifications ?? { slackWebhookUrl: null, emailTo: [], events: [] }; setSlack(c.slackWebhookUrl ?? ""); setEmails(c.emailTo.join(", ")); setEvents(c.events); }, [team.id, team.notifications]);
  async function save() {
    setBusy(true); setMsg(null);
    try {
      onTeamUpdated(await apiRequest<Team>(`/api/teams/${team.id}`, { method: "PATCH", token, body: { notifications: { slackWebhookUrl: slack.trim() || null, emailTo: emails.split(",").map((x) => x.trim()).filter(Boolean), events } } }));
      setMsg({ kind: "ok", text: "Saved." });
    } catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Could not save" }); }
    finally { setBusy(false); }
  }
  return (
    <section className="settings-card">
      <header><h2>Notifications</h2><p>Where to hear about things that need a person. Slack via an incoming webhook, or email to members of this organization.</p></header>
      <div className="settings-field">
        <label>Slack incoming webhook URL</label>
        <input className="ws-input" placeholder="https://hooks.slack.com/services/…" value={slack} disabled={!canManage || busy} onChange={(e) => setSlack(e.target.value)} />
      </div>
      <div className="settings-field">
        <label>Email recipients (members of this organization, comma-separated)</label>
        <input className="ws-input" placeholder="pm@example.com, lead@example.com" value={emails} disabled={!canManage || busy} onChange={(e) => setEmails(e.target.value)} />
      </div>
      <div className="settings-field">
        <label>Events</label>
        {NOTIFY_EVENTS.map((ev) => (
          <label className="spec-check" key={ev.id}><input type="checkbox" checked={events.includes(ev.id)} disabled={!canManage || busy} onChange={(e) => setEvents((s) => (e.target.checked ? [...s, ev.id] : s.filter((x) => x !== ev.id)))} /> {ev.label}</label>
        ))}
      </div>
      <div className="settings-actions left">
        <button className="ws-btn primary" disabled={!canManage || busy} onClick={save}>Save</button>
        {msg && <span className={`settings-msg ${msg.kind}`}>{msg.text}</span>}
      </div>
    </section>
  );
}

export function GitLabSection({ token, teamId, canManage }: { token: string; teamId: string; canManage: boolean }) {
  const base = typeof window !== "undefined" ? window.location.origin : "https://your-host";
  const [links, setLinks] = useState<GitLabLink[]>([]);
  const [project, setProject] = useState("");
  const [glToken, setGlToken] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  function load() { apiRequest<{ links: GitLabLink[] }>(`/api/teams/${teamId}/gitlab`, { token }).then((r) => setLinks(r.links)).catch(() => undefined); }
  useEffect(load, [teamId, token]);
  async function save() {
    setBusy(true); setMsg(null);
    try {
      await apiRequest(`/api/teams/${teamId}/gitlab`, { method: "PUT", token, body: { projectPath: project.trim(), token: glToken.trim(), baseUrl: baseUrl.trim() || null, webhookSecret: secret.trim() } });
      setMsg({ kind: "ok", text: "Linked. Add the webhook in GitLab (Merge request events) with the same secret token." }); setProject(""); setGlToken(""); load();
    } catch (e) { setMsg({ kind: "err", text: e instanceof Error ? e.message : "Could not link" }); }
    finally { setBusy(false); }
  }
  async function unlink(p: string) {
    if (!confirm(`Unlink ${p}?`)) return;
    await apiRequest(`/api/teams/${teamId}/gitlab?project=${encodeURIComponent(p)}`, { method: "DELETE", token }).catch(() => undefined); load();
  }
  return (
    <section className="settings-card">
      <header><h2>GitLab merge request statuses</h2><p>A "Spec check" commit status on every merge request: pending when it opens, failed on a contradiction, success otherwise. Verdicts reference merge requests as <code>group/project!12</code>.</p></header>
      <div className="settings-field">
        <label>Link a project</label>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          <input className="ws-input" placeholder="group/project" value={project} disabled={!canManage || busy} onChange={(e) => setProject(e.target.value)} style={{ maxWidth: 240 }} />
          <input className="ws-input" type="password" placeholder="Access token with api scope" value={glToken} disabled={!canManage || busy} onChange={(e) => setGlToken(e.target.value)} style={{ maxWidth: 240 }} />
          <input className="ws-input" type="password" placeholder="Webhook secret token" value={secret} disabled={!canManage || busy} onChange={(e) => setSecret(e.target.value)} style={{ maxWidth: 200 }} />
          <input className="ws-input" placeholder="https://gitlab.example.com (self-hosted)" value={baseUrl} disabled={!canManage || busy} onChange={(e) => setBaseUrl(e.target.value)} style={{ maxWidth: 260 }} />
          <button className="ws-btn primary" disabled={!canManage || busy || !project.includes("/") || glToken.trim().length < 8 || secret.trim().length < 8} onClick={save}>Link</button>
        </div>
        <span className="settings-hint">Webhook URL for GitLab: <code>{base}/api/integrations/gitlab/webhook</code>, trigger "Merge request events", secret token as above.</span>
      </div>
      {links.length > 0 && (
        <div className="settings-field">
          <label>Linked projects</label>
          {links.map((l) => (
            <div className="spec-repo-row" key={l.projectPath}>
              <span><code>{l.projectPath}</code>{l.baseUrl && <span className="spec-sub"> · {l.baseUrl}</span>}</span>
              {canManage && <button className="ws-btn sm danger" disabled={busy} onClick={() => unlink(l.projectPath)}>Unlink</button>}
            </div>
          ))}
        </div>
      )}
      {msg && <div className={`settings-msg ${msg.kind}`}>{msg.text}</div>}
    </section>
  );
}


// Who does what in this organization. Owners and admins are always leads and viewers are
// always readers, so the choice is only offered for editors.
export function SpecRolesSection({ token, orgId, members, canManage, onChanged }: {
  token: string; orgId: string; members: Member[]; canManage: boolean; onChanged: () => void;
}) {
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  async function setRole(userId: string, specRole: SpecRole) {
    setBusy(userId); setError("");
    try { await apiRequest(`/api/orgs/${orgId}/members/${userId}`, { method: "PATCH", token, body: { specRole } }); onChanged(); }
    catch (e) { setError(e instanceof Error ? e.message : "Could not save"); }
    finally { setBusy(""); }
  }
  const people = members.filter((m) => !m.teamId);
  return (
    <section className="settings-card" data-settings="spec-roles">
      <header>
        <h2>Who does what</h2>
        <p>Each person has one spec role. It decides which actions they see and which the server accepts, so nobody changes the spec or starts a build by accident.</p>
      </header>
      <table className="sp-roles">
        <tbody>
          <tr><th>Role</th><th>What it is for</th></tr>
          {(["product", "developer", "lead", "reader"] as SpecRole[]).map((r) => <tr key={r}><td><b>{SPEC_ROLE_LABEL[r]}</b></td><td>{SPEC_ROLE_DOES[r]}</td></tr>)}
        </tbody>
      </table>
      <div className="settings-field">
        <label>People</label>
        {people.map((m) => {
          const fixed = m.role !== "editor";
          const role = (m.specRole ?? "reader") as SpecRole;
          return (
            <div className="sp-role-row" key={m.userId} data-member={m.email}>
              <span><b>{m.name}</b> <span className="spec-sub">{m.email}</span></span>
              {fixed ? (
                <span className="spec-sub">{SPEC_ROLE_LABEL[role]} (always, as {m.role === "viewer" ? "a viewer" : `an ${m.role}`})</span>
              ) : (
                <select className="ws-select" value={role} disabled={!canManage || busy === m.userId} onChange={(e) => setRole(m.userId, e.target.value as SpecRole)}>
                  {(["reader", "product", "developer", "lead"] as SpecRole[]).map((r) => <option key={r} value={r}>{SPEC_ROLE_LABEL[r]}</option>)}
                </select>
              )}
            </div>
          );
        })}
        <span className="settings-hint">
          A new editor starts as a reader until an admin picks a role here. {canManage ? "" : "Only an organization owner or admin can change roles."}
        </span>
        {error && <span className="settings-msg err" style={{ marginTop: 8 }}>{error}</span>}
      </div>
    </section>
  );
}


// --- The runner: set it up, and see whether it is connected ---

const RUNNER_BASE = typeof window !== "undefined" ? window.location.origin : "https://your-host";

function CopyBlock({ text, label }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="rn-code">
      <button className="ws-btn sm" onClick={() => { navigator.clipboard?.writeText(text).then(() => { setCopied(true); setTimeout(() => setCopied(false), 1500); }).catch(() => undefined); }}>{copied ? "Copied" : label ?? "Copy"}</button>
      <pre>{text}</pre>
    </div>
  );
}

// Cognivio cannot run code, so nothing is built until a runner is started next to the
// code. This card is the whole setup: what you need, a key, the two commands with this
// project filled in, and a live answer to "is it connected?".
export function RunnerSection({ token, orgId, teamId, canManage }: { token: string; orgId: string; teamId: string; canManage: boolean }) {
  const [status, setStatus] = useState<RunnerStatus | null>(null);
  const [key, setKey] = useState("");
  const [made, setMade] = useState(false);
  const [testCmd, setTestCmd] = useState("");
  const [push, setPush] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let live = true;
    const load = () => apiRequest<RunnerStatus>(`/api/teams/${teamId}/specs/runner`, { token }).then((r) => { if (live) setStatus(r); }).catch(() => undefined);
    load();
    const timer = setInterval(load, 5000);
    return () => { live = false; clearInterval(timer); };
  }, [teamId, token]);

  async function createKey() {
    setBusy(true); setError("");
    try {
      const r = await apiRequest<{ key: string }>(`/api/orgs/${orgId}/keys`, { method: "POST", token, body: { name: "spec-runner", scopes: ["memory:read", "memory:write", "map:read"], teamId } });
      setKey(r.key); setMade(true);
    } catch (e) { setError(e instanceof Error ? e.message : "Could not create a key"); }
    finally { setBusy(false); }
  }

  const shownKey = key.trim() || "ak_...";
  const run = [
    `python3 cognivio_runner.py --url ${RUNNER_BASE} --team ${teamId} --repo .`,
    testCmd.trim() ? `  --test-cmd ${JSON.stringify(testCmd.trim())}` : "",
    push ? "" : "  --no-push",
  ].filter(Boolean).join(" \\\n");
  const connected = Boolean(status?.connected);

  return (
    <section className="settings-card" data-settings="spec-runner" id="spec-runner">
      <header>
        <h2>Runner</h2>
        <p>Cognivio cannot run code. The runner is one small program you start next to your code. It waits for a change you asked to plan or build, and starts the agent.</p>
      </header>

      <div className={`rn-status ${connected ? "on" : status?.everSeen ? "idle" : "off"}`} data-runner={connected ? "connected" : status?.everSeen ? "idle" : "never"}>
        <span className="dot" />
        {connected ? (
          <span><b>A runner is connected.</b> Last check-in {status?.seenAt ? timeAgo(status.seenAt) : "just now"}, with the key {status?.keyName || "unknown"}.
            {status?.noPush ? " It is in try-out mode: branches stay on that machine and no pull request is opened." : ""}
            {status && !status.tests ? " It has no test command, so builds are not tested before review." : ""}</span>
        ) : status?.everSeen ? (
          <span><b>No runner is connected right now.</b> One last checked in {status.seenAt ? timeAgo(status.seenAt) : "a while ago"}. Start it again with step 4.</span>
        ) : (
          <span><b>No runner has connected yet.</b> Follow the steps below. This line turns green by itself when the runner checks in.</span>
        )}
      </div>

      <div className="rn-step">
        <span className="n">1</span>
        <div>
          <b>What you need on the machine</b>
          <ul className="rn-list">
            <li>A checkout of this project's repository. Your own computer is fine.</li>
            <li>Python 3.9 or newer, and git.</li>
            <li>Claude Code, installed and signed in. Check with <code>claude --version</code>.</li>
            <li>To open pull requests: the <code>gh</code> or <code>glab</code> command, signed in. Not needed for a first try.</li>
          </ul>
        </div>
      </div>

      <div className="rn-step">
        <span className="n">2</span>
        <div>
          <b>A key for the runner</b>
          {made ? (
            <p className="rn-p">Created. It is filled into the commands below. <b>Copy it now if you want to keep it</b>: it is not shown again after you leave this page.</p>
          ) : (
            <p className="rn-p">{canManage ? "Create one here, or paste a key you already have." : "Paste a key with read and write access. An organization admin creates keys under Agents."}</p>
          )}
          <div className="rn-row">
            {canManage && !made && <button className="ws-btn sm primary" disabled={busy} onClick={createKey}>{busy ? "Creating…" : "Create a key for the runner"}</button>}
            <input className="ws-input" placeholder="ak_... (optional: paste a key to fill in the commands)" value={key} onChange={(e) => { setKey(e.target.value); setMade(false); }} spellCheck={false} />
          </div>
          {error && <span className="settings-msg err">{error}</span>}
        </div>
      </div>

      <div className="rn-step">
        <span className="n">3</span>
        <div>
          <b>Download the runner and check the setup</b>
          <p className="rn-p">Run this in the folder of your checkout. The last line tests the key, the project, the repository and the tools, and prints what is missing. It starts nothing.</p>
          <label className="scope-label" style={{ maxWidth: 420, marginBottom: 8 }}>The command that runs your tests
            <input className="ws-input" placeholder="for example: npm test, pytest -q, ./test.sh" value={testCmd} onChange={(e) => setTestCmd(e.target.value)} spellCheck={false} />
          </label>
          <CopyBlock text={`curl -fsSL ${RUNNER_BASE}/runner/cognivio_runner.py -o cognivio_runner.py\nexport COGNIVIO_API_KEY=${shownKey}\n${run} \\\n  --check`} />
        </div>
      </div>

      <div className="rn-step">
        <span className="n">4</span>
        <div>
          <b>Start it</b>
          <p className="rn-p">The same command without <code>--check</code>. Leave it running. It checks in every 30 seconds.</p>
          <div className="settings-segment" style={{ marginBottom: 8 }}>
            <button className={!push ? "active" : ""} onClick={() => setPush(false)}>Try it first</button>
            <button className={push ? "active" : ""} onClick={() => setPush(true)}>Open pull requests</button>
          </div>
          <p className="rn-p">{push
            ? "The runner pushes the branch and opens a pull request when the check is done. It needs a remote called origin."
            : "With --no-push, the branch stays on your machine and nothing is pushed. Good for seeing what the agent does before it touches your remote."}</p>
          <CopyBlock text={`export COGNIVIO_API_KEY=${shownKey}\n${run}`} />
          <p className="rn-p">For a CI job, add <code>--once</code>: it does one piece of work and exits.</p>
        </div>
      </div>

      <div className="rn-step">
        <span className="n">5</span>
        <div>
          <b>Then</b>
          <p className="rn-p">Open a change under <b>Changes</b> and click <b>Plan with an agent</b>. The runner picks it up within half a minute.</p>
        </div>
      </div>
    </section>
  );
}
