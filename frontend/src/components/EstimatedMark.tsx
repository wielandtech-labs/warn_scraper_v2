/* Marks an effective date we estimated (notice date + the state's minimum
   notice period) because the filing gave none. */
export const ESTIMATED_TITLE =
  "Estimated: the filing gives no date, so this is the notice date plus the state's minimum notice period";

export function EstimatedMark() {
  return (
    <abbr
      title={ESTIMATED_TITLE}
      className="ml-1 cursor-help text-xs font-normal text-slate-500 no-underline dark:text-slate-400"
    >
      est.
    </abbr>
  );
}
