import { useState } from "react";
import { Guide, GuideItem, GuideTarget } from "../lib/specs";

// Guidance, three sizes. NextStep is the big card on Home; SetupChecklist is the one-time
// list shown until it is complete; RailHint is the one-liner at the bottom of the sidebar so
// the next step follows the user onto every page.

export function NextStep({ guide, onGo }: { guide: Guide; onGo: (t: GuideTarget) => void }) {
  const [first, ...rest] = guide.next;
  if (!first) return null;
  return (
    <div className="gd-next">
      <div className="gd-next-main">
        <span className="gd-kicker">Next step</span>
        <h2>{first.title}</h2>
        <p>{first.why}</p>
        <button className="ws-btn primary" onClick={() => onGo(first.target)}>{verb(first)}</button>
      </div>
      {rest.length > 0 && (
        <div className="gd-next-rest">
          <span className="gd-kicker">Then</span>
          {rest.slice(0, 4).map((n) => (
            <button key={n.id} className="gd-row" onClick={() => onGo(n.target)}>
              <span>{n.title}</span><span className="arr">→</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export function SetupChecklist({ guide, onGo, compact = false }: { guide: Guide; onGo: (t: GuideTarget) => void; compact?: boolean }) {
  if (guide.setupDone === guide.setup.length) return null;
  return (
    <div className={`gd-setup${compact ? " compact" : ""}`}>
      <div className="gd-setup-head">
        <b>Get to your first build</b>
        <span className="spec-sub">{guide.setupDone} of {guide.setup.length} done</span>
        <span className="gd-bar"><span style={{ width: `${(guide.setupDone / guide.setup.length) * 100}%` }} /></span>
      </div>
      <div className="gd-steps">
        {guide.setup.map((s, i) => (
          <button key={s.id} className={`gd-step${s.done ? " done" : ""}`} onClick={() => onGo(s.target)} disabled={s.done}>
            <span className="n">{s.done ? "✓" : i + 1}</span>
            <span className="body">
              <b>{s.title}</b>
              {!compact && <span>{s.detail}</span>}
            </span>
          </button>
        ))}
      </div>
    </div>
  );
}

export function RailHint({ guide, onGo }: { guide: Guide | null; onGo: (t: GuideTarget) => void }) {
  const first = guide?.next[0];
  if (!first) return null;
  return (
    <button className="gd-rail" onClick={() => onGo(first.target)} title={first.why}>
      <span className="gd-kicker">Next step</span>
      <span className="t">{first.title}</span>
    </button>
  );
}

// A short imperative for the button, derived from the item id.
function verb(n: GuideItem): string {
  if (n.id === "contradictions") return "Open the inbox";
  if (n.id === "questions") return "Answer them";
  if (n.id === "approvals") return "Review and approve";
  if (n.id.startsWith("merge:")) return "Open the change";
  if (n.id.startsWith("plan:")) return "Open the change";
  if (n.id === "setup:requirements") return "Write a change";
  if (n.id === "setup:runner") return "Set up the runner";
  if (n.id === "setup:build") return "Open a change";
  if (n.id === "setup:verification") return "See how";
  if (n.id === "lint") return "Show them";
  if (n.id === "stale") return "Show them";
  if (n.id === "next-feature") return "Describe a feature";
  return "Go";
}

// A copyable prompt the user can paste into their coding agent. Used wherever the next
// action is the agent's, not the person's.
export function AgentPrompt({ label, text }: { label: string; text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="gd-prompt">
      <div className="gd-prompt-head">
        <span>{label}</span>
        <button className="ws-btn sm" onClick={() => { navigator.clipboard?.writeText(text).then(() => { setCopied(true); setTimeout(() => setCopied(false), 1500); }); }}>{copied ? "Copied" : "Copy"}</button>
      </div>
      <pre>{text}</pre>
    </div>
  );
}
