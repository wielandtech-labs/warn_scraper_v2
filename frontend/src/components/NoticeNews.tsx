import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import { api } from "../api/client";
import type { ArticleOut, NoticeOut } from "../api/types";
import { useAuth } from "../hooks/useAuth";
import { fmtDate } from "../lib/format";

const TOPIC_LABEL: Record<string, string> = {
  bankruptcy: "Bankruptcy",
  relocation: "Relocation",
  closure: "Closure",
  layoffs: "Layoffs",
  restructuring: "Restructuring",
  merger: "Sale or merger",
  expansion: "Expansion",
  strike: "Strike",
  tariffs: "Tariffs",
};

/** The API puts the most relevant ones first (TOP in warn_v2/news/notice.py),
 *  and both those and the rest in date order. */
const TOP = 6;

function googleNewsUrl(n: NoticeOut): string {
  const q = [`"${n.company?.name ?? n.employer}"`, n.location?.city, "layoffs OR closing"]
    .filter(Boolean)
    .join(" ");
  return `https://news.google.com/search?${new URLSearchParams({ q })}`;
}

/** The Internet Archive's copy closest to the story's date, for when the
 *  original link dies. It answers with its own page if it has no copy. */
function archivedUrl(a: ArticleOut): string {
  return `https://web.archive.org/web/${a.published_on.replaceAll("-", "")}/${a.url}`;
}

/** Headlines that may explain the notice, found by `warn-v2 fetch-news`.
 *  Older notices were never searched, so every notice offers a news search. */
export function NoticeNews({ notice }: { notice: NoticeOut }) {
  const news = useQuery({
    queryKey: ["notice", notice.notice_id, "news"],
    queryFn: () => api.getNoticeNews(notice.notice_id),
  });
  const articles = news.data ?? [];
  const isAdmin = useAuth().data?.role === "admin";
  const [showAll, setShowAll] = useState(false);
  const more = articles.length - TOP;
  // All of them together read as one timeline, oldest first.
  const shown = showAll
    ? [...articles].sort((a, b) => a.published_on.localeCompare(b.published_on) || a.id - b.id)
    : articles.slice(0, TOP);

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
            {shown.map((a) => (
              <Story key={a.id} article={a} isAdmin={isAdmin} />
            ))}
          </ul>
          {more > 0 && !showAll && (
            <button
              type="button"
              className="mb-3 text-sm font-medium text-sky-700 hover:underline dark:text-sky-400"
              onClick={() => setShowAll(true)}
            >
              Show {more} more {more === 1 ? "story" : "stories"}
            </button>
          )}
          <p className="text-xs text-slate-500 dark:text-slate-400">
            Matched automatically by name and date, so a story may concern another site.
            Company websites, SEC filings and the{" "}
            <a
              className="underline"
              href="https://www.gdeltproject.org/"
              target="_blank"
              rel="noreferrer"
            >
              GDELT Project
            </a>{" "}
            news lists.{" "}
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
      {isAdmin && <Rejected noticeId={notice.notice_id} />}
    </section>
  );
}

/** For admins: stories the nightly check took off, to bring back a good one. */
function Rejected({ noticeId }: { noticeId: string }) {
  const client = useQueryClient();
  const rejected = useQuery({
    queryKey: ["notice", noticeId, "news", "rejected"],
    queryFn: () => api.adminRejectedArticles(noticeId),
  });
  const keep = useMutation({
    mutationFn: api.adminKeepArticle,
    onSuccess: () => client.invalidateQueries({ queryKey: ["notice", noticeId, "news"] }),
  });
  if (!rejected.data?.length) return null;

  return (
    <details className="mt-3 text-sm">
      <summary className="cursor-pointer text-slate-500 dark:text-slate-400">
        Rejected by the check ({rejected.data.length})
      </summary>
      <ul className="mt-2 space-y-2">
        {rejected.data.map((a) => (
          <li key={a.id} className="flex items-start justify-between gap-3">
            <a className="min-w-0 hover:underline" href={a.url} target="_blank" rel="noreferrer">
              {a.title}
            </a>
            <button
              type="button"
              className="shrink-0 text-xs font-medium text-sky-700 hover:underline disabled:opacity-50 dark:text-sky-400"
              disabled={keep.isPending}
              aria-label={`Keep: ${a.title}`}
              onClick={() => keep.mutate(a.id)}
            >
              Keep
            </button>
          </li>
        ))}
      </ul>
      {keep.isError && (
        <p className="mt-1 text-xs text-red-600 dark:text-red-400">Could not save. Try again.</p>
      )}
    </details>
  );
}

function Story({ article: a, isAdmin }: { article: ArticleOut; isAdmin: boolean }) {
  // Stays in the list until the page is reloaded, so a slip can be undone.
  const [hidden, setHidden] = useState(false);
  const hide = useMutation({
    mutationFn: (next: boolean) => api.adminSetArticleHidden(a.id, next),
    onSuccess: (saved) => setHidden(saved.hidden),
  });

  return (
    <li className="flex items-start justify-between gap-3 py-3 first:pt-0">
      <div className={hidden ? "min-w-0 opacity-50" : "min-w-0"}>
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
          {/* The SEC keeps its filings for good. */}
          {a.source !== "sec" && (
            <>
              {" · "}
              <a
                className="underline"
                href={archivedUrl(a)}
                target="_blank"
                rel="noreferrer"
                aria-label={`Archived copy: ${a.title}`}
              >
                Archived copy
              </a>
            </>
          )}
        </p>
        {hide.isError && (
          <p className="mt-0.5 text-xs text-red-600 dark:text-red-400">
            Could not save. Try again.
          </p>
        )}
      </div>
      {isAdmin && (
        <button
          type="button"
          className="shrink-0 text-xs font-medium text-sky-700 hover:underline disabled:opacity-50 dark:text-sky-400"
          disabled={hide.isPending}
          aria-label={`${hidden ? "Undo hiding" : "Hide"}: ${a.title}`}
          onClick={() => hide.mutate(!hidden)}
        >
          {hidden ? "Undo" : "Hide"}
        </button>
      )}
    </li>
  );
}
