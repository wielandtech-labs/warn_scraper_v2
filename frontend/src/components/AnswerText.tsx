import { Fragment, type ReactNode } from "react";

import { parseBlocks } from "../lib/markdown";

// **bold**, or [label](address), where an address may hold one pair of brackets.
const SPAN = /\*\*(.+?)\*\*|\[([^[\]]*)\]\((https?:\/\/(?:[^\s()]|\([^\s()]*\))+)\)/;

/** Links and bold as React nodes. Everything else, HTML included, stays text. */
function inline(text: string): ReactNode {
  const m = SPAN.exec(text);
  if (!m) return text;
  const [all, bold, label, url] = m;
  return (
    <>
      {text.slice(0, m.index)}
      {bold !== undefined ? (
        <strong className="font-semibold text-slate-900 dark:text-slate-100">{inline(bold)}</strong>
      ) : (
        // In a new tab, because the answer isn't kept anywhere.
        <a
          href={url}
          target="_blank"
          rel="noopener noreferrer nofollow"
          className="text-sky-700 underline decoration-sky-700/40 underline-offset-2 hover:decoration-sky-700 dark:text-sky-400"
        >
          {inline(label || url)}
        </a>
      )}
      {inline(text.slice(m.index + all.length))}
    </>
  );
}

/** An answer to a visitor's question: paragraphs, lists and tables. */
export function AnswerText({ markdown }: { markdown: string }) {
  return (
    <div className="space-y-3 break-words leading-7 text-slate-700 dark:text-slate-300">
      {parseBlocks(markdown).map((b, i) => {
        switch (b.kind) {
          case "list":
            return (
              <ul key={i} className="list-disc space-y-1 pl-5">
                {b.items.map((item, j) => (
                  <li key={j}>{inline(item)}</li>
                ))}
              </ul>
            );
          case "table":
            return (
              <div key={i} className="overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead>
                    <tr className="border-b border-slate-300 dark:border-slate-700">
                      {b.header.map((h, j) => (
                        <th key={j} className="py-1.5 pr-4 font-semibold">{inline(h)}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {b.rows.map((row, r) => (
                      <tr key={r} className="border-b border-slate-200 dark:border-slate-800">
                        {row.map((cell, j) => (
                          <td key={j} className="py-1.5 pr-4 align-top">{inline(cell)}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            );
          case "hr":
            return <Fragment key={i} />;
          default:
            return <p key={i}>{inline(b.text)}</p>;
        }
      })}
    </div>
  );
}
