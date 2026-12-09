import type { MemoryType } from "../lib/api";

export const TYPE_COLOR: Record<MemoryType, string> = {
  map: "#8b5cf6",
  architecture: "#0ea5e9",
  playbook: "#10b981",
  incident: "#ef4444",
  decision: "#f59e0b",
  lesson: "#ec4899",
  note: "#9ca3af"
};

export const TYPE_GLYPH: Record<MemoryType, string> = {
  map: "◆",
  architecture: "▤",
  playbook: "▶",
  incident: "▲",
  decision: "◇",
  lesson: "✦",
  note: "•"
};

const DAY = 86400000;
export const STALE_DAYS = 180;

// API timestamps are UTC but are often serialized without a timezone marker.
// A marker-less ISO string is parsed as LOCAL time by browsers, which skews every
// "X ago" by the viewer's UTC offset, so treat a marker-less string as UTC.
function parseTs(iso: string): number {
  const hasTz = /([zZ]|[+-]\d\d:?\d\d)$/.test(iso);
  return new Date(hasTz ? iso : iso + "Z").getTime();
}

export function daysSince(iso: string | null | undefined): number | null {
  if (!iso) return null;
  return Math.floor((Date.now() - parseTs(iso)) / DAY);
}

// What the server decided about a doc (backend/app/core/freshness.py).
export type ChangedFile = { file: string; url?: string; changedAt: string };
export type ServerFreshness = {
  state: "needs_review" | "current" | "aging";
  stale: boolean;
  reason: "code_changed" | "age" | null;
  changedFiles: ChangedFile[];
  evidence: "code" | "age";
};
type FreshDoc = { lastVerifiedAt?: string | null; freshness?: ServerFreshness | null };

function verifiedLabel(days: number | null): string {
  if (days === null) return "never verified";
  if (days <= 0) return "verified today";
  if (days === 1) return "verified yesterday";
  if (days < 30) return `verified ${days}d ago`;
  if (days < 365) return `verified ${Math.floor(days / 30)}mo ago`;
  return `verified ${Math.floor(days / 365)}y ago`;
}

// Whether a doc needs attention, and why. The server decides: a doc needs review when
// code it cites changed, is current while that code is unchanged, and only falls back
// to age when there is no code to compare with. Without a server verdict (older API),
// the age rule is applied here.
export function freshness(doc: FreshDoc): {
  label: string;
  stale: boolean;
  days: number | null;
  state: ServerFreshness["state"];
  changedFiles: ChangedFile[];
  /** True when the verdict comes from comparing cited files with the repo. */
  byCode: boolean;
} {
  const days = daysSince(doc.lastVerifiedAt);
  const f = doc.freshness;
  if (!f) {
    const stale = days === null || days > STALE_DAYS;
    return { label: verifiedLabel(days), stale, days, state: stale ? "aging" : "current", changedFiles: [], byCode: false };
  }
  if (f.state === "needs_review") {
    const n = f.changedFiles.length;
    return { label: n ? `${n} cited file${n === 1 ? "" : "s"} changed` : "needs review", stale: true, days, state: f.state, changedFiles: f.changedFiles, byCode: true };
  }
  if (f.state === "current" && f.evidence === "code") {
    return { label: "cited code unchanged", stale: false, days, state: f.state, changedFiles: [], byCode: true };
  }
  return { label: verifiedLabel(days), stale: f.stale, days, state: f.state, changedFiles: [], byCode: false };
}

export function timeAgo(iso: string): string {
  const s = Math.floor((Date.now() - parseTs(iso)) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export const ACTION_LABEL: Record<string, string> = {
  "spec.import": "imported specs",
  "spec.list": "listed requirements",
  "spec.relevant": "looked up requirements",
  "spec.read": "read a requirement",
  "spec.verify_plan": "planned a verification",
  "spec.verify": "recorded verdicts",
  "spec.propose": "proposed a change",
  "spec.analyze": "analyzed a change",
  "spec.ask": "asked questions",
  "spec.task.claim": "claimed a task",
  "spec.task.complete": "completed a task",
  "spec.task.release": "released a task",
  "spec.task.reopen": "reopened a task",
  "build.claim": "started building a change",
  "build.report": "finished a build",
  "review.list": "read review comments",
  "review.settle": "settled a review comment",
  "context.pack": "primed context",
  "map.read": "read the map",
  "memory.search": "searched memories",
  "memory.read": "read a memory",
  "memory.create": "wrote a memory",
  "memory.update": "updated a memory",
  "memory.delete": "deleted a memory",
  "memory.feedback": "rated a memory"
};
