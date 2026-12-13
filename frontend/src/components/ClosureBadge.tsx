/* Only the exceptions are badged: a plain layoff is the default and a badge
   on every row would be noise. Closures (the whole site goes) stand out;
   Non-WARN rows (state rapid-response events, not statutory notices) are
   visibly set apart. */
/* A supplemental filing adds workers to an earlier notice (IL). It is still a
   WARN notice, so it stays in every count; the badge only labels it. */
export const SUPPLEMENTAL_TITLE = "Supplemental filing: adds workers to an earlier notice";

export function SupplementalBadge() {
  return (
    <span
      title={SUPPLEMENTAL_TITLE}
      className="rounded-full border border-slate-300 px-2 py-px text-[0.65rem] font-semibold uppercase tracking-wide text-slate-600 dark:border-slate-600 dark:text-slate-300"
    >
      Supplemental
    </span>
  );
}

export function ClosureBadge({ category }: { category: string | null }) {
  if (category !== "Closure" && category !== "Non-WARN") return null;
  const style =
    category === "Closure"
      ? "bg-brand/10 text-brand dark:bg-brand/20 dark:text-brand-dark"
      : "border border-dashed border-slate-300 text-slate-500 dark:border-slate-600 dark:text-slate-400";
  return (
    <span className={`rounded-full px-2 py-px text-[0.65rem] font-semibold uppercase tracking-wide ${style}`}>
      {category}
    </span>
  );
}
