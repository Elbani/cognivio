import { useEffect, useState } from "react";
import { apiRequest } from "../lib/api";
import type { AuditEntry } from "../lib/api";
import { Change, Guide, GuideTarget, SpecCan } from "../lib/specs";
import { DecideTab, HistoryTab, ReportTab } from "./specs/sections";
import { NextStep, SetupChecklist } from "./Guide";
import { Segments, Section } from "./ui";
import { ACTION_LABEL, timeAgo } from "./shared";

export type ReviewTab = "inbox" | "verdicts" | "report";
export const REVIEW_TABS: { id: ReviewTab; label: string }[] = [
  { id: "inbox", label: "Needs you" },
  { id: "verdicts", label: "Verdicts" },
  { id: "report", label: "Report" }
];

// Review is everything downstream of a verdict, in one place. It absorbed the old Home
// dashboard and the old Insights section: what needs a person, what has been proven, and
// whether the loop is working are three views of the same subject, not three destinations.
export function ReviewView({ token, teamId, can, requiredApprovals, blockSelfApproval, guide, activity, tab, onTab, onGoTarget, onOpenRequirement, onOpenChange }: {
  token: string;
  teamId: string;
  can: SpecCan;
  requiredApprovals: number;
  blockSelfApproval: boolean;
  guide: Guide | null;
  activity: AuditEntry[];
  tab: ReviewTab;
  onTab: (t: ReviewTab) => void;
  onGoTarget: (t: GuideTarget) => void;
  onOpenRequirement: (key: string) => void;
  onOpenChange: (name: string) => void;
}) {
  // With the rule on, approvals by the writers of a change do not count.
  const count = (c: Change) => (c.approvals ?? []).filter((a) => !blockSelfApproval || !(c.authors ?? []).includes(a.userId)).length;
  const [awaiting, setAwaiting] = useState<Change[]>([]);
  const [attention, setAttention] = useState<{ recons: number; questions: number } | null>(null);

  useEffect(() => {
    apiRequest<{ changes: Change[] }>(`/api/teams/${teamId}/changes`, { token })
      .then((p) => setAwaiting(p.changes.filter((c) => (c.status === "proposed" || c.status === "in_progress") && count(c) < requiredApprovals)))
      .catch(() => setAwaiting([]));
    Promise.all([
      apiRequest<{ reconciliations: unknown[] }>(`/api/teams/${teamId}/reconciliations?status=open`, { token }).then((p) => p.reconciliations.length).catch(() => 0),
      apiRequest<{ questions: unknown[] }>(`/api/teams/${teamId}/questions?status=open`, { token }).then((p) => p.questions.length).catch(() => 0)
    ]).then(([recons, questions]) => setAttention({ recons, questions }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [teamId, token, requiredApprovals, blockSelfApproval]);

  const needsMe = (attention ? attention.recons + attention.questions : 0) + (requiredApprovals > 0 ? awaiting.length : 0);
  const tabs = REVIEW_TABS.map((t) => (t.id === "inbox" ? { ...t, count: needsMe } : t));

  return (
    <>
      <Segments items={tabs} value={tab} onChange={onTab} />

      {tab === "inbox" && (
        <div className="ws-grid">
          {guide && <NextStep guide={guide} onGo={onGoTarget} />}
          {guide && guide.setupDone < guide.setup.length && <SetupChecklist guide={guide} onGo={onGoTarget} compact />}

          {requiredApprovals > 0 && awaiting.length > 0 && (
            <Section title="Awaiting approval" hint={`${awaiting.length} change${awaiting.length === 1 ? "" : "s"}, ${requiredApprovals} approval${requiredApprovals === 1 ? "" : "s"} required each.`}>
              {awaiting.map((c) => (
                <div className="ws-attn-row" key={c.id} onClick={() => onOpenChange(c.name)}>
                  <span className="t">{c.title} <span className="spec-sub">{c.deltas.length} delta{c.deltas.length === 1 ? "" : "s"}</span></span>
                  <span className="meta">{count(c)}/{requiredApprovals} · updated {timeAgo(c.updatedAt)}</span>
                </div>
              ))}
            </Section>
          )}

          <DecideTab token={token} teamId={teamId} can={can} onOpenRequirement={onOpenRequirement} onOpenChange={onOpenChange} />
        </div>
      )}

      {tab === "verdicts" && (
        <div className="ws-grid">
          <HistoryTab token={token} teamId={teamId} onOpenRequirement={onOpenRequirement} />
          <details className="ws-fold">
            <summary>Recent activity <span className="spec-sub">({activity.length})</span></summary>
            <div className="ws-fold-body">
              {activity.length === 0 ? <div className="ws-empty-sm">Nothing yet.</div> : activity.slice(0, 20).map((a) => (
                <div className="ws-feed-item" key={a.id}>
                  <span className="dot" />
                  <span className="who">{a.keyName ?? a.actor}</span>
                  <span className="act">
                    {ACTION_LABEL[a.action] ?? a.action}
                    {a.requirementKey && <> <button className="ws-linklike" onClick={() => onOpenRequirement(a.requirementKey!)}><code>{a.requirementKey}</code></button></>}
                    {a.changeName && <> <button className="ws-linklike" onClick={() => onOpenChange(a.changeName!)}>{a.changeName}</button></>}
                  </span>
                  <span className="when">{timeAgo(a.at)}</span>
                </div>
              ))}
            </div>
          </details>
        </div>
      )}

      {tab === "report" && <ReportTab token={token} teamId={teamId} onOpenRequirement={onOpenRequirement} onOpenChange={onOpenChange} />}
    </>
  );
}
