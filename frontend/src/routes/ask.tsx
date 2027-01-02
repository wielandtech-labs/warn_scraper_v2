import { useMutation, useQuery } from "@tanstack/react-query";
import { useLocation, useNavigate } from "@tanstack/react-router";
import { useEffect, useState } from "react";

import { api, ApiError } from "../api/client";
import { AnswerText } from "../components/AnswerText";
import { AskNote } from "../components/AskNote";
import { PageHeader } from "../components/PageHeader";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { EXAMPLES, LONGEST, SHORTEST } from "../lib/ask";
import { fmtDate } from "../lib/format";

/** What the API said went wrong, which is written for visitors. */
function reason(error: Error): string {
  if (error instanceof ApiError) {
    try {
      const { detail } = JSON.parse(error.message) as { detail?: unknown };
      if (typeof detail === "string") return detail;
    } catch {
      // Not from our API, such as a proxy's error page.
    }
  }
  return "Something went wrong. Please try again.";
}

export function AskPage() {
  useDocumentTitle("Ask About US Layoffs — WARN Index");
  const [question, setQuestion] = useState("");
  const status = useQuery({ queryKey: ["ask-status"], queryFn: api.askStatus });
  const answer = useMutation({ mutationFn: api.ask });
  const closed = status.data?.available === false;
  const ready = question.trim().length >= SHORTEST && !closed && !answer.isPending;

  const submit = (text: string) => {
    setQuestion(text);
    answer.mutate(text.trim());
  };

  // A question typed on another page. It comes in the history entry and not in
  // the address, so that no link or crawler can spend money; taken out at once,
  // so that a reload doesn't ask again.
  const navigate = useNavigate();
  const handedOver = useLocation({ select: (l) => l.state.question });
  useEffect(() => {
    if (!handedOver) return;
    navigate({ to: "/ask", replace: true, state: {} });
    submit(handedOver);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per question
  }, [handedOver]);

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <PageHeader
        kicker="Answers with sources"
        title="Ask about US layoffs"
        lede="Ask in plain words. An AI model looks up our layoff notices, company reports and news headlines, and links what it used."
      />

      {closed && (
        <p className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">
          {status.data?.message}
        </p>
      )}

      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          if (ready) submit(question);
        }}
      >
        <label htmlFor="question" className="block text-sm font-medium">
          Your question
        </label>
        <textarea
          id="question"
          rows={3}
          maxLength={LONGEST}
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              if (ready) submit(question);
            }
          }}
          className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 dark:border-slate-700 dark:bg-slate-900"
        />
        <div className="flex flex-wrap items-center justify-between gap-3">
          <AskNote />
          <button type="submit" disabled={!ready} className="btn-primary disabled:opacity-60">
            {answer.isPending ? "Looking it up…" : "Ask"}
          </button>
        </div>
      </form>

      <div aria-live="polite">
        {answer.isPending && (
          <p className="text-sm text-slate-500 dark:text-slate-400">
            This usually takes 5 to 10 seconds, and at most a minute.
          </p>
        )}
        {answer.isError && (
          <p className="text-sm text-red-700 dark:text-red-400">{reason(answer.error)}</p>
        )}
        {answer.isSuccess && (
          <section className="card space-y-4">
            <h2 className="font-semibold text-slate-900 dark:text-slate-100">{answer.variables}</h2>
            <AnswerText markdown={answer.data.answer} />
            <p className="border-t border-slate-200 pt-3 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {answer.data.data_as_of && <>Data as of {fmtDate(answer.data.data_as_of)}. </>}
              Written by an AI model, which can be wrong. Check the links before you rely on it.
            </p>
          </section>
        )}
      </div>

      {!closed && answer.isIdle && (
        <div>
          <h2 className="text-sm font-medium">Examples</h2>
          <ul className="mt-2 space-y-2">
            {EXAMPLES.map((example) => (
              <li key={example}>
                <button
                  type="button"
                  onClick={() => submit(example)}
                  className="text-left text-sm text-sky-700 hover:underline dark:text-sky-400"
                >
                  {example}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
