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
    <section className="card space-y-3">
      <h2 className="text-lg font-semibold">
        <label htmlFor="home-question">Ask about US layoffs</label>
      </h2>
      <form
        className="flex flex-col gap-2 sm:flex-row"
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
          placeholder="Ask in plain words"
          autoComplete="off"
          className="min-w-0 flex-1 rounded-md border border-slate-300 px-3 py-2 dark:border-slate-700 dark:bg-slate-900"
        />
        <button type="submit" className="btn-primary">
          Ask
        </button>
      </form>
      <ul className="flex flex-wrap gap-x-5 gap-y-1 text-sm">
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
