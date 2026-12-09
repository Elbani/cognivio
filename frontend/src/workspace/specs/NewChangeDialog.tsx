import { useState } from "react";
import { apiRequest } from "../../lib/api";
import { Change, Draft, DraftRequirement, DraftResponse } from "../../lib/specs";
import { ParsedField, formatCommas, formatLines, parseCommas, parseLines } from "./ParsedField";

// A question per line, with its answer options after pipes: "Question | Yes | No".
type DraftQuestion = Draft["questions"][number];
const formatQuestions = (qs: DraftQuestion[]) => qs.map((q) => [q.question, ...q.options].join(" | ")).join("\n");
const parseQuestions = (text: string): DraftQuestion[] => parseLines(text).map((l) => { const [q, ...o] = l.split("|").map((x) => x.trim()); return { question: q, options: o.filter(Boolean) }; });

type Mode = "draft" | "write";

const EMPTY_REQ: DraftRequirement = { group: "", title: "", statement: "", criteria: [], files: [], delta: "added", key: null };

// Start a change three ways: describe it and let a model draft it (org key), describe it
// and hand the draft to the coding agent (no key), or write the requirements by hand.
// Every path ends in a reviewable draft; nothing goes live until the change is merged.
export function NewChangeDialog({ token, teamId, onCreated, onClose, initialMode = "draft", extract = false }: {
  token: string;
  teamId: string;
  onCreated: (c: Change) => void;
  onClose: () => void;
  initialMode?: Mode;
  extract?: boolean;
}) {
  const [mode, setMode] = useState<Mode>(initialMode);
  const [description, setDescription] = useState("");
  const [group, setGroup] = useState("");
  const [name, setName] = useState("");
  const [draft, setDraft] = useState<Draft | null>(null);
  const [agentPrompt, setAgentPrompt] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function runDraft() {
    setBusy(true); setError(""); setAgentPrompt(null);
    try {
      const res = extract
        ? await apiRequest<DraftResponse>(`/api/teams/${teamId}/specs/extract`, { method: "POST", token })
        : await apiRequest<DraftResponse>(`/api/teams/${teamId}/changes/draft`, { method: "POST", token, body: { description: description.trim(), group: group.trim() || null } });
      if (res.draft) { setDraft(res.draft); if (!name) setName(extract ? "extracted-requirements" : ""); }
      else setAgentPrompt(res.agentPrompt ?? null);
    } catch (e) { setError(e instanceof Error ? e.message : "Drafting failed"); }
    finally { setBusy(false); }
  }

  function startBlank() {
    setDraft({ title: "", summary: "", design: null, requirements: [{ ...EMPTY_REQ }], tasks: [], questions: [] });
  }

  async function apply() {
    if (!draft) return;
    setBusy(true); setError("");
    try {
      const res = await apiRequest<{ change: Change; questions: number }>(`/api/teams/${teamId}/changes/draft/apply`, { method: "POST", token, body: { draft, name: name.trim() || null } });
      onCreated(res.change);
    } catch (e) { setError(e instanceof Error ? e.message : "Could not create the change"); }
    finally { setBusy(false); }
  }

  const setReq = (i: number, patch: Partial<DraftRequirement>) => setDraft((d) => d && { ...d, requirements: d.requirements.map((r, j) => (j === i ? { ...r, ...patch } : r)) });
  const canApply = Boolean(draft && draft.title.trim() && draft.requirements.some((r) => r.title.trim()));

  return (
    <div className="ac-overlay" onClick={onClose}>
      <div className="ac-modal" style={{ maxWidth: 760 }} onClick={(e) => e.stopPropagation()}>
        <div className="ac-modal-head">
          <h2>{extract ? "Extract requirements from the repo" : "New change"}</h2>
          <p>{extract
            ? "Read the README, docs, and tests on the default branch and turn the behavior they guarantee into candidate requirements. You review before anything goes live."
            : "Describe the change and get a draft to review, or write the requirements yourself. Either way it lands as a proposed change."}</p>
        </div>
        <div className="ac-modal-body" style={{ display: "grid", gap: 12 }}>
          {!draft && !extract && (
            <div className="ws-subtabs" style={{ marginBottom: 4 }}>
              <button className={`ws-subtab${mode === "draft" ? " active" : ""}`} onClick={() => setMode("draft")}>Draft from a description</button>
              <button className={`ws-subtab${mode === "write" ? " active" : ""}`} onClick={() => setMode("write")}>Write it myself</button>
            </div>
          )}

          {!draft && mode === "write" && !extract && (
            <div className="ws-grid" style={{ gap: 8 }}>
              <p className="spec-sub">Start with an empty change and add requirements, tasks, and a design note.</p>
              <div><button className="ws-btn primary" onClick={startBlank}>Start writing</button></div>
            </div>
          )}

          {!draft && (mode === "draft" || extract) && (
            <div className="ws-grid" style={{ gap: 10 }}>
              {!extract && (
                <>
                  <label className="scope-label">What should change?
                    <textarea className="ws-input spec-textarea" rows={6} autoFocus placeholder="Users can export their data as CSV from the settings page. Exports over 10,000 rows are emailed instead of downloaded. Admins see who exported what." value={description} onChange={(e) => setDescription(e.target.value)} />
                  </label>
                  <label className="scope-label">Default group (optional)
                    <input className="ws-input" placeholder="export" value={group} onChange={(e) => setGroup(e.target.value)} style={{ maxWidth: 260 }} />
                  </label>
                </>
              )}
              {agentPrompt && (
                <div className="ws-card" style={{ background: "var(--bg-subtle)" }}>
                  <p className="spec-sub" style={{ marginTop: 0 }}>No model key is configured for this organization, so the server cannot draft. Paste this into your coding agent instead; it drafts through MCP and the result shows up under Changes.</p>
                  <pre className="connect-pre"><code>{agentPrompt}</code></pre>
                  <div style={{ display: "flex", gap: 8 }}>
                    <button className="ws-btn sm" onClick={() => navigator.clipboard?.writeText(agentPrompt)}>Copy prompt</button>
                    {!extract && <button className="ws-btn sm" onClick={startBlank}>Write it myself instead</button>}
                  </div>
                </div>
              )}
              {error && <div className="settings-msg err">{error}</div>}
              <div style={{ display: "flex", gap: 8 }}>
                <button className="ws-btn primary" disabled={busy || (!extract && description.trim().length < 10)} onClick={runDraft}>{busy ? "Drafting…" : extract ? "Extract" : "Draft"}</button>
              </div>
            </div>
          )}

          {draft && (
            <div className="ws-grid" style={{ gap: 12 }}>
              <div style={{ display: "grid", gridTemplateColumns: "2fr 1fr", gap: 10 }}>
                <label className="scope-label">Title
                  <input className="ws-input" value={draft.title} onChange={(e) => setDraft({ ...draft, title: e.target.value })} placeholder="Longer sessions" />
                </label>
                <label className="scope-label">Change name (optional)
                  <input className="ws-input" value={name} onChange={(e) => setName(e.target.value)} placeholder="from the title" />
                </label>
              </div>
              <label className="scope-label">Summary
                <textarea className="ws-input spec-textarea" rows={2} value={draft.summary} onChange={(e) => setDraft({ ...draft, summary: e.target.value })} />
              </label>

              <div>
                <div className="ws-sec-title">Requirements <span className="spec-sub">({draft.requirements.length})</span></div>
                {draft.requirements.map((r, i) => (
                  <div className="ws-card" key={i} style={{ padding: 12, marginBottom: 8, display: "grid", gap: 8 }}>
                    <div style={{ display: "grid", gridTemplateColumns: "1fr 2fr auto", gap: 8, alignItems: "end" }}>
                      <label className="scope-label">Group<input className="ws-input" value={r.group} onChange={(e) => setReq(i, { group: e.target.value })} /></label>
                      <label className="scope-label">Title<input className="ws-input" value={r.title} onChange={(e) => setReq(i, { title: e.target.value })} /></label>
                      <button className="ws-btn sm danger" onClick={() => setDraft({ ...draft, requirements: draft.requirements.filter((_, j) => j !== i) })}>Remove</button>
                    </div>
                    {r.delta === "modified" && r.key && <div className="spec-sub">modifies <code className="spec-key">{r.key}</code></div>}
                    <textarea className="ws-input spec-textarea" rows={2} placeholder="The system SHALL …" value={r.statement} onChange={(e) => setReq(i, { statement: e.target.value })} />
                    <ParsedField className="ws-input spec-textarea" rows={3} placeholder={"Criteria, one per line: WHEN … THEN …"} value={r.criteria} format={formatLines} parse={parseLines} onChange={(criteria) => setReq(i, { criteria })} />
                    <ParsedField multiline={false} className="ws-input" placeholder="Files, comma-separated: backend/app/export.py" value={r.files} format={formatCommas} parse={parseCommas} onChange={(files) => setReq(i, { files })} />
                  </div>
                ))}
                <button className="ws-btn sm" onClick={() => setDraft({ ...draft, requirements: [...draft.requirements, { ...EMPTY_REQ, group: draft.requirements[0]?.group ?? group }] })}>+ Requirement</button>
              </div>

              <label className="scope-label">Tasks (one per line)
                <ParsedField className="ws-input spec-textarea" rows={3} value={draft.tasks} format={formatLines} parse={parseLines} onChange={(tasks) => setDraft({ ...draft, tasks })} />
              </label>
              <label className="scope-label">Questions for the product owner (one per line, options after a pipe: Question | Yes | No)
                <ParsedField className="ws-input spec-textarea" rows={3} value={draft.questions} format={formatQuestions} parse={parseQuestions} onChange={(questions) => setDraft({ ...draft, questions })} />
              </label>
              <label className="scope-label">Design note (optional, markdown)
                <textarea className="ws-input spec-textarea" rows={3} value={draft.design ?? ""} onChange={(e) => setDraft({ ...draft, design: e.target.value || null })} />
              </label>
              {draft.sourceFiles && <p className="spec-hint">Drafted from: {draft.sourceFiles.slice(0, 8).join(", ")}{draft.sourceFiles.length > 8 ? ` and ${draft.sourceFiles.length - 8} more` : ""}</p>}
              {error && <div className="settings-msg err">{error}</div>}
            </div>
          )}
        </div>
        <div className="ac-modal-foot">
          {draft && <button className="ws-btn" disabled={busy} onClick={() => setDraft(null)}>Back</button>}
          <span className="spacer" />
          <button className="ws-btn" onClick={onClose}>Cancel</button>
          {draft && <button className="ws-btn primary" disabled={!canApply || busy} onClick={apply}>{busy ? "Creating…" : "Create proposed change"}</button>}
        </div>
      </div>
    </div>
  );
}
