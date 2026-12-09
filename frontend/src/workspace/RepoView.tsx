import { useEffect, useState } from "react";
import { apiRequest } from "../lib/api";
import { timeAgo } from "./shared";

type RepoStatus = {
  connected: boolean;
  provider?: "github" | "gitlab";
  projectPath?: string;
  baseUrl?: string | null;
  defaultBranch?: string | null;
  connectedAt?: string;
  driftSyncedAt?: string | null;
  driftSyncError?: string | null;
  reviewSyncedAt?: string | null;
  reviewSyncError?: string | null;
};
type ReviewState = "new" | "captured" | "dismissed";
type ReviewComment = {
  id: string;
  state: ReviewState;
  path: string | null;
  line: number | null;
  body: string;
  author: string | null;
  url: string | null;
  prNumber: number;
  prTitle: string;
  prUrl: string | null;
  mergedAt: string | null;
  replies: { author: string | null; body: string }[];
  memoryId: string | null;
  memoryTitle?: string | null;
  settledBy?: { kind: "agent" | "human"; keyName?: string } | null;
};
type ReviewList = { comments: ReviewComment[]; counts: Record<ReviewState, number> };
type Coverage = {
  fileCount: number;
  documentedCount: number;
  byDir: { dir: string; total: number; documented: number }[];
  undocumentedSample: string[];
  provider: string;
  projectPath: string;
  defaultBranch: string | null;
  drifted: { id: string; title: string; changedFiles: { file: string; url: string; changedAt: string }[] }[];
};

export function RepoView({ token, teamId, canManage, canEdit, onOpen, reviewOn, onReviewOn, onGuide }: {
  token: string;
  teamId: string;
  canManage: boolean;
  canEdit: boolean;
  /** Whether this project lets Cognivio read review comments, and how to change that. */
  reviewOn: boolean;
  onReviewOn: (on: boolean) => Promise<void>;
  onGuide: () => void;
  onOpen: (id: string) => void;
}) {
  const [status, setStatus] = useState<RepoStatus | null>(null);
  const [cov, setCov] = useState<Coverage | null>(null);
  const [covLoading, setCovLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);

  // Compare the docs with the repo now, instead of waiting for the background check.
  async function checkDocs() {
    setSyncing(true); setError("");
    try {
      await apiRequest(`/api/teams/${teamId}/repo/drift-sync`, { method: "POST", token });
      setStatus(await apiRequest<RepoStatus>(`/api/teams/${teamId}/repo`, { token }));
      await loadCoverage();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not check the docs");
    } finally {
      setSyncing(false);
    }
  }
  const [error, setError] = useState("");

  // Review comments from merged pull requests, waiting to become lessons.
  const [reviewState, setReviewState] = useState<ReviewState>("new");
  const [review, setReview] = useState<ReviewList | null>(null);
  const [reviewBusy, setReviewBusy] = useState("");
  const [reviewError, setReviewError] = useState("");

  async function loadReview(state: ReviewState = reviewState) {
    try {
      setReview(await apiRequest<ReviewList>(`/api/teams/${teamId}/review-comments?state=${state}`, { token }));
    } catch (e) { setReviewError(e instanceof Error ? e.message : "Could not load review comments"); }
  }

  async function syncReview() {
    setReviewBusy("sync"); setReviewError("");
    try {
      await apiRequest(`/api/teams/${teamId}/repo/review-sync`, { method: "POST", token });
      await loadReview();
    } catch (e) { setReviewError(e instanceof Error ? e.message : "Could not read pull requests"); }
    finally {
      setStatus(await apiRequest<RepoStatus>(`/api/teams/${teamId}/repo`, { token }).catch(() => status));
      setReviewBusy("");
    }
  }

  async function settle(c: ReviewComment, outcome: "captured" | "dismissed", memoryId?: string) {
    await apiRequest(`/api/teams/${teamId}/review-comments/${c.id}/settle`, { method: "POST", token, body: { outcome, memoryId } });
  }

  async function dismiss(c: ReviewComment) {
    setReviewBusy(c.id); setReviewError("");
    try { await settle(c, "dismissed"); await loadReview(); }
    catch (e) { setReviewError(e instanceof Error ? e.message : "Could not dismiss"); }
    finally { setReviewBusy(""); }
  }

  // Start a lesson from the comment and open it, so the person can turn the remark
  // into a rule in their own words.
  async function writeLesson(c: ReviewComment) {
    setReviewBusy(c.id); setReviewError("");
    try {
      const firstLine = c.body.split("\n")[0].replace(/[`*_#>]/g, "").trim();
      const where = c.path ? ` on \`${c.path}\`` : "";
      const link = c.url ? `[pull request #${c.prNumber}](${c.url})` : `pull request #${c.prNumber}`;
      const doc = await apiRequest<{ id: string }>(`/api/teams/${teamId}/memories`, {
        method: "POST", token,
        body: {
          title: `Lesson: ${firstLine.slice(0, 70)}`,
          type: "lesson",
          content: `${c.body}\n\nRaised in review${where}, ${link}.`,
          tags: ["review"],
        },
      });
      await settle(c, "captured", doc.id);
      onOpen(doc.id);
    } catch (e) { setReviewError(e instanceof Error ? e.message : "Could not create the lesson"); }
    finally { setReviewBusy(""); }
  }

  // connect form
  const [provider, setProvider] = useState<"github" | "gitlab">("gitlab");
  const [projectPath, setProjectPath] = useState("");
  const [tokenInput, setTokenInput] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setCov(null); setError("");
    apiRequest<RepoStatus>(`/api/teams/${teamId}/repo`, { token })
      .then(setStatus)
      .catch(() => setStatus({ connected: false }));
  }, [teamId, token]);

  async function loadCoverage() {
    setCovLoading(true); setError("");
    try {
      setCov(await apiRequest<Coverage>(`/api/teams/${teamId}/repo/coverage`, { token }));
    } catch (e) { setError(e instanceof Error ? e.message : "Could not load coverage"); }
    finally { setCovLoading(false); }
  }

  useEffect(() => { if (status?.connected) loadCoverage(); /* eslint-disable-next-line */ }, [status?.connected, teamId]);
  useEffect(() => { setReview(null); if (status?.connected && reviewOn) loadReview(reviewState); /* eslint-disable-next-line */ }, [status?.connected, teamId, reviewState, reviewOn]);

  async function setReviewOn(on: boolean) {
    setReviewBusy("switch"); setReviewError("");
    try { await onReviewOn(on); }
    catch (e) { setReviewError(e instanceof Error ? e.message : "Could not save"); }
    finally { setReviewBusy(""); }
  }

  async function connect() {
    setBusy(true); setError("");
    try {
      const body: Record<string, unknown> = { provider, projectPath: projectPath.trim(), token: tokenInput.trim() };
      if (baseUrl.trim()) body.baseUrl = baseUrl.trim();
      const s = await apiRequest<RepoStatus>(`/api/teams/${teamId}/repo`, { method: "PUT", token, body });
      setTokenInput(""); setStatus(s);
    } catch (e) { setError(e instanceof Error ? e.message : "Could not connect"); }
    finally { setBusy(false); }
  }

  async function disconnect() {
    if (!confirm("Disconnect this repo? The stored token is deleted.")) return;
    await apiRequest(`/api/teams/${teamId}/repo`, { method: "DELETE", token }).catch(() => undefined);
    setStatus({ connected: false }); setCov(null);
  }

  if (status === null) return <div className="ws-empty-sm">Loading…</div>;

  if (!status.connected) {
    return (
      <div className="ws-grid" style={{ gap: 18, maxWidth: 560 }}>
        <p style={{ color: "var(--text-secondary)", fontSize: 14, marginTop: 0 }}>
          Connect this project's Git repo (read-only) to see <b>which parts of the codebase have no docs</b> and detect
          docs whose referenced code changed, server-side, so it works for Remote MCP too.
        </p>
        {!canManage ? (
          <div className="ws-empty-sm">Only org owners/admins can connect a repo.</div>
        ) : (
          <div className="ws-card" style={{ display: "grid", gap: 10 }}>
            <label className="repo-field"><span>Provider</span>
              <select className="ws-select" value={provider} onChange={(e) => setProvider(e.target.value as "github" | "gitlab")}>
                <option value="gitlab">GitLab</option>
                <option value="github">GitHub</option>
              </select>
            </label>
            <label className="repo-field"><span>Project path</span>
              <input className="ws-input" placeholder={provider === "github" ? "owner/repo" : "group/project"} value={projectPath} onChange={(e) => setProjectPath(e.target.value)} />
            </label>
            <label className="repo-field"><span>Access token</span>
              <input className="ws-input" type="password" placeholder="read-only PAT" value={tokenInput} onChange={(e) => setTokenInput(e.target.value)} />
            </label>
            <label className="repo-field"><span>Base URL <em>(self-hosted only)</em></span>
              <input className="ws-input" placeholder={provider === "github" ? "https://api.github.com" : "https://gitlab.com"} value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} />
            </label>
            {error && <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>}
            <div><button className="ws-btn primary" disabled={busy || !projectPath.trim() || !tokenInput.trim()} onClick={connect}>{busy ? "Connecting…" : "Connect repo"}</button></div>
            <p className="connect-note">A <b>read-only</b> token is enough, but it must allow the REST API: <b>GitLab</b> needs <code>read_api</code> (not <code>read_repository</code>, which is Git-clone only); <b>GitHub</b> needs <code>repo</code> (classic) or <code>Contents: read</code> + <code>Metadata: read</code> (fine-grained), plus <code>Pull requests: read</code> if you want lessons from code review. It's stored to call the API and never shown again.</p>
          </div>
        )}
      </div>
    );
  }

  const pct = cov && cov.fileCount ? Math.round((cov.documentedCount / cov.fileCount) * 100) : 0;

  return (
    <div className="ws-grid" style={{ gap: 22 }}>
      <div className="ws-card agents-connect">
        <div className="ac-left">
          <strong>{status.provider} · {status.projectPath}</strong>
          <span>branch <code>{status.defaultBranch}</code>{status.connectedAt ? ` · connected ${timeAgo(status.connectedAt)}` : ""}</span>
          <span>
            {status.driftSyncError ? `Last doc check failed: ${status.driftSyncError}`
              : status.driftSyncedAt ? `Docs checked against the repo ${timeAgo(status.driftSyncedAt)}. This runs by itself.`
              : "Docs have not been checked against the repo yet."}
          </span>
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          <button className="ws-btn sm" disabled={covLoading} onClick={loadCoverage}>{covLoading ? "Scanning…" : "Refresh"}</button>
          <button className="ws-btn sm" disabled={syncing} onClick={checkDocs} title="Compare every doc's cited files with the repo now">{syncing ? "Checking…" : "Check docs now"}</button>
          {canManage && <button className="ws-btn sm danger" onClick={disconnect}>Disconnect</button>}
        </div>
      </div>

      <p style={{ color: "var(--text-secondary)", fontSize: 14, margin: 0 }}>
        This compares your repo against your docs. A file counts as <b>covered</b> when a doc cites its exact path
        (e.g. <code>backend/app/main.py</code>), so this surfaces code agents work in that nobody has written up.
        <b> Drifted docs</b> reference a file whose latest commit is newer than the doc's last <b>Verify</b>, a sign the
        doc may be out of date. Cognivio marks those docs as needing review by itself, and asks the next agent that works on that code to check them. Low coverage is normal: treat the per-directory breakdown as a map of where a doc would
        help most, not a score to max out.
      </p>


      <div className="ws-card" data-tour="review-lessons">
        <div className="rv-head">
          <div>
            <h3 className="ws-sec-title" style={{ margin: 0 }}>Lessons from code review</h3>
            <p className="agents-note" style={{ margin: "4px 0 0" }}>
              What reviewers wrote on merged pull requests. The next agent that works in this project turns each
              comment that states a rule into a lesson and dismisses the rest. You can do the same here.{" "}
              <button className="ws-linklike" style={{ fontSize: "inherit" }} onClick={onGuide}>How it works</button>
            </p>
          </div>
          {reviewOn ? (
            <button className="ws-btn sm" disabled={reviewBusy === "sync"} onClick={syncReview}>{reviewBusy === "sync" ? "Reading…" : "Read pull requests now"}</button>
          ) : canManage ? (
            <button className="ws-btn sm primary" disabled={reviewBusy === "switch"} onClick={() => setReviewOn(true)}>Turn on</button>
          ) : null}
        </div>
        {!reviewOn && (
          <div className="rv-meta" data-review="off">
            Off. Cognivio does not read this repo's pull request discussions until a project admin turns this on.
            When it is on, the comment text and the reviewer's user name are stored here.
            {reviewError && <span style={{ color: "#b91c1c" }}> {reviewError}</span>}
          </div>
        )}
        {reviewOn && <>
        <div className="rv-meta">
          {status.reviewSyncError ? <span style={{ color: "#b91c1c" }}>Could not read pull requests: {status.reviewSyncError}</span>
            : status.reviewSyncedAt ? `Pull requests read ${timeAgo(status.reviewSyncedAt)}. This runs by itself.`
            : "Pull requests have not been read yet."}
        </div>
        <div className="settings-segment rv-tabs" role="tablist">
          {(["new", "captured", "dismissed"] as ReviewState[]).map((s) => (
            <button key={s} role="tab" aria-selected={reviewState === s} className={reviewState === s ? "active" : ""} onClick={() => setReviewState(s)}>
              {s === "new" ? "Waiting" : s === "captured" ? "Turned into lessons" : "Dismissed"}{review ? ` (${review.counts[s]})` : ""}
            </button>
          ))}
        </div>
        {reviewError && <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{reviewError}</div>}
        {review && review.comments.length === 0 && (
          <div className="ws-empty-sm">
            {reviewState === "new" ? "Nothing is waiting. New comments appear here after a pull request is merged." : "Nothing here yet."}
          </div>
        )}
        {review?.comments.map((c) => (
          <div className="rv-row" key={c.id}>
            <div className="rv-where">
              {c.path && <code>{c.path}{c.line ? `:${c.line}` : ""}</code>}
              <span>
                {c.author ? `${c.author} on ` : ""}
                {c.prUrl ? <a href={c.url || c.prUrl} target="_blank" rel="noreferrer">#{c.prNumber} {c.prTitle}</a> : `#${c.prNumber} ${c.prTitle}`}
                {c.mergedAt ? ` · merged ${timeAgo(c.mergedAt)}` : ""}
              </span>
            </div>
            <div className="rv-body">{c.body}</div>
            {c.replies.length > 0 && (
              <div className="rv-replies">
                {c.replies.map((r, i) => <div key={i}><b>{r.author || "reply"}</b> {r.body}</div>)}
              </div>
            )}
            <div className="rv-actions">
              {c.state === "captured" && c.memoryId && (
                <button className="ws-btn sm" onClick={() => onOpen(c.memoryId!)}>Open "{c.memoryTitle || "the lesson"}"</button>
              )}
              {c.state !== "new" && c.settledBy && (
                <span className="rv-by">{c.state === "captured" ? "Captured" : "Dismissed"} by {c.settledBy.kind === "agent" ? `agent ${c.settledBy.keyName || ""}` : "a person"}</span>
              )}
              {canEdit && c.state !== "captured" && (
                <button className="ws-btn sm primary" disabled={reviewBusy === c.id} onClick={() => writeLesson(c)}>Write a lesson</button>
              )}
              {canEdit && c.state === "new" && (
                <button className="ws-btn sm" disabled={reviewBusy === c.id} onClick={() => dismiss(c)}>Dismiss</button>
              )}
            </div>
          </div>
        ))}
        {canManage && (
          <div className="rv-meta" style={{ marginBottom: 0 }}>
            <button className="ws-linklike" style={{ fontSize: 12.5 }} disabled={reviewBusy === "switch"} onClick={() => setReviewOn(false)}>Turn off</button>
            {" "}Cognivio stops reading pull requests. What is already here stays.
          </div>
        )}
        </>}
      </div>

      {error && <div className="ws-empty-sm" style={{ color: "#b91c1c" }}>{error}</div>}
      {covLoading && !cov && <div className="ws-empty-sm">Scanning the repo…</div>}

      {cov && (
        <>
          <div className="ws-grid ws-stats">
            <div className="ws-card ws-stat" title="Total files on the default branch of the connected repo.">
              <div className="n">{cov.fileCount}</div><div className="l">files in repo</div>
            </div>
            <div className="ws-card ws-stat" title="Files mentioned by their exact path in at least one doc. This is the coverage signal.">
              <div className="n">{cov.documentedCount}</div><div className="l">files cited by a doc</div><div className="sub">{pct}% of files covered</div>
            </div>
            <div className="ws-card ws-stat" title="Docs that cite a file whose latest commit is newer than the doc's last Verify, likely out of date.">
              <div className="n" style={{ color: cov.drifted.length ? "#b45309" : undefined }}>{cov.drifted.length}</div><div className="l">drifted docs</div><div className="sub">cited code changed after verify</div>
            </div>
          </div>

          <div className="ws-grid ws-cols2">
            <div className="ws-card">
              <h3 className="ws-sec-title">Coverage by directory</h3>
              <p className="agents-note" style={{ marginTop: 0 }}>Least-documented first: areas agents work in but nobody has written up.</p>
              <div className="ws-typebars">
                {cov.byDir.slice(0, 12).map((d) => (
                  <div className="ws-typebar" key={d.dir}>
                    <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{d.dir}</span>
                    <span className="track"><span className="fill" style={{ width: `${(d.documented / d.total) * 100}%`, background: d.documented === 0 ? "#b45309" : "var(--accent)" }} /></span>
                    <span style={{ textAlign: "right", color: "var(--text-secondary)" }}>{d.documented}/{d.total}</span>
                  </div>
                ))}
              </div>
            </div>

            <div className="ws-card">
              <h3 className="ws-sec-title">Drifted docs</h3>
              {cov.drifted.length === 0 ? (
                <div className="ws-empty-sm">No drift: every cited file is older than its doc's last verify. ✓</div>
              ) : (
                cov.drifted.map((d) => (
                  <div className="ws-attn-row" key={d.id} onClick={() => onOpen(d.id)}>
                    <span className="t">{d.title}</span>
                    <span className="meta" style={{ color: "var(--text-muted)" }}>{d.changedFiles.length} file{d.changedFiles.length > 1 ? "s" : ""} changed</span>
                  </div>
                ))
              )}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
