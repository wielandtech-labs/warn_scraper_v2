import { Link } from "@tanstack/react-router";

/** Shown wherever a question can be typed. */
export function AskNote() {
  return (
    <p className="max-w-xl text-xs text-slate-500 dark:text-slate-400">
      Your question goes to Anthropic, whose model writes the answer. We don&apos;t store it.
      Please leave out personal details.{" "}
      <Link to="/privacy" className="underline">
        Privacy
      </Link>
    </p>
  );
}
