import { useState } from "react";
import { apiRequest } from "../../lib/api";
import { Requirement } from "../../lib/specs";

// Write a requirement by hand. It lands in a change as a proposed delta (reviewed like any
// other) unless "Add directly" is checked, in which case it becomes active immediately.
export function RequirementForm({ token, teamId, groups, changeName, onCreated, onClose }: {
  token: string;
  teamId: string;
  groups: string[];
  changeName?: string;
  onCreated: (r: Requirement) => void;
  onClose: () => void;
}) {
  const [group, setGroup] = useState(groups[0] ?? "");
  const [title, setTitle] = useState("");
  const [statement, setStatement] = useState("");
  const [criteria, setCriteria] = useState("");
  const [files, setFiles] = useState("");
  const [tests, setTests] = useState("");
  const [nonGoals, setNonGoals] = useState("");
  const [direct, setDirect] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const lines = (s: string) => s.split("\n").map((x) => x.trim()).filter(Boolean);
  const ready = group.trim().length > 0 && title.trim().length > 0;

  async function submit() {
    if (!ready || busy) return;
    setBusy(true); setError("");
    try {
      const r = await apiRequest<Requirement>(`/api/teams/${teamId}/requirements`, {
        method: "POST", token,
        body: { group: group.trim(), title: title.trim(), statement: statement.trim(), criteria: lines(criteria), citedPaths: lines(files), citedTests: lines(tests), nonGoals: lines(nonGoals), direct, changeName: changeName || undefined },
      });
      onCreated(r);
    } catch (e) { setError(e instanceof Error ? e.message : "Could not create"); }
    finally { setBusy(false); }
  }

  return (
    <div className="ac-overlay" onClick={onClose}>
      <div className="ac-modal" style={{ maxWidth: 640 }} onClick={(e) => e.stopPropagation()}>
        <div className="ac-modal-head">
          <h2>New requirement</h2>
          <p>One SHALL statement, criteria a reviewer can check against a diff, and the files that implement it.</p>
        </div>
        <div className="ac-modal-body" style={{ display: "grid", gap: 12 }}>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 2fr", gap: 10 }}>
            <label className="scope-label">Group
              <input className="ws-input" list="req-groups" placeholder="auth, billing, export…" value={group} onChange={(e) => setGroup(e.target.value)} />
              <datalist id="req-groups">{groups.map((g) => <option key={g} value={g} />)}</datalist>
            </label>
            <label className="scope-label">Title
              <input className="ws-input" placeholder="Session expiry" value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
            </label>
          </div>
          <label className="scope-label">Statement
            <textarea className="ws-input spec-textarea" rows={2} placeholder="The system SHALL expire a session after 30 minutes of inactivity." value={statement} onChange={(e) => setStatement(e.target.value)} />
          </label>
          <label className="scope-label">Acceptance criteria (one per line)
            <textarea className="ws-input spec-textarea" rows={4} placeholder={"WHEN a session has been idle for 30 minutes THEN the next request returns 401\nWHEN a request arrives before the limit THEN the expiry slides forward"} value={criteria} onChange={(e) => setCriteria(e.target.value)} />
          </label>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
            <label className="scope-label">Files that implement it (one per line)
              <textarea className="ws-input spec-textarea" rows={3} placeholder="backend/app/api/auth.py" value={files} onChange={(e) => setFiles(e.target.value)} />
            </label>
            <label className="scope-label">Tests that prove it (one per line)
              <textarea className="ws-input spec-textarea" rows={3} placeholder="tests/test_auth.py::test_expiry" value={tests} onChange={(e) => setTests(e.target.value)} />
            </label>
          </div>
          <label className="scope-label">Non-goals (one per line, optional)
            <textarea className="ws-input spec-textarea" rows={2} placeholder={"No single sign-on in this capability\nNo remember-me for API keys"} value={nonGoals} onChange={(e) => setNonGoals(e.target.value)} />
            <span className="spec-hint">What this requirement deliberately does not cover. Agents are told not to build it.</span>
          </label>
          <label className="spec-check"><input type="checkbox" checked={direct} onChange={(e) => setDirect(e.target.checked)} /> Add directly as active (skip the change and review step)</label>
          {error && <div className="settings-msg err">{error}</div>}
        </div>
        <div className="ac-modal-foot">
          <span className="spacer" />
          <button className="ws-btn" onClick={onClose}>Cancel</button>
          <button className="ws-btn primary" disabled={!ready || busy} onClick={submit}>{busy ? "Saving…" : direct ? "Add requirement" : "Propose requirement"}</button>
        </div>
      </div>
    </div>
  );
}
