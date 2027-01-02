import { useId, useState, type ReactNode } from "react";

/* A collapsible card. The heading wraps a disclosure button (rather than a
   <details>/<summary>, which flattens the heading for some screen readers),
   so heading navigation still works. A closed body stays mounted but hidden,
   keeping each chart's own state (e.g. an open "Show table"). */
export function Section({
  title,
  intro,
  defaultOpen = true,
  children,
}: {
  title: string;
  intro?: ReactNode;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const bodyId = useId();
  return (
    <section className="card">
      <h2 className="text-lg font-semibold">
        <button
          type="button"
          aria-expanded={open}
          aria-controls={bodyId}
          onClick={() => setOpen((v) => !v)}
          className="flex w-full items-center justify-between gap-3 text-left"
        >
          {title}
          <span
            aria-hidden
            className={`text-xl leading-none text-slate-400 transition-transform ${open ? "rotate-90" : ""}`}
          >
            ›
          </span>
        </button>
      </h2>
      <div id={bodyId} hidden={!open} className="mt-3 space-y-3">
        {intro && <p className="text-sm text-slate-600 dark:text-slate-400">{intro}</p>}
        {children}
      </div>
    </section>
  );
}
