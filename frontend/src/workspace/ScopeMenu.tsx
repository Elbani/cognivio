import { useEffect, useRef, useState } from "react";
import { Org, Team } from "../lib/api";

// Where you are, at the top of the sidebar, as two steps: the organization, then the
// project inside it. The organization opens the Projects page, which lists everything.
// The project opens a short menu of its sibling projects. A project is stored as a team.
export function ScopeMenu({
  orgs, teams, orgId, teamId, canAddTeam, onSelectTeam, onNewTeam, onAllProjects
}: {
  orgs: Org[];
  teams: Team[];
  orgId: string | null;
  teamId: string | null;
  canAddTeam: boolean;
  onSelectTeam: (orgId: string, teamId: string) => void;
  onNewTeam: () => void;
  onAllProjects: () => void;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const currentOrg = orgs.find((o) => o.id === orgId) ?? null;
  const currentTeam = teams.find((t) => t.id === teamId) ?? null;

  useEffect(() => {
    if (!open) return;
    function onDoc(e: globalThis.MouseEvent) { if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false); }
    function onKey(e: KeyboardEvent) { if (e.key === "Escape") setOpen(false); }
    document.addEventListener("mousedown", onDoc);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDoc); document.removeEventListener("keydown", onKey); };
  }, [open]);

  return (
    <div className="ws-scope" ref={ref} data-tour="switcher">
      <button type="button" className="ws-scope-orglink" onClick={() => { setOpen(false); onAllProjects(); }} title="All organizations and projects">
        <span className="ws-scope-org">{currentOrg?.name ?? "No organization"}</span>
        <span className="ws-scope-all">All projects ›</span>
      </button>
      <button type="button" className={`ws-scope-btn${open ? " open" : ""}`} onClick={() => setOpen((v) => !v)} aria-haspopup="menu" aria-expanded={open}>
        <span className="ws-scope-names">
          <span className="ws-scope-kind">Project</span>
          <span className="ws-scope-team">{currentTeam?.name ?? "No project"}</span>
        </span>
        <span className="ws-scope-chev" aria-hidden="true">⌄</span>
      </button>

      {open && currentOrg && (
        <div className="ws-scope-pop" role="menu">
          <div className="ws-scope-head"><span className="ws-scope-headname">Projects in {currentOrg.name}</span></div>
          {teams.length === 0 && <div className="ws-scope-row muted">No projects yet</div>}
          {teams.map((t) => {
            const on = t.id === teamId;
            return (
              <div key={t.id} className={`ws-scope-row${on ? " on" : ""}`}>
                <button type="button" className="ws-scope-pick" role="menuitemradio" aria-checked={on} onClick={() => { setOpen(false); if (!on) onSelectTeam(currentOrg.id, t.id); }}>
                  <span className="ws-scope-tick" aria-hidden="true">{on ? "✓" : ""}</span>
                  <span className="ws-scope-teamname">{t.name}</span>
                </button>
              </div>
            );
          })}
          <div className="ws-scope-foot">
            {canAddTeam && (
              <button type="button" className="ws-scope-new" onClick={() => { setOpen(false); onNewTeam(); }}>
                <span className="ws-scope-tick" aria-hidden="true">+</span>New project
              </button>
            )}
            <button type="button" className="ws-scope-new" onClick={() => { setOpen(false); onAllProjects(); }}>
              <span className="ws-scope-tick" aria-hidden="true">→</span>{orgs.length > 1 ? "All organizations and projects" : "All projects"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
