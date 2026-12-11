import { useEffect, useState } from "react";
import { apiRequest } from "../../lib/api";
import { CHANGE_STATUS_LABEL, Change, ChangeStatus, Comment, DELTA_LABEL, Delta, Lint, Question, RunnerStatus, SpecCan, prUrl } from "../../lib/specs";
import { timeAgo } from "../shared";
import { NewChangeDialog } from "./NewChangeDialog";
import { ParsedField, formatLines, parseLines } from "./ParsedField";
import { AgentPrompt } from "../Guide";
import { Coach, Term, Why } from "../guidance";

const COLUMNS: ChangeStatus[] = ["proposed", "in_progress", "merged"];

export function ChangesView({ token, teamId, can, requiredApprovals, blockSelfApproval, requirePlan, currentUserId, selected, onSelect, onOpenRequirement, onSetupRunner }: {
  token: string;
  teamId: string;
  /** What the signed-in person may do here. Each action below asks for the right it needs. */
  can: SpecCan;
  requiredApprovals: number;
  /** Project rules, set under Spec, Setup. */
  blockSelfApproval: boolean;
  requirePlan: boolean;
  currentUserId: string | null;
  selected: string | null;
  onSelect: (name: string | null) => void;
  onOpenRequirement: (key: string) => void;
  /** Open the runner card under Setup. */
  onSetupRunner: () => void;
}) {
  const [changes, setChanges] = useState<Change[] | null>(null);
  const [error, setError] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [dialog, setDialog] = useState<"new" | "extract" | null>(null);

  function load() {
    apiRequest<{ changes: Change[] }>(`/api/teams/${teamId}/changes`, { token })
      .then((p) => setChanges(p.changes))
      .catch((e) => setError(e instanceof Error ? e.message : "Could not load changes"));
  }
  useEffect(() => { setChanges(null); load(); /* eslint-disable-next-line */ }, [teamId, token]);

  if (error) return <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>;
  if (changes === null) return <div className="ws-empty-sm">Loading changes…</div>;

  if (selected) {
    const c = changes.find((x) => x.name === selected);
    if (!c) return <div className="ws-empty-sm">Change not found. <button className="ws-linklike" onClick={() => onSelect(null)}>Back</button></div>;
    return <ChangeDetail token={token} teamId={teamId} change={c} can={can} onSetupRunner={onSetupRunner} requiredApprovals={requiredApprovals} blockSelfApproval={blockSelfApproval} requirePlan={requirePlan} currentUserId={currentUserId} onChanged={load} onBack={() => onSelect(null)} onOpenRequirement={onOpenRequirement} />;
  }

  const dialogs = dialog && (
    <NewChangeDialog token={token} teamId={teamId} extract={dialog === "extract"} onClose={() => setDialog(null)} onCreated={(c) => { setDialog(null); load(); onSelect(c.name); }} />
  );
  const actions = can.write_spec && (
    <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
      <button className="ws-btn primary" onClick={() => setDialog("new")}>+ New change</button>
      <button className="ws-btn" onClick={() => setDialog("extract")}>Extract from repo</button>
    </div>
  );

  if (changes.length === 0) {
    return (
      <>
        {dialogs}
        <div className="ws-empty">
          <h2>No changes yet</h2>
          <p>A change bundles requirement edits with the tasks that implement them. Nothing goes live until it is merged.</p>
          {can.write_spec && <button className="ws-btn primary" onClick={() => setDialog("new")}>+ New change</button>}
        </div>
      </>
    );
  }

  const archived = changes.filter((c) => c.status === "archived");
  return (
    <div className="ws-grid" style={{ gap: 16 }}>
      {dialogs}
      {actions}
      <div className="spec-board">
        {COLUMNS.map((col) => {
          const items = changes.filter((c) => c.status === col);
          return (
            <div className="spec-col" key={col}>
              <div className="spec-col-head">{CHANGE_STATUS_LABEL[col]} <span className="badge">{items.length}</span></div>
              {items.length === 0 && <div className="ws-empty-sm">–</div>}
              {items.map((c) => <ChangeCard key={c.id} c={c} onOpen={() => onSelect(c.name)} />)}
            </div>
          );
        })}
      </div>
      {archived.length > 0 && (
        <div>
          <button className="ws-linklike" onClick={() => setShowArchived((v) => !v)}>{showArchived ? "Hide" : "Show"} {archived.length} archived</button>
          {showArchived && <div className="spec-board" style={{ marginTop: 10 }}><div className="spec-col">{archived.map((c) => <ChangeCard key={c.id} c={c} onOpen={() => onSelect(c.name)} />)}</div></div>}
        </div>
      )}
    </div>
  );
}

function ChangeCard({ c, onOpen }: { c: Change; onOpen: () => void }) {
  const open = c.tasks.filter((t) => !t.done).length;
  const corrective = c.tasks.filter((t) => t.kind === "corrective" && !t.done).length;
  return (
    <div className="ws-card spec-card" onClick={onOpen}>
      <div className="spec-title">{c.title}</div>
      <div className="spec-sub">{c.name}</div>
      <div className="spec-sub" style={{ marginTop: 8 }}>
        {c.deltas.length} delta{c.deltas.length === 1 ? "" : "s"} · {open} open task{open === 1 ? "" : "s"}
        {corrective > 0 && <span style={{ color: "#b91c1c" }}> · {corrective} corrective</span>}
        {c.prRefs.length > 0 && <span> · {c.prRefs.length} PR{c.prRefs.length === 1 ? "" : "s"}</span>}
      </div>
      <div className="spec-sub">updated {timeAgo(c.updatedAt)}</div>
    </div>
  );
}

function ChangeDetail({ token, teamId, change, can, onSetupRunner, requiredApprovals, blockSelfApproval, requirePlan, currentUserId, onChanged, onBack, onOpenRequirement }: {
  token: string; teamId: string; change: Change; can: SpecCan; onSetupRunner: () => void; requiredApprovals: number; blockSelfApproval: boolean; requirePlan: boolean; currentUserId: string | null;
  onChanged: () => void; onBack: () => void; onOpenRequirement: (key: string) => void;
}) {
  const [lint, setLint] = useState<Lint | null>(null);
  const [questions, setQuestions] = useState<Question[]>([]);
  const [verdicts, setVerdicts] = useState<Record<string, number>>({});
  const [comments, setComments] = useState<Comment[]>([]);
  const [newComment, setNewComment] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [newTask, setNewTask] = useState("");
  const [newQ, setNewQ] = useState("");
  const [issueUrl, setIssueUrl] = useState(change.issueUrl ?? "");
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [editing, setEditing] = useState(false);
  const [tab, setTab] = useState<"work" | "spec" | "discussion" | null>(null);
  const [moreSummary, setMoreSummary] = useState(false);
  const [openDelta, setOpenDelta] = useState<string | null>(null);
  const [summary, setSummary] = useState(change.summary);
  const [design, setDesign] = useState(change.design ?? "");
  const [nonGoalsText, setNonGoalsText] = useState((change.nonGoals ?? []).join("\n"));
  const [deltas, setDeltas] = useState<Delta[]>(change.deltas);

  function loadSide() {
    apiRequest<{ lint: Lint; questions: Question[]; verdicts?: Record<string, number> }>(`/api/teams/${teamId}/changes/${change.name}/analysis`, { token })
      .then((a) => { setLint(a.lint); setQuestions(a.questions); setVerdicts(a.verdicts ?? {}); }).catch(() => undefined);
    apiRequest<{ comments: Comment[] }>(`/api/teams/${teamId}/changes/${change.name}/comments`, { token })
      .then((c) => setComments(c.comments)).catch(() => undefined);
  }
  // With the rule on, the writers of a change cannot approve it and theirs do not count.
  const isAuthor = (id: string | null) => blockSelfApproval && id !== null && (change.authors ?? []).includes(id);
  const iWrote = isAuthor(currentUserId);
  const approvals = (change.approvals ?? []).filter((a) => !isAuthor(a.userId));
  // Whether a runner is there to pick the work up. Asked again while something is waiting
  // for one, and the change is reloaded then too, so the screen moves on by itself.
  const [runner, setRunner] = useState<RunnerStatus | null>(null);
  const buildState = change.build?.state;
  useEffect(() => {
    let live = true;
    const load = () => {
      apiRequest<RunnerStatus>(`/api/teams/${teamId}/specs/runner`, { token }).then((r) => { if (live) setRunner(r); }).catch(() => undefined);
      if (buildState === "queued" || buildState === "running") onChanged();
    };
    load();
    const timer = setInterval(load, buildState === "queued" || buildState === "running" ? 6000 : 20000);
    return () => { live = false; clearInterval(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [teamId, token, buildState]);

  const iApproved = Boolean(currentUserId && approvals.some((a) => a.userId === currentUserId));
  const approve = (on: boolean) => act("approve", () => apiRequest(`/api/teams/${teamId}/changes/${change.name}/approve`, { method: on ? "POST" : "DELETE", token }));
  const postComment = () => act("comment", async () => {
    await apiRequest(`/api/teams/${teamId}/changes/${change.name}/comments`, { method: "POST", token, body: { body: newComment.trim() } });
    setNewComment("");
  });
  useEffect(() => { loadSide(); setIssueUrl(change.issueUrl ?? ""); setSummary(change.summary); setDesign(change.design ?? ""); setDeltas(change.deltas); setNonGoalsText((change.nonGoals ?? []).join("\n")); /* eslint-disable-next-line */ }, [change.name, change.updatedAt]);

  async function act(label: string, fn: () => Promise<unknown>) {
    setBusy(label); setError("");
    try { await fn(); onChanged(); loadSide(); }
    catch (e) { setError(e instanceof Error ? e.message : "Action failed"); }
    finally { setBusy(""); }
  }
  const setStatus = (status: ChangeStatus) => act(status, () => apiRequest(`/api/teams/${teamId}/changes/${change.name}`, { method: "PATCH", token, body: { status } }));
  const task = (id: string, action: string) => act(id + action, () => apiRequest(`/api/teams/${teamId}/changes/${change.name}/tasks/${id}`, { method: "POST", token, body: { action } }));
  const addTask = () => act("add", async () => {
    await apiRequest(`/api/teams/${teamId}/changes/${change.name}/tasks`, { method: "POST", token, body: { text: newTask.trim() } });
    setNewTask("");
  });
  const saveIssue = () => act("issue", () => apiRequest(`/api/teams/${teamId}/changes/${change.name}`, { method: "PATCH", token, body: { issueUrl: issueUrl.trim() || null } }));
  const editable = change.status === "proposed" || change.status === "in_progress";
  const saveEdits = () => act("edit", async () => {
    await apiRequest(`/api/teams/${teamId}/changes/${change.name}`, {
      method: "PATCH", token,
      body: {
        summary, design: design || null, nonGoals: lines(nonGoalsText),
        deltas: deltas.filter((d) => d.delta !== "renamed").map((d) => ({ key: d.key, title: d.title ?? d.key, statement: d.statement, criteria: d.criteria, delta: d.delta, group: d.group ?? undefined })),
      },
    });
    setEditing(false);
  });
  const setDelta = (i: number, patch: Partial<Delta>) => setDeltas((ds) => ds.map((d, j) => (j === i ? { ...d, ...patch } : d)));
  const lines = (t: string) => t.split("\n").map((x) => x.trim()).filter(Boolean);
  const answer = (q: Question, dismiss = false) => act(q.id, () => apiRequest(`/api/teams/${teamId}/questions/${q.id}`, { method: "PATCH", token, body: { answer: answers[q.id] ?? "", dismiss } }));
  const askQ = () => act("ask", async () => {
    await apiRequest(`/api/teams/${teamId}/questions`, { method: "POST", token, body: { question: newQ.trim(), changeName: change.name } });
    setNewQ("");
  });

  const openQ = questions.filter((q) => q.status === "open");
  const doneQ = questions.filter((q) => q.status !== "open");
  const errors = lint?.counts.error ?? 0;

  return (
    <div className="ws-grid" style={{ gap: 16, maxWidth: 1100 }}>
      <div className="spec-head">
        <div>
          <button className="ws-linklike" onClick={onBack}>← All changes</button>
          <h2 style={{ margin: "6px 0 4px" }}>{change.title}</h2>
          <div className="spec-sub">
            <span className={`st-badge ${change.status === "merged" ? "st-active" : change.status === "archived" ? "st-deprecated" : "st-draft"}`}>{CHANGE_STATUS_LABEL[change.status]}</span>
            <span> · {change.deltas.length} delta{change.deltas.length === 1 ? "" : "s"} · {change.tasks.filter((t) => !t.done).length} open task{change.tasks.filter((t) => !t.done).length === 1 ? "" : "s"}{openQ.length ? ` · ${openQ.length} open question${openQ.length === 1 ? "" : "s"}` : ""}</span>
          </div>
        </div>
        {can.discuss && (
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            {editing ? (
              <>
                <button className="ws-btn sm primary" disabled={!!busy} onClick={saveEdits}>Save</button>
                <button className="ws-btn sm" disabled={!!busy} onClick={() => { setEditing(false); setSummary(change.summary); setDesign(change.design ?? ""); setDeltas(change.deltas); }}>Cancel</button>
              </>
            ) : (
              <details className="ws-menu">
                <summary className="ws-btn sm">More ▾</summary>
                <div onClick={(e) => { (e.currentTarget.closest("details") as HTMLDetailsElement).open = false; }}>
                  {change.status === "proposed" && can.work && <button onClick={() => setStatus("in_progress")}><b>Start</b><span>Agents can claim tasks</span></button>}
                  {editable && can.write_spec && <button onClick={() => setEditing(true)}><b>Edit</b><span>Summary, design note, and deltas</span></button>}
                  {editable && <button disabled={iWrote} onClick={() => approve(!iApproved)}><b>{iApproved ? "Withdraw approval" : "Approve"}</b><span>{iWrote ? "You wrote this, so someone else approves it" : requiredApprovals > 0 ? `${approvals.length}/${requiredApprovals} approvals` : `${approvals.length} approval${approvals.length === 1 ? "" : "s"}`}</span></button>}
                  {editable && can.work && <button disabled={approvals.length < requiredApprovals} onClick={() => { if (confirm("Mark merged? Added and modified deltas become the live requirements; removed ones are retired.")) setStatus("merged"); }}><b>Mark merged</b><span>{approvals.length < requiredApprovals ? `Needs ${requiredApprovals} approval(s)` : "Deltas become the live spec"}</span></button>}
                  {change.status !== "archived" ? <button onClick={() => setStatus("archived")}><b>Archive</b><span>Hide without merging</span></button> : <button onClick={() => setStatus("proposed")}><b>Reopen</b><span>Back to proposed</span></button>}
                  <div className="ws-menu-info"><b>{change.name}</b><span>{change.sourceFormat ?? "proposal"}{change.sourcePath ? ` · ${change.sourcePath}` : ""}</span></div>
                </div>
              </details>
            )}
          </div>
        )}
      </div>
      {error && <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>}
      {editing ? (
        <textarea className="ws-input spec-textarea" rows={2} placeholder="Summary: why this change" value={summary} onChange={(e) => setSummary(e.target.value)} />
      ) : change.summary ? (
        <div>
          <p className={`spec-statement spec-summary-text${moreSummary ? "" : " clamp"}`} style={{ margin: 0 }}>{change.summary}</p>
          {change.summary.length > 180 && <button className="ws-linklike" style={{ fontSize: 12.5 }} onClick={() => setMoreSummary((m) => !m)}>{moreSummary ? "Show less" : "Show more"}</button>}
        </div>
      ) : null}

      {!editing && change.status !== "archived" && (
        <Lifecycle change={change} openQuestions={openQ.length} verdicts={verdicts} requiredApprovals={requiredApprovals} approvals={approvals.length} iApproved={iApproved}
          canWork={can.work} canApprove={can.discuss && !iWrote} iWrote={iWrote} busy={!!busy} onStart={() => setStatus("in_progress")} onApprove={() => approve(true)}
          onMerge={() => { if (confirm("Mark merged? Added and modified deltas become the live requirements; removed ones are retired.")) setStatus("merged"); }} />
      )}

      {!editing && (change.status === "proposed" || change.status === "in_progress" || change.build) && (
        <BuildBar change={change} requirePlan={requirePlan} canPlan={can.plan} canBuild={can.build} busy={!!busy} openQuestions={openQ.length} runner={runner} onSetupRunner={onSetupRunner}
          onQueue={(phase) => act("build", () => apiRequest(`/api/teams/${teamId}/changes/${change.name}/build`, { method: "POST", token, body: { phase } }))}
          onCancel={() => act("build", () => apiRequest(`/api/teams/${teamId}/changes/${change.name}/build`, { method: "DELETE", token }))} />
      )}

      {(() => {
        const defaultTab = change.status === "merged" || change.status === "archived" ? "discussion" : (openQ.length + change.tasks.filter((t) => !t.done).length > 0 || change.deltas.length === 0) ? "work" : "spec";
        const cur = editing ? "spec" : (tab ?? defaultTab);
        const workCount = openQ.length + change.tasks.filter((t) => !t.done).length;
        const discCount = comments.length + doneQ.length + change.prRefs.length + (change.issueUrl ? 1 : 0);
        return (
          <>
            {!editing && (
              <div className="ws-subtabs">
                <button className={`ws-subtab${cur === "work" ? " active" : ""}`} onClick={() => setTab("work")}>Work{workCount ? ` (${workCount})` : ""}</button>
                <button className={`ws-subtab${cur === "spec" ? " active" : ""}`} onClick={() => setTab("spec")}>Spec changes ({change.deltas.length})</button>
                <button className={`ws-subtab${cur === "discussion" ? " active" : ""}`} onClick={() => setTab("discussion")}>Discussion{discCount ? ` (${discCount})` : ""}</button>
              </div>
            )}

            {cur === "work" && (
              <div className="ws-grid" style={{ gap: 16 }}>
                {openQ.length > 0 && (
                  <div className="ws-card">
                    <h3 className="ws-sec-title">Open questions <span className="badge">{openQ.length}</span></h3>
            {openQ.map((q) => (
              <div className="spec-question" key={q.id}>
                <div className="spec-title">{q.question}</div>
                {q.requirementKey && <div className="spec-sub">about <code>{q.requirementKey}</code></div>}
                {can.discuss && (
                  <div className="spec-answer">
                    {q.options.length > 0 && (
                      <div className="ws-tagchips" style={{ marginBottom: 6 }}>
                        {q.options.map((o) => <button key={o} className={`ws-tagchip spec-option${answers[q.id] === o ? " on" : ""}`} onClick={() => setAnswers((a) => ({ ...a, [q.id]: o }))}>{o}</button>)}
                      </div>
                    )}
                    <div style={{ display: "flex", gap: 6 }}>
                      <input className="ws-input" placeholder="Answer" value={answers[q.id] ?? ""} onChange={(e) => setAnswers((a) => ({ ...a, [q.id]: e.target.value }))} />
                      <button className="ws-btn sm primary" disabled={!!busy || !(answers[q.id] ?? "").trim()} onClick={() => answer(q)}>Answer</button>
                      <button className="ws-btn sm" disabled={!!busy} onClick={() => answer(q, true)}>Dismiss</button>
                    </div>
                  </div>
                )}
              </div>
            ))}
                  </div>
                )}
                <div className="ws-card">
                  <h3 className="ws-sec-title">Tasks <span className="spec-sub">({change.tasks.filter((t) => t.done).length}/{change.tasks.length} done)</span></h3>
            {change.tasks.length === 0 && <div className="ws-empty-sm">No tasks.</div>}
            {change.tasks.map((t) => (
              <div className={`spec-task${t.done ? " done" : ""}`} key={t.id}>
                <div>
                  <span className="spec-task-id">{t.id}</span>
                  {t.kind === "corrective" && <span className="st-badge st-deprecated" style={{ marginRight: 6 }}>fix</span>}
                  {t.text}
                  <div className="spec-sub">
                    {t.requirementKeys.map((k) => <button key={k} className="ws-linklike" onClick={() => onOpenRequirement(k)}><code>{k}</code></button>)}
                    {t.claimedBy && !t.done && <span> · claimed by {t.claimedBy}</span>}
                    {t.note && <span> · {t.note}</span>}
                  </div>
                </div>
                {can.work && (
                  <div style={{ display: "flex", gap: 4 }}>
                    {!t.done && <button className="ws-btn sm" disabled={!!busy} onClick={() => task(t.id, "complete")}>Done</button>}
                    {t.done && <button className="ws-btn sm" disabled={!!busy} onClick={() => task(t.id, "reopen")}>Reopen</button>}
                    {!t.done && t.claimedBy && <button className="ws-btn sm" disabled={!!busy} onClick={() => task(t.id, "release")}>Release</button>}
                  </div>
                )}
              </div>
            ))}
            {can.work && (
              <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                <input className="ws-input" placeholder="New task" value={newTask} onChange={(e) => setNewTask(e.target.value)} />
                <button className="ws-btn sm" disabled={!!busy || !newTask.trim()} onClick={addTask}>Add</button>
              </div>
            )}
                </div>
                {can.discuss && (
                  <div className="ws-card">
                    <h3 className="ws-sec-title">Ask a question</h3>
                    <p className="spec-hint" style={{ marginTop: 0 }}>Anything the implementer must not guess at. Agents ask these too.</p>
            {can.discuss && (
              <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                <input className="ws-input" placeholder="Ask a question the implementer must not guess at" value={newQ} onChange={(e) => setNewQ(e.target.value)} />
                <button className="ws-btn sm" disabled={!!busy || newQ.trim().length < 3} onClick={askQ}>Add</button>
              </div>
            )}
                  </div>
                )}
              </div>
            )}

            {cur === "spec" && (
              <div className="ws-grid" style={{ gap: 16 }}>
                <div className="ws-card">
                  <h3 className="ws-sec-title"><Term id="delta">Requirement deltas</Term> <span className="spec-sub">(click one to see its criteria)</span></h3>
            {change.deltas.length === 0 && !editing && <div className="ws-empty-sm">No requirement deltas: this change only carries tasks.</div>}
            {editing && deltas.map((d, i) => (
              <div className="spec-delta" key={d.key + d.delta + i} style={{ display: "grid", gap: 6 }}>
                <div className="spec-delta-head">
                  <span className={`st-badge ${d.delta === "removed" ? "st-deprecated" : d.delta === "added" ? "st-active" : "st-draft"}`}>{DELTA_LABEL[d.delta]}</span>
                  <code className="spec-key">{d.key}</code>
                  <button className="ws-btn sm danger" style={{ marginLeft: "auto" }} onClick={() => setDeltas((ds) => ds.filter((_, j) => j !== i))}>Drop</button>
                </div>
                {d.delta !== "removed" && (
                  <>
                    <input className="ws-input" value={d.title ?? ""} placeholder="Title" onChange={(e) => setDelta(i, { title: e.target.value })} />
                    <textarea className="ws-input spec-textarea" rows={2} value={d.statement} placeholder="Statement" onChange={(e) => setDelta(i, { statement: e.target.value })} />
                    <ParsedField className="ws-input spec-textarea" rows={3} value={d.criteria} placeholder="Criteria, one per line" format={formatLines} parse={parseLines} onChange={(criteria) => setDelta(i, { criteria })} />
                  </>
                )}
              </div>
            ))}
            {editing && (
              <button className="ws-btn sm" style={{ marginTop: 8 }} onClick={() => setDeltas((ds) => [...ds, { key: "", delta: "added", title: "", statement: "", criteria: [], group: ds[0]?.group ?? change.name, renamedFrom: null }])}>+ Requirement</button>
            )}
                  {!editing && change.deltas.map((d) => {
                    const id = d.key + d.delta; const open = openDelta === id;
                    return (
                      <div className={`spec-delta compact${open ? " open" : ""}`} key={id} data-delta={d.delta}>
                        <button className="spec-delta-head spec-delta-toggle" onClick={() => setOpenDelta(open ? null : id)}>
                          <span className={`st-badge ${d.delta === "removed" ? "st-deprecated" : d.delta === "added" ? "st-active" : "st-draft"}`}>{DELTA_LABEL[d.delta]}</span>
                          <span className="spec-title" style={{ fontWeight: 600 }}>{d.title ?? d.key}</span>
                          <code className="spec-key">{d.key}</code>
                          <span className="spec-sub" style={{ marginLeft: "auto" }}>{d.criteria.length} criteria {open ? "▾" : "▸"}</span>
                        </button>
                        {open && (
                          <div className="spec-delta-body">
                            {d.renamedFrom && <div className="spec-sub">from <code>{d.renamedFrom}</code></div>}
                            {d.statement && <div className="spec-sub" style={{ marginTop: 4 }}>{d.statement}</div>}
                            {d.criteria.length > 0 && <ol className="spec-criteria compact">{d.criteria.map((c, i) => <li key={i}>{c}</li>)}</ol>}
                            <button className="ws-linklike" style={{ fontSize: 12.5 }} onClick={() => onOpenRequirement(d.key)}>Open requirement →</button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
          {lint && lint.findings.some((f) => f.severity !== "info") && (
            <div className="ws-card">
              <h3 className="ws-sec-title">Spec lint <span className="spec-sub">({lint.counts.error ?? 0} errors, {lint.counts.warn ?? 0} warnings)</span></h3>
              {lint.findings.filter((f) => f.severity !== "info").map((f, i) => (
                <div className="spec-lint" key={i} data-sev={f.severity}>
                  <b>{f.severity}</b> <code className="spec-key">{f.key}</code> {f.message} <span className="spec-hint">{f.suggestion}</span>
                </div>
              ))}
            </div>
          )}

          {editing ? (
            <div className="ws-card">
              <h3 className="ws-sec-title">Non-goals</h3>
              <textarea className="ws-input spec-textarea" rows={3} placeholder="One per line: what this change deliberately does not do" value={nonGoalsText} onChange={(e) => setNonGoalsText(e.target.value)} />
              <p className="spec-hint">Agents priming on these requirements are told not to build these.</p>
            </div>
          ) : (change.nonGoals ?? []).length > 0 ? (
            <div className="ws-card">
              <h3 className="ws-sec-title">Non-goals <span className="spec-sub">(agents are told not to build these)</span></h3>
              <ul className="spec-nongoals">{change.nonGoals.map((g, i) => <li key={i}>{g}</li>)}</ul>
            </div>
          ) : null}
          {editing ? (
            <div className="ws-card">
              <h3 className="ws-sec-title">Design</h3>
              <textarea className="ws-input spec-textarea" rows={8} placeholder="Approach, trade-offs, interfaces (markdown)" value={design} onChange={(e) => setDesign(e.target.value)} />
            </div>
          ) : change.design ? (
            <details className="ws-fold">
              <summary>Design note</summary>
              <div className="ws-fold-body"><pre className="spec-pre">{change.design}</pre></div>
            </details>
          ) : null}
              </div>
            )}

            {cur === "discussion" && (
              <div className="ws-grid" style={{ gap: 16 }}>
                {doneQ.length > 0 && (
                  <div className="ws-card">
                    <h3 className="ws-sec-title">Answered questions <span className="spec-sub">({doneQ.length})</span></h3>
            {doneQ.map((q) => (
              <div className="spec-question done" key={q.id}>
                <div className="spec-sub">{q.question}</div>
                <div className="spec-sub"><b>{q.status === "dismissed" ? "dismissed" : q.answer}</b>{q.answeredBy ? ` · ${q.answeredBy}` : ""}</div>
              </div>
            ))}
                  </div>
                )}
                <div className="ws-card">
                  <h3 className="ws-sec-title">Comments and links</h3>
            {approvals.length > 0 && <div className="spec-sub" style={{ marginBottom: 8 }}>Approved by {approvals.map((a) => a.email ?? a.userId).join(", ")}{requiredApprovals ? ` · ${requiredApprovals} required` : ""}</div>}
            {comments.length === 0 && <div className="ws-empty-sm">No comments yet. Agents can comment too, with comment_on_change.</div>}
            {comments.map((c) => (
              <div className="spec-question" key={c.id}>
                <div className="spec-sub"><b>{c.author ?? c.actor}</b>{c.actor === "agent" && <span className="st-badge st-draft" style={{ marginLeft: 6 }}>agent</span>} · {timeAgo(c.createdAt)}{c.requirementKey && <> · <button className="ws-linklike" onClick={() => onOpenRequirement(c.requirementKey!)}><code>{c.requirementKey}</code></button></>}</div>
                <div style={{ fontSize: 13.5, lineHeight: 1.55, whiteSpace: "pre-wrap" }}>{c.body}</div>
              </div>
            ))}
            <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
              <input className="ws-input" placeholder="Comment" value={newComment} onChange={(e) => setNewComment(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && newComment.trim()) postComment(); }} />
              <button className="ws-btn sm" disabled={!!busy || !newComment.trim()} onClick={postComment}>Post</button>
            </div>
            <h4 style={{ margin: "14px 0 6px" }}>Links</h4>
            <div className="spec-sub" style={{ marginBottom: 6 }}>
              {change.prRefs.length === 0 ? "No PRs verified against this change yet." : change.prRefs.map((p) => {
                const u = prUrl(p);
                return <span key={p} style={{ marginRight: 8 }}>{u ? <a href={u} target="_blank" rel="noreferrer">{p}</a> : p}</span>;
              })}
            </div>
            <div style={{ display: "flex", gap: 6 }}>
              <input className="ws-input" placeholder="Tracker issue URL (Linear, Jira, GitHub issue)" value={issueUrl} disabled={!can.discuss} onChange={(e) => setIssueUrl(e.target.value)} />
              {can.discuss && <button className="ws-btn sm" disabled={!!busy || issueUrl === (change.issueUrl ?? "")} onClick={saveIssue}>Save</button>}
            </div>
            {change.issueUrl && <div className="spec-sub" style={{ marginTop: 6 }}><a href={change.issueUrl} target="_blank" rel="noreferrer">{change.issueKey ?? change.issueUrl}</a></div>}
                </div>
              </div>
            )}
          </>
        );
      })()}
    </div>
  );
}

// Where this change is in its life, and the one thing that moves it forward. Steps:
// proposed -> planned (questions answered, tasks exist) -> built (tasks done) -> verified
// (verdicts recorded for its requirements) -> approved -> merged.
function Lifecycle({ change, openQuestions, verdicts, requiredApprovals, approvals, iApproved, canWork, canApprove, iWrote, busy, onStart, onApprove, onMerge }: {
  change: Change; openQuestions: number; verdicts: Record<string, number>; requiredApprovals: number; approvals: number; iApproved: boolean;
  canWork: boolean; canApprove: boolean; iWrote: boolean; busy: boolean; onStart: () => void; onApprove: () => void; onMerge: () => void;
}) {
  const tasks = change.tasks ?? [];
  const merged = change.status === "merged";
  const planned = tasks.length > 0 && openQuestions === 0;
  const built = planned && tasks.every((t) => t.done);
  const verdictTotal = Object.values(verdicts).reduce((a, b) => a + b, 0);
  const contradicted = (verdicts.contradicted ?? 0) > 0;
  const verified = built && verdictTotal > 0 && !contradicted;
  const approved = requiredApprovals === 0 ? verified : approvals >= requiredApprovals;
  const steps = [
    { id: "proposed", label: "Proposed", done: true },
    { id: "planned", label: "Planned", done: planned || merged },
    { id: "built", label: "Built", done: built || merged },
    { id: "verified", label: "Verified", done: verified || merged, blocked: contradicted && !merged },
    ...(requiredApprovals > 0 ? [{ id: "approved", label: `Approved ${approvals}/${requiredApprovals}`, done: approved || merged }] : []),
    { id: "merged", label: "Merged", done: merged },
  ];
  const currentIdx = merged ? steps.length - 1 : steps.findIndex((s) => !s.done);

  const analyzePrompt = `Analyze change "${change.name}" in Cognivio: call analyze_change, ask any questions that block implementation with ask_questions, then add the implementation tasks with add_task.`;
  const implementPrompt = `Implement change "${change.name}" from Cognivio: prime_context on it, claim the next open task with claim_task, implement it, complete_task, and repeat.`;
  const verifyPrompt = `Verify change "${change.name}" before the PR: call verify_plan for the changed files, check every acceptance criterion of the requirements it touches, then record_verification with a verdict and evidence per criterion.`;

  let now: { title: string; text: string; action?: { label: string; onClick: () => void }; prompt?: string };
  if (merged) now = { title: "Merged", text: "The deltas are the live spec. Export writes them back to the repo." };
  else if (contradicted) now = { title: "A verdict contradicts the spec", text: "Decide in Review whether the code or the spec is right. Merging is still allowed, but the disagreement stays on record." };
  else if (openQuestions > 0) now = { title: `Answer ${openQuestions} question${openQuestions === 1 ? "" : "s"}`, text: "The agent asked before building. Answers go into the spec and unblock the tasks below." };
  else if (tasks.length === 0) now = { title: "Plan it", text: "No tasks yet. Ask your agent to challenge the change and break it into tasks, or add tasks by hand below.", prompt: analyzePrompt };
  else if (!built) {
    const open = tasks.filter((t) => !t.done).length;
    now = { title: `${open} task${open === 1 ? "" : "s"} to build`, text: change.status === "proposed" ? "Start the change so agents can claim tasks, then hand them the work." : "An agent claims a task, implements it, and marks it complete.", prompt: implementPrompt,
      action: change.status === "proposed" && canWork ? { label: "Start", onClick: onStart } : undefined };
  }
  else if (verdictTotal === 0) now = { title: "Verify before the PR", text: "Tasks are done but no verdicts exist for these requirements. Ask the agent to verify the diff against the acceptance criteria.", prompt: verifyPrompt };
  else if (!approved) now = { title: `Needs ${requiredApprovals - approvals} more approval${requiredApprovals - approvals === 1 ? "" : "s"}`, text: iWrote ? "You wrote or edited this change, so someone else has to approve it." : "Read the deltas and the review thread, then approve. Approvals reset if the text is edited.",
    action: canApprove && !iApproved ? { label: "Approve", onClick: onApprove } : undefined };
  else now = { title: "Ready to merge", text: "Built, verified, and approved. Merging makes the added and modified deltas the live requirements.", action: canWork ? { label: "Mark merged", onClick: onMerge } : undefined };

  return (
    <div className="lc">
      <div className="lc-steps">
        {steps.map((s, i) => (
          <span key={s.id} style={{ display: "contents" }}>
            {i > 0 && <span className={`lc-line${steps[i - 1].done ? " done" : ""}`} />}
            <span className={`lc-step${s.done ? " done" : ""}${i === currentIdx ? " current" : ""}${"blocked" in s && s.blocked ? " blocked" : ""}`}>
              <span className="dot">{s.done ? "✓" : "blocked" in s && s.blocked ? "!" : i + 1}</span>{s.label}
            </span>
          </span>
        ))}
      </div>
      <div className="lc-now">
        <p><b>{now.title}</b>{now.text}</p>
        {now.action && <button className="ws-btn sm primary" disabled={busy} onClick={now.action.onClick}>{now.action.label}</button>}
      </div>
      {now.prompt && <AgentPrompt label="Ask your agent" text={now.prompt} />}
    </div>
  );
}


// Hands the change to an agent. Cognivio cannot run code, so these buttons only put the
// change in a queue; a runner (runner/cognivio_runner.py) on a dev machine or in CI picks
// it up. A change goes through three agent runs: plan (read-only, returns a plan and
// questions for a person), build, and verify (a second agent that did not write the code
// checks the diff against the spec, and the tests are run).
const PHASE_DOING: Record<string, string> = { plan: "planning this", build: "building this", verify: "checking the build" };
const PHASE_NEXT: Record<string, string> = { plan: "a plan", build: "the build", verify: "the independent check" };

function BuildBar({ change, requirePlan, canPlan, canBuild, busy, openQuestions, runner, onSetupRunner, onQueue, onCancel }: {
  change: Change; requirePlan: boolean; canPlan: boolean; canBuild: boolean; busy: boolean; openQuestions: number; runner: RunnerStatus | null; onSetupRunner: () => void;
  onQueue: (phase: "plan" | "build") => void; onCancel: () => void;
}) {
  const b = change.build;
  const [showLog, setShowLog] = useState(false);
  const noReqs = change.deltas.length === 0;
  const waitingOnAnswers = openQuestions > 0 ? `Answer the ${openQuestions} open question${openQuestions > 1 ? "s" : ""} below first, so the agent does not have to guess.` : "";
  const live = change.status === "proposed" || change.status === "in_progress";
  const phase = b?.phase ?? "build";
  const v = b?.verify;
  const contradicted = v?.counts?.contradicted ?? 0;
  let title = "Build with an agent";
  let text = "An agent first reads the spec and the code and comes back with a plan and its questions. Nothing is built until you approve the plan. Then it builds on a branch, a second agent checks the result against the spec, and the pull request comes back here.";
  const noRunner = runner !== null && !runner.connected;
  if (b?.state === "queued") {
    title = noRunner ? "Waiting, and no runner is connected" : `Waiting for the runner to start ${PHASE_NEXT[phase]}`;
    text = noRunner
      ? (runner?.everSeen ? "The runner that was connected has stopped. Start it again and this is picked up within half a minute." : "Nothing will happen until a runner is started next to your code. It takes one command.")
      : `Queued ${timeAgo(b.requestedAt ?? change.updatedAt)}. The runner checks in every 30 seconds and takes it then.`;
  }
  else if (b?.state === "running") { title = `An agent is ${PHASE_DOING[phase]}`; text = `Picked up by ${b.claimedBy || "a runner"}${b.claimedAt ? " " + timeAgo(b.claimedAt) : ""}.`; }
  else if (b?.state === "planned") { title = openQuestions > 0 ? "The plan is back, with questions for you" : canBuild ? "The plan is ready for your approval" : "The plan is ready"; text = openQuestions > 0 ? waitingOnAnswers : canBuild ? "Read the plan. Approving it starts the build." : "Read the plan. If it is not what you meant, fix the spec and plan again."; }
  else if (b?.state === "review" && b.merged) { title = change.status === "merged" ? "Built and merged" : "The pull request is merged, the change is still open"; text = change.status === "merged" ? "The requirements of this change are now part of the spec." : b.mergeNote || ""; }
  else if (b?.state === "review") { title = contradicted > 0 ? "Built, but the check found problems" : "Ready for a developer to review"; text = b.prUrl ? "A pull request is open. The verdicts per requirement are under Spec review." + (runner?.repoConnected ? " When it is merged, this change is marked as merged too." : "") : `The work is on branch ${b.branch || "spec/" + change.name}. Open a pull request from it to review.`; }
  else if (b?.state === "failed") { title = `The ${phase === "verify" ? "check" : phase} failed`; text = "Read what the runner reported, fix the spec or the setup, and try again."; }
  return (
    <div className={`sp-build sp-build-${b?.state ?? "idle"}${b?.state === "review" && contradicted > 0 ? " sp-build-warn" : ""}`} data-build={b?.state ?? "idle"} data-phase={b ? phase : ""}>
      <div className="sp-build-main">
        <b>{title}</b>
        <span>{text}</span>
        {!b && noReqs && <span className="sp-build-blocked">Add at least one requirement first.</span>}
        {live && !b && noRunner && (canPlan || canBuild) && (
          <span className="sp-build-blocked">{runner?.everSeen ? "No runner is connected right now." : "No runner is set up for this project yet, so a plan or a build would wait."}{" "}
            <button className="ws-linklike" style={{ fontSize: "inherit" }} onClick={onSetupRunner}>Set up the runner</button></span>
        )}
        {live && b?.state === "planned" && !canBuild && openQuestions === 0 && <span className="sp-build-blocked">Waiting for a developer to approve the plan and start the build.</span>}
        {live && !b && !canPlan && <span className="sp-build-blocked">Your spec role cannot start this. A product owner or a developer can.</span>}
        {b?.plan?.text && (b.state === "planned" || showLog) && <pre className="sp-build-log sp-build-plan">{b.plan.text}</pre>}
        {(b?.state === "review" || (b?.state === "failed" && phase === "verify")) && (
          <ul className="sp-build-facts">
            {v?.error ? <li className="bad">The independent check did not run: {v.error}</li> : v && (
              <li className={contradicted > 0 ? "bad" : "ok"}>
                Checked by a second agent: {Object.entries(v.counts).map(([k, n]) => `${n} ${k}`).join(", ") || "no verdicts"}
              </li>
            )}
            {b.tests ? <li className={b.tests.passed ? "ok" : "bad"}>Tests {b.tests.passed ? "passed" : "failed"} (<code>{b.tests.command}</code>)</li>
              : <li className="warn">No tests were run. Give the runner a --test-cmd.</li>}
            {(v?.notChecked?.length ?? 0) > 0 && <li className="warn">{v!.notChecked!.length === 1 ? "1 criterion" : `${v!.notChecked!.length} criteria`} got no verdict: {v!.notChecked!.slice(0, 3).map((c) => c.criterion).join("; ")}</li>}
            {(v?.untested?.length ?? 0) > 0 && <li className="warn">{v!.untested!.length === 1 ? "1 criterion was" : `${v!.untested!.length} criteria were`} accepted with no test behind {v!.untested!.length === 1 ? "it" : "them"}: {v!.untested!.slice(0, 3).map((c) => c.criterion).join("; ")}</li>}
          </ul>
        )}
        {(b?.message || (b?.plan?.text && b.state !== "planned")) && (
          <>
            <button className="ws-linklike" style={{ fontSize: 12.5, justifySelf: "start" }} onClick={() => setShowLog((x) => !x)}>{showLog ? "Hide details" : "Show the plan and what the runner reported"}</button>
            {showLog && b?.message && <pre className="sp-build-log">{b.message}</pre>}
          </>
        )}
      </div>
      <div className="sp-build-actions">
        {b?.state === "queued" && noRunner && <button className="ws-btn sm primary" onClick={onSetupRunner}>Set up the runner</button>}
        {b?.state === "review" && b.prUrl && <a className="ws-btn sm primary" href={b.prUrl} target="_blank" rel="noreferrer">Open the pull request</a>}
        {live && !b && (
          <>
            {canPlan && <button className="ws-btn sm primary" disabled={busy || noReqs} onClick={() => onQueue("plan")}>Plan with an agent</button>}
            {canBuild && !requirePlan && <button className="ws-btn sm" disabled={busy || noReqs || openQuestions > 0} title={waitingOnAnswers || "Skip the plan. Fine for a small, clear change."}
              onClick={() => { if (confirm("Build without a plan? The agent starts writing code right away, and nobody has checked first whether the spec has gaps.")) onQueue("build"); }}>Build without a plan</button>}
          </>
        )}
        {live && b?.state === "planned" && (
          <>
            {canBuild && <button className="ws-btn sm primary" disabled={busy || openQuestions > 0} title={waitingOnAnswers} onClick={() => onQueue("build")}>Approve plan and build</button>}
            {canPlan && <button className="ws-btn sm" disabled={busy} onClick={() => onQueue("plan")}>Plan again</button>}
          </>
        )}
        {live && (b?.state === "failed" || b?.state === "review") && (
          <>
            {canBuild && (!requirePlan || b.plan) && <button className="ws-btn sm" disabled={busy || openQuestions > 0} title={waitingOnAnswers} onClick={() => onQueue("build")}>Build again</button>}
            {canPlan && <button className="ws-btn sm" disabled={busy} onClick={() => onQueue("plan")}>Plan again</button>}
          </>
        )}
        {(phase === "plan" ? canPlan : canBuild) && (b?.state === "queued" || b?.state === "running" || b?.state === "failed" || b?.state === "planned") && (
          <button className="ws-btn sm" disabled={busy} onClick={onCancel}>{b.state === "failed" ? "Clear" : b.state === "planned" ? "Drop the plan" : "Cancel"}</button>
        )}
      </div>
    </div>
  );
}
