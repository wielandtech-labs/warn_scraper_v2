/** The share of jobs in the county that counts as "high-impact" when only that is
 *  asked for: about two notices a week nationwide (2026). */
export const HIGH_IMPACT_PCT = 1;

const STEPS = [0.5, 1, 2, 5];

/** Minimum share of jobs in the county, as a select. */
export function CountyShareSelect({
  value,
  onChange,
  className,
  anyLabel,
  ariaLabel,
}: {
  value?: number | null;
  onChange: (next: number | undefined) => void;
  className: string;
  anyLabel: string;
  ariaLabel?: string;
}) {
  // A value from a hand-edited URL still shows as what it is.
  const steps = value && !STEPS.includes(value) ? [...STEPS, value].sort((a, b) => a - b) : STEPS;
  return (
    <select
      aria-label={ariaLabel}
      title="Affected workers as a share of all jobs in the county; notices without a headcount or a known county are excluded"
      className={className}
      value={value ?? ""}
      onChange={(e) => onChange(e.target.value ? Number(e.target.value) : undefined)}
    >
      <option value="">{anyLabel}</option>
      {steps.map((s) => (
        <option key={s} value={s}>
          {s}% or more of jobs in the county
        </option>
      ))}
    </select>
  );
}
