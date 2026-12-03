import { useEffect, useState } from "react";
import { apiRequest, Org, OrgProjects, ProjectSummary } from "../lib/api";
import { timeAgo } from "./shared";

// Every organization the user belongs to, with its projects as cards. This is the one
// place that shows what belongs to what, and where projects and organizations are
// created, renamed and deleted. A project is stored as a team.
export function ProjectsView({
  token, orgs, orgId, teamId, isPlatformAdmin, canAddOrg, refreshKey, showPlan, contactEmail,
  onOpen, onNewProject, onNewOrg, onRenameOrg, onRenameProject, onDeleteProject
}: {
  token: string;
  orgs: Org[];
  orgId: string | null;
  teamId: string | null;
  isPlatformAdmin: boolean;
  canAddOrg: boolean;
  /** Changes whenever a project or organization was created, renamed or deleted. */
  refreshKey: number;
  /** False on a self-hosted install, where plan names mean nothing to the user. */
  showPlan: boolean;
  /** Where to ask for the Teams plan. Null when the install has no contact address. */
  contactEmail: string | null;
  onOpen: (orgId: string, projectId: string) => void;
  onNewProject: (orgId: string) => void;
  onNewOrg: () => void;
  onRenameOrg: (org: Org) => void;
  onRenameProject: (orgId: string, project: ProjectSummary) => void;
  onDeleteProject: (orgId: string, project: ProjectSummary) => void;
}) {
  const [byOrg, setByOrg] = useState<Record<string, OrgProjects | "error">>({});

  useEffect(() => {
    let cancelled = false;
    orgs.forEach((o) => {
      apiRequest<OrgProjects>(`/api/orgs/${o.id}/projects`, { token })
        .then((p) => { if (!cancelled) setByOrg((cur) => ({ ...cur, [o.id]: p })); })
        .catch(() => { if (!cancelled) setByOrg((cur) => ({ ...cur, [o.id]: "error" })); });
    });
    return () => { cancelled = true; };
  }, [orgs, token, refreshKey]);

  return (
    <div className="pj">
      <p className="pj-lead">
        An <b>organization</b> holds people and projects. A <b>project</b> holds its own docs, Project Map, repo and agent activity.
      </p>

      {orgs.map((o) => {
        const data = byOrg[o.id];
        const loaded = data && data !== "error" ? data : null;
        const canManage = o.role === "owner" || o.role === "admin";
        const paid = o.plan === "enterprise";
        const canAdd = canManage && (isPlatformAdmin || paid || (loaded ? loaded.projects.length === 0 : false));
        return (
          <section className="pj-org" key={o.id} aria-label={o.name}>
            <header className="pj-orghead">
              <h2>{o.name}</h2>
              <span className="pj-orgmeta">
                {loaded && <>{loaded.projects.length} project{loaded.projects.length === 1 ? "" : "s"} · {loaded.memberCount} member{loaded.memberCount === 1 ? "" : "s"} · </>}
                {showPlan && <>{paid ? "Teams plan" : "Free plan"} · </>}you are {o.role}
              </span>
              {canManage && <button className="ws-btn sm" onClick={() => onRenameOrg(o)}>Rename</button>}
            </header>

            {data === "error" && <div className="ws-empty-sm">Could not load this organization's projects.</div>}
            {!data && <div className="ws-empty-sm" aria-busy="true">Loading projects…</div>}

            {loaded && (
              <div className="pj-grid">
                {loaded.projects.map((p) => {
                  const current = o.id === orgId && p.id === teamId;
                  return (
                    <div className={`pj-card${current ? " current" : ""}`} key={p.id}>
                      <button className="pj-open" onClick={() => onOpen(o.id, p.id)} aria-label={`Open ${p.name}`}>
                        <span className="pj-name">{p.name}{current && <span className="pj-here">You are here</span>}</span>
                        <span className="pj-line">
                          {p.docCount} doc{p.docCount === 1 ? "" : "s"}
                          {p.staleCount > 0 && <span className="fresh-stale"> · {p.staleCount} stale</span>}
                          {p.folderCount > 0 && <> · {p.folderCount} folder{p.folderCount === 1 ? "" : "s"}</>}
                        </span>
                        <span className="pj-line">{p.repoConnected ? "Repo connected" : "No repo connected"}</span>
                        <span className="pj-line">{p.lastAgentAt ? `Agent active ${timeAgo(p.lastAgentAt)}` : "No agent activity yet"}</span>
                      </button>
                      {canManage && (
                        <div className="pj-acts">
                          <button onClick={() => onRenameProject(o.id, p)}>Rename</button>
                          {/* An organization keeps at least one project. */}
                          {loaded.projects.length > 1 && <button className="danger" onClick={() => onDeleteProject(o.id, p)}>Delete</button>}
                        </div>
                      )}
                    </div>
                  );
                })}
                {canAdd ? (
                  <button className="pj-card pj-new" onClick={() => onNewProject(o.id)}>
                    <span className="pj-plus">+</span>New project
                  </button>
                ) : canManage ? (
                  <div className="pj-card pj-new locked">
                    <span>More projects are on the <b>Teams</b> plan.</span>
                    {contactEmail ? <a href={`mailto:${contactEmail}?subject=Cognivio%20for%20teams`}>{contactEmail}</a> : <span>Ask your administrator.</span>}
                  </div>
                ) : null}
              </div>
            )}
          </section>
        );
      })}

      <div className="pj-foot">
        {canAddOrg ? (
          <button className="ws-btn" onClick={onNewOrg}>+ New organization</button>
        ) : (
          <span className="pj-orgmeta">The free plan is one organization with one project. {contactEmail ? <>For more, write to <a href={`mailto:${contactEmail}?subject=Cognivio%20for%20teams`}>{contactEmail}</a>.</> : "For more, ask your administrator."}</span>
        )}
      </div>
    </div>
  );
}
