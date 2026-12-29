import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import { api } from "../api/client";
import type { NoticeOut } from "../api/types";
import { fmtDate } from "../lib/format";

const TOPIC_LABEL: Record<string, string> = {
  bankruptcy: "Bankruptcy",
  relocation: "Relocation",
  closure: "Closure",
  layoffs: "Layoffs",
  restructuring: "Restructuring",
  merger: "Sale or merger",
  expansion: "Expansion",
};

function googleNewsUrl(n: NoticeOut): string {
  const q = [`"${n.company?.name ?? n.employer}"`, n.location?.city, "layoffs OR closing"]
    .filter(Boolean)
    .join(" ");
  return `https://news.google.com/search?${new URLSearchParams({ q })}`;
}

/** Headlines that may explain the notice, found by `warn-v2 fetch-news`.
 *  Older notices were never searched, so every notice offers a news search. */
export function NoticeNews({ notice }: { notice: NoticeOut }) {
  const news = useQuery({
    queryKey: ["notice", notice.notice_id, "news"],
    queryFn: () => api.getNoticeNews(notice.notice_id),
  });
  const articles = news.data ?? [];

  return (
    <section className="card">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-lg font-semibold">Related news</h2>
        <a
          className="shrink-0 text-sm font-medium text-sky-700 hover:underline dark:text-sky-400"
          href={googleNewsUrl(notice)}
          target="_blank"
          rel="noreferrer"
        >
          Search Google News ↗
        </a>
      </div>
      {articles.length > 0 ? (
        <>
          <ul className="mt-3 divide-y divide-slate-200 dark:divide-slate-800">
            {articles.map((a) => (
              <li key={a.url} className="py-3 first:pt-0">
                <a
                  className="font-medium text-slate-900 hover:underline dark:text-slate-100"
                  href={a.url}
                  target="_blank"
                  rel="noreferrer"
                >
                  {a.title}
                </a>
                <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
                  {[
                    TOPIC_LABEL[a.topic] ?? a.topic,
                    a.source === "company" ? `${a.source_name} (company website)` : a.source_name,
                    fmtDate(a.published_on),
                  ].join(" · ")}
                </p>
              </li>
            ))}
          </ul>
          <p className="text-xs text-slate-500 dark:text-slate-400">
            Matched automatically by name and date, so a story may concern another site.
            News index:{" "}
            <a
              className="underline"
              href="https://www.gdeltproject.org/"
              target="_blank"
              rel="noreferrer"
            >
              GDELT Project
            </a>
            .{" "}
            <Link to="/methodology" hash="news" className="underline">
              How we find these
            </Link>
          </p>
        </>
      ) : (
        news.isSuccess && (
          <p className="mt-2 text-sm text-slate-500 dark:text-slate-400">
            We have no stories linked to this notice.
          </p>
        )
      )}
    </section>
  );
}
