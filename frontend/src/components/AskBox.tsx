import { useNavigate } from "@tanstack/react-router";
import { useState } from "react";

import { useAskOpen } from "../hooks/useAskOpen";
import { EXAMPLES, LONGEST, SHORTEST } from "../lib/ask";
import { AskNote } from "./AskNote";

/** A question box that hands over to /ask. Nothing while questions are closed. */
export function AskBox() {
  const navigate = useNavigate();
  const open = useAskOpen();
  const [question, setQuestion] = useState("");
  if (!open) return null;

  const ask = (text: string) => {
    const words = text.trim();
    if (words.length >= SHORTEST) navigate({ to: "/ask", state: { question: words } });
  };
  return (
    <section className="card">
      <h2 className="text-lg font-semibold">
        <label htmlFor="home-question">Ask AI about US layoffs</label>
      </h2>
      <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
        Get an answer from WARN notices, company reports and headlines, with links.
      </p>
      <form
        className="mt-3 flex flex-col gap-2 sm:flex-row"
        onSubmit={(e) => {
          e.preventDefault();
          ask(question);
        }}
      >
        <input
          id="home-question"
          required
          minLength={SHORTEST}
          maxLength={LONGEST}
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          placeholder="Why did a plant close?"
          autoComplete="off"
          className="min-w-0 flex-1 rounded-md border border-slate-300 px-3 py-2 text-sm focus:border-sky-400 focus:outline-none focus:ring-1 focus:ring-sky-400 dark:border-slate-700 dark:bg-slate-900 dark:focus:border-sky-500 dark:focus:ring-sky-500"
        />
        <button type="submit" className="btn-primary">
          Ask
        </button>
      </form>
      <ul className="mb-3 mt-3 space-y-1 text-sm">
        {EXAMPLES.map((example) => (
          <li key={example}>
            <button
              type="button"
              onClick={() => ask(example)}
              className="text-left text-sky-700 hover:underline dark:text-sky-400"
            >
              {example}
            </button>
          </li>
        ))}
      </ul>
      <AskNote />
    </section>
  );
}
