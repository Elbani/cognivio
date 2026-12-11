// Types and small helpers for the spec layer (requirements, changes, verification).
// Mirrors backend/app/specs/models.py and the dict shapes in workflow.py.

export type RequirementStatus = "active" | "proposed" | "removed";
export type Verdict = "satisfied" | "contradicted" | "unclear" | "uncovered";
export type ChangeStatus = "proposed" | "in_progress" | "merged" | "archived";

export type Requirement = {
  id: string;
  teamId: string;
  key: string;
  group: string;
  title: string;
  statement: string;
  criteria: string[];
  scenarios: { title: string; steps: string[] }[];
  kind: string;
  status: RequirementStatus;
  sourcePath: string;
  sourceFormat: string;
  citedPaths: string[];
  citedTests: string[];
  nonGoals: string[];
  tags: string[];
  changeName: string | null;
  lastVerdict: Verdict | null;
  lastVerifiedAt: string | null;
  verdictCounts: Record<string, number>;
  createdAt: string;
  updatedAt: string;
};

export type Evidence = {
  id: string;
  requirementKey: string;
  verdict: Verdict;
  criterion: string | null;
  evidence: string | null;
  files: string[];
  ref: { pr?: string; commit?: string; branch?: string };
  actor: string;
  keyName: string | null;
  at: string;
};

export type Task = {
  id: string;
  text: string;
  done: boolean;
  kind: "plan" | "corrective";
  requirementKeys: string[];
  claimedBy: string | null;
  claimedAt: string | null;
  completedAt: string | null;
  note: string | null;
};

export type Delta = {
  key: string;
  delta: "added" | "modified" | "removed" | "renamed";
  title: string | null;
  statement: string;
  criteria: string[];
  group: string | null;
  renamedFrom: string | null;
  nonGoals?: string[];
};

export type Change = {
  id: string;
  teamId: string;
  name: string;
  title: string;
  summary: string;
  status: ChangeStatus;
  sourcePath: string | null;
  sourceFormat: string | null;
  deltas: Delta[];
  tasks: Task[];
  design: string | null;
  nonGoals: string[];
  prRefs: string[];
  issueUrl: string | null;
  issueKey: string | null;
  approvals: { userId: string; email: string | null; at: string }[];
  /** User ids of the people who wrote or edited the text. */
  authors?: string[];
  commentCount: number;
  /** Set while an agent plans, builds or verifies this change (backend/app/specs/builds.py). */
  build?: {
    state: "queued" | "running" | "planned" | "review" | "failed";
    phase?: "plan" | "build" | "verify";
    attempt?: number;
    requestedAt?: string;
    claimedAt?: string | null;
    claimedBy?: string | null;
    finishedAt?: string | null;
    branch?: string | null;
    prUrl?: string | null;
    message?: string | null;
    /** The pull request was merged, and what still keeps the change open. */
    merged?: { url: string; at: string } | null;
    mergeNote?: string | null;
    plan?: { text: string; at: string; by?: string | null; questions: number } | null;
    tests?: { command: string; passed: boolean; output?: string | null } | null;
    verify?: {
      counts: Record<string, number>;
      error?: string;
      notChecked?: { key: string; criterion: string }[];
      untested?: { key: string; criterion: string }[];
    } | null;
  } | null;
  createdAt: string;
  updatedAt: string;
};

export type Comment = {
  id: string;
  changeName: string;
  requirementKey: string | null;
  body: string;
  author: string | null;
  actor: "human" | "agent";
  createdAt: string;
};

export type HistoryVersion = {
  id: string;
  reason: string | null;
  actor: string | null;
  supersededAt: string;
  snapshot: { title?: string; statement?: string; criteria?: string[]; citedPaths?: string[]; citedTests?: string[]; status?: string; group?: string };
  diff: string;
};

export type StaleReport = {
  staleAfterDays: number;
  neverVerified: { key: string; title: string | null; reason: string }[];
  aged: { key: string; title: string | null; reason: string; lastVerifiedAt: string }[];
  citedFileChanged: { key: string; title: string | null; reason: string; files: string[]; repo: string }[];
  reposChecked: number;
  total: number;
};

export type GitLabLink = { projectPath: string; baseUrl: string | null; statusName: string; webhookUrl: string; updatedAt: string | null };

export type Question = {
  id: string;
  changeName: string | null;
  requirementKey: string | null;
  question: string;
  options: string[];
  answer: string | null;
  status: "open" | "answered" | "dismissed";
  askedBy: string | null;
  answeredBy: string | null;
  createdAt: string;
  answeredAt: string | null;
};

export type Reconciliation = {
  id: string;
  requirementKey: string;
  requirementTitle: string | null;
  criterion: string | null;
  evidence: string | null;
  files: string[];
  ref: { pr?: string; commit?: string; branch?: string };
  status: "open" | "code_right" | "spec_right" | "dismissed";
  decision: string | null;
  note: string | null;
  resultChangeName: string | null;
  resultTaskId: string | null;
  raisedBy: string | null;
  resolvedBy: string | null;
  createdAt: string;
  resolvedAt: string | null;
};

export type Coverage = {
  requirementCount: number;
  byStatus: Record<string, number>;
  byVerdict: Record<string, number>;
  verifiedCount: number;
  withCitedFiles: number;
  byGroup: { group: string; total: number; verified: number; contradicted: number }[];
  changes: Record<string, number>;
};

export type LintFinding = { key: string; code: string; severity: "error" | "warn" | "info"; message: string; suggestion: string };
export type Lint = { findings: LintFinding[]; counts: Record<string, number>; requirementCount: number };

export type SpecReport = {
  days: number;
  prs: { pr: string; verdicts: Record<string, number>; requirements: number; lastAt: string }[];
  verdictsByActor: Record<string, number>;
  reconciliations: Record<string, number>;
  flagAcceptRate: number | null;
  flagAcceptNote: string;
  requirementsChanged: { key: string; title: string | null; status: string; updatedAt: string; changeName: string | null }[];
  neverVerified: { key: string; title: string | null; citedPaths: string[] }[];
  currentlyContradicted: { key: string; title: string | null; lastVerifiedAt: string | null }[];
  changesMerged: { name: string; title: string | null; updatedAt: string; prRefs: string[] }[];
  open: { questions: number; reconciliations: number; tasks: number };
  stale: StaleReport;
};

export type ImportResult = {
  created: number;
  updated: number;
  removed: number;
  changes: number;
  skipped: string[];
  formats: string[];
  requirementCount: number;
  filesImported?: number;
  note?: string;
};

export type GitHubLinkRow = { installationId: number; repoFullName: string; flagCap: number; autoVerify: boolean; checkName: string };

export type GitHubLink = {
  appConfigured: boolean;
  appSlug: string | null;
  installUrl?: string;
  linked: boolean;
  links: GitHubLinkRow[];
  installationId?: number;
  repoFullName?: string;
  flagCap?: number;
  autoVerify?: boolean;
  checkName?: string;
};

export type LlmConfig = { configured: boolean; provider: string; model: string; keyHint?: string };
export type TrackerConfig = { configured: boolean; webhookUrl: string | null; hasSecret: boolean };

export const VERDICT_COLOR: Record<Verdict, string> = {
  satisfied: "#047857",
  contradicted: "#b91c1c",
  unclear: "#b45309",
  uncovered: "#6b7280",
};

export const VERDICT_BG: Record<Verdict, string> = {
  satisfied: "rgba(16,185,129,.12)",
  contradicted: "rgba(239,68,68,.12)",
  unclear: "rgba(245,158,11,.16)",
  uncovered: "rgba(107,114,128,.14)",
};

export const CHANGE_STATUS_LABEL: Record<ChangeStatus, string> = {
  proposed: "Proposed",
  in_progress: "In progress",
  merged: "Merged",
  archived: "Archived",
};

export const DELTA_LABEL: Record<Delta["delta"], string> = {
  added: "added",
  modified: "modified",
  removed: "removed",
  renamed: "renamed",
};

export function verdictLabel(v: Verdict | null): string {
  return v ?? "not verified";
}

export function prUrl(ref: string | undefined): string | null {
  if (!ref) return null;
  if (ref.startsWith("http")) return ref;
  const m = ref.match(/^([\w.-]+\/[\w.-]+)#(\d+)$/);
  return m ? `https://github.com/${m[1]}/pull/${m[2]}` : null;
}

export type DraftRequirement = {
  group: string;
  title: string;
  statement: string;
  criteria: string[];
  files: string[];
  delta: "added" | "modified";
  key: string | null;
};

export type Draft = {
  title: string;
  summary: string;
  design: string | null;
  requirements: DraftRequirement[];
  tasks: string[];
  questions: { question: string; options: string[] }[];
  sourceFiles?: string[];
};

export type DraftResponse = {
  draft: Draft | null;
  agentPrompt?: string;
  note?: string;
  applied: { change: Change; questions: number } | null;
};

// --- Guide: what to do next, computed server-side from team state ---
export type GuideTarget = { view: string; tab?: string; change?: string; req?: string; filter?: string; action?: string };
export type GuideItem = { id: string; title: string; why: string; count: number; target: GuideTarget };
export type GuideSetupStep = { id: string; title: string; done: boolean; detail: string; target: GuideTarget };
export type Guide = { stage: "empty" | "setup" | "running"; setup: GuideSetupStep[]; setupDone: number; next: GuideItem[] };


// Who may do what (backend/app/specs/gate.py). `can` is the caller's own rights in a project.
// Whether a runner is connected to the project (backend/app/specs/builds.py runner_status).
export type RunnerStatus = { repoConnected?: boolean; everSeen: boolean; connected: boolean; seenAt: string | null; keyName: string | null; noPush: boolean; tests: boolean };

export type SpecRole = "reader" | "product" | "developer" | "lead";
export type SpecCan = { write_spec: boolean; decide_spec: boolean; build: boolean; work: boolean; decide_code: boolean; plan: boolean; discuss: boolean };
export type SpecMe = { specRole: SpecRole; label: string; can: SpecCan };
export const NO_SPEC_RIGHTS: SpecCan = { write_spec: false, decide_spec: false, build: false, work: false, decide_code: false, plan: false, discuss: false };
export const SPEC_ROLE_LABEL: Record<SpecRole, string> = { reader: "Reader", product: "Product owner", developer: "Developer", lead: "Lead" };
// One line per role, shown to the person who has it and to the admin choosing it.
export const SPEC_ROLE_DOES: Record<SpecRole, string> = {
  reader: "Can read the spec, the plans and the verdicts. Cannot change anything.",
  product: "Writes and edits requirements and changes, asks for a plan, answers questions, and decides when the spec must follow the code. Cannot start a build, work on tasks or merge.",
  developer: "Approves a plan and starts the build, works on tasks, merges a change, and decides when the code must follow the spec. Cannot write or edit requirements.",
  lead: "Can do everything a product owner and a developer can.",
};
