import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { apiRequest, User } from "../lib/api";

// Guidance: one system for every hint in the app.
//
// Three rules hold everywhere. A hint is never modal and never blocks a click. Every hint has
// an id and a "dismiss for good" control, and dismissals live on the account (not the browser)
// so they hold on every device. A hint only appears when it is useful, which for concept hints
// means the term is on screen and the person has not said they know it.

export type HintLevel = "unset" | "new" | "known";

type Ctx = {
  level: HintLevel;
  show: (id: string) => boolean;
  dismiss: (id: string) => void;
  setLevel: (level: HintLevel) => void;
  reset: () => void;
  dismissedCount: number;
};

const GuidanceCtx = createContext<Ctx>({
  level: "known", show: () => false, dismiss: () => undefined, setLevel: () => undefined, reset: () => undefined, dismissedCount: 0,
});

export const useGuidance = () => useContext(GuidanceCtx);

export function GuidanceProvider({ token, user, onUserUpdated, children }: {
  token: string; user: User | null; onUserUpdated: (u: User) => void; children: ReactNode;
}) {
  const [pending, setPending] = useState<string[]>([]);   // dismissed locally, request in flight
  const level = (user?.hintLevel ?? "unset") as HintLevel;
  const dismissed = useMemo(() => new Set([...(user?.dismissedHints ?? []), ...pending]), [user?.dismissedHints, pending]);

  const patch = useCallback(async (body: Record<string, unknown>) => {
    try {
      const u = await apiRequest<User>("/api/auth/me/guidance", { method: "PATCH", token, body });
      onUserUpdated(u);
    } catch { /* a hint that fails to save is not worth interrupting anyone for */ }
  }, [token, onUserUpdated]);

  const value = useMemo<Ctx>(() => ({
    level,
    // "known" keeps the computed next step and the empty states, and drops the teaching hints.
    // "unset" holds them back too: the level question is itself a card, and two teaching
    // cards stacked above the content is exactly the clutter this is meant to avoid.
    show: (id: string) => level === "new" && !dismissed.has(id),
    dismiss: (id: string) => { setPending((p) => [...p, id]); patch({ dismiss: id }); },
    setLevel: (l: HintLevel) => patch({ hintLevel: l }),
    reset: () => { setPending([]); patch({ reset: true }); },
    dismissedCount: dismissed.size,
  }), [level, dismissed, patch]);

  return <GuidanceCtx.Provider value={value}>{children}</GuidanceCtx.Provider>;
}

// --- The vocabulary ---
//
// One definition per term, used by the inline chips and by Help, so the two never drift.
// Written for someone who has never done spec-driven development.

export const TERMS: Record<string, { label: string; short: string; lesson?: string }> = {
  requirement: {
    label: "Requirement",
    short: "One thing the system must do, written so it can be checked: a statement plus acceptance criteria plus the files that implement it. It keeps a stable key, so its history and verdicts always stay attached to it.",
    lesson: "specify",
  },
  criterion: {
    label: "Acceptance criterion",
    short: "A testable statement under a requirement, usually WHEN something happens THEN an observable result. This is the unit an agent judges: one verdict per criterion.",
    lesson: "author",
  },
  change: {
    label: "Change",
    short: "A proposal that bundles edits to requirements with the tasks that build them. Nothing in it is live until it is merged, so the spec never moves without review.",
    lesson: "plan",
  },
  delta: {
    label: "Delta",
    short: "One requirement edit inside a change: added, modified, or removed. Merging the change turns its deltas into the live requirements.",
    lesson: "plan",
  },
  verdict: {
    label: "Verdict",
    short: "An agent's judgement of one acceptance criterion against a diff, with the evidence it found: satisfied, contradicted, or unclear. Recorded before the pull request opens.",
    lesson: "verify",
  },
  contradiction: {
    label: "Contradiction",
    short: "A verdict saying the code broke a criterion. It is a decision, not an error: a person rules that the code is right (the spec follows) or the spec is right (a fix task opens).",
    lesson: "decide",
  },
  uncovered: {
    label: "Uncovered",
    short: "A requirement that cites a file the pull request changed, but that nobody recorded a verdict for. It makes silence visible, so nothing can be assumed checked.",
    lesson: "verify",
  },
  stale: {
    label: "Stale",
    short: "A requirement never verified, verified longer ago than the team's threshold, or whose cited files changed after its last verdict. It is due for another check.",
  },
  prime: {
    label: "Priming",
    short: "The first call an agent makes on a task. It returns only the requirements that task touches, plus open fix tasks and non-goals, so the agent builds from the spec instead of guessing.",
    lesson: "build",
  },
  nonGoals: {
    label: "Non-goals",
    short: "What a requirement or change deliberately does not cover. Agents are told not to build these, which is the best defense against helpful scope creep.",
  },
  citedFiles: {
    label: "Cited files",
    short: "The repository paths that implement a requirement. They are how a pull request is matched to the requirements it touches. Agents fill them in as they verify.",
  },
  lint: {
    label: "Spec lint",
    short: "Deterministic checks on requirement text: missing criteria, vague words, no numbers, unresolved markers. It catches specs an agent could not verify, before anyone builds.",
    lesson: "author",
  },
  reconciliation: {
    label: "Reconciliation",
    short: "The record of how a contradiction was settled, kept with who decided and when, so the reason a rule changed survives the people who changed it.",
    lesson: "decide",
  },
  flagAcceptRate: {
    label: "Flag accept rate",
    short: "Contradictions a reviewer confirmed as real, over all contradictions raised. Below 60% the verifier is crying wolf, and relevance or criteria need work before adding features.",
  },
};

/** An inline term with a definition on click. Once "I know this" is pressed it renders as
 *  plain text everywhere, for good. */
export function Term({ id, children }: { id: keyof typeof TERMS | string; children?: ReactNode }) {
  const { show, dismiss } = useGuidance();
  const [open, setOpen] = useState(false);
  const t = TERMS[id];
  const text = children ?? t?.label ?? String(id);
  if (!t || !show(`term:${id}`)) return <>{text}</>;
  return (
    <span className="gt-wrap">
      <button className="gt" onClick={() => setOpen((o) => !o)} aria-expanded={open}>{text}</button>
      {open && (
        <span className="gt-pop" role="dialog">
          <b>{t.label}</b>
          <span>{t.short}</span>
          <span className="gt-acts">
            <button className="ws-linklike" onClick={() => { dismiss(`term:${id}`); setOpen(false); }}>I know this</button>
            <button className="ws-linklike" onClick={() => setOpen(false)}>Close</button>
          </span>
        </span>
      )}
    </span>
  );
}

/** A dismissible teaching card. One per screen at most, always inline, never over content. */
export function Coach({ id, title, children, action }: {
  id: string; title: string; children: ReactNode; action?: { label: string; onClick: () => void };
}) {
  const { show, dismiss } = useGuidance();
  if (!show(`coach:${id}`)) return null;
  return (
    <div className="gc">
      <div className="gc-body">
        <b>{title}</b>
        <p>{children}</p>
      </div>
      <div className="gc-acts">
        {action && <button className="ws-btn sm primary" onClick={action.onClick}>{action.label}</button>}
        <button className="ws-btn sm" onClick={() => dismiss(`coach:${id}`)}>Got it</button>
      </div>
    </div>
  );
}

/** "Why am I seeing this?" for anything the product computed from the team's own data. */
export function Why({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <span className="gt-wrap">
      <button className="gw" onClick={() => setOpen((o) => !o)}>Why this?</button>
      {open && <span className="gt-pop"><span>{children}</span><span className="gt-acts"><button className="ws-linklike" onClick={() => setOpen(false)}>Close</button></span></span>}
    </span>
  );
}

/** Asked once, on the first visit. One question, no wizard, changeable in Account. */
export function HintLevelPrompt({ onOpenLearn }: { onOpenLearn: () => void }) {
  const { level, setLevel } = useGuidance();
  if (level !== "unset") return null;
  return (
    <div className="gp">
      <div>
        <b>New to spec-driven development?</b>
        <p>Cognivio can explain its terms as you meet them. Either way you keep the next-step card, and you can change this in Account.</p>
      </div>
      <div className="gp-acts">
        <button className="ws-btn sm primary" onClick={() => { setLevel("new"); onOpenLearn(); }}>Yes, show me around</button>
        <button className="ws-btn sm" onClick={() => setLevel("new")}>Yes, but no tour</button>
        <button className="ws-btn sm" onClick={() => setLevel("known")}>I have done this before</button>
      </div>
    </div>
  );
}
