import type { ReactNode } from "react";

// Shared page furniture. Everything visual lives in workspace.css; these exist so the same
// shapes are not rebuilt with inline styles on every screen.

/** Segmented control. Replaces the underlined subtab row: a two- or three-way switch reads
 *  better as one object than as three separate tabs. */
export function Segments<T extends string>({ items, value, onChange, right }: {
  items: { id: T; label: string; count?: number }[];
  value: T;
  onChange: (id: T) => void;
  right?: ReactNode;
}) {
  return (
    <div className="ws-segrow">
      <div className="ws-subtabs" role="tablist">
        {items.map((i) => (
          <button key={i.id} role="tab" aria-selected={value === i.id}
            className={`ws-subtab${value === i.id ? " active" : ""}`} onClick={() => onChange(i.id)}>
            {i.label}
            {typeof i.count === "number" && i.count > 0 && <span className="ws-segcount">{i.count}</span>}
          </button>
        ))}
      </div>
      {right && <div className="ws-segright">{right}</div>}
    </div>
  );
}

/** A titled block separated from its neighbours by space and a rule, not by a nested box. */
export function Section({ title, hint, actions, children }: {
  title?: ReactNode; hint?: ReactNode; actions?: ReactNode; children: ReactNode;
}) {
  return (
    <section className="ws-section">
      {(title || actions) && (
        <div className="ws-section-head">
          {title && <h2 className="ws-sec-title">{title}</h2>}
          {actions && <div className="ws-section-acts">{actions}</div>}
        </div>
      )}
      {hint && <p className="spec-hint ws-section-hint">{hint}</p>}
      {children}
    </section>
  );
}

/** Consistent empty state. */
export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="ws-empty"><h2>{title}</h2>{children && <p>{children}</p>}</div>;
}
