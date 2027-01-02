import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import { api } from "../api/client";
import type { NoticeOut, TimelineStepOut } from "../api/types";
import { useAuth } from "../hooks/useAuth";
import { fmtDate, fmtNum } from "../lib/format";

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

function googleNewsUrl(n: NoticeOut): string {
  const q = [`"${n.company?.name ?? n.employer}"`, n.location?.city, "layoffs OR closing"]
    .filter(Boolean)
    .join(" ");
  return `https://news.google.com/search?${new URLSearchParams({ q })}`;
}

/** The Internet Archive's copy closest to the story's date, for when the
 *  original link dies. It answers with its own page if it has no copy. */
function archivedUrl(s: TimelineStepOut): string {
  return `https://web.archive.org/web/${s.date.replaceAll("-", "")}/${s.url}`;
}

/** What was reported and filed up to shortly after the notice. Older notices
 *  were never searched, so every notice offers a news search. */
export function NoticeTimeline({ notice }: { notice: NoticeOut }) {
  const timeline = useQuery({
    queryKey: ["notice", notice.notice_id, "timeline"],
    queryFn: () => api.getNoticeTimeline(notice.notice_id),
  });
  const steps = timeline.data ?? [];
  const isAdmin = useAuth().data?.role === "admin";

  return (
    <section className="card">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-lg font-semibold">What led to this?</h2>
        <a
          className="shrink-0 text-sm font-medium text-sky-700 hover:underline dark:text-sky-400"
          href={googleNewsUrl(notice)}
          target="_blank"
          rel="noreferrer"
        >
          Search Google News ↗
        </a>
      </div>
      {/* The notice alone is no timeline. */}
      {steps.length > 1 && <Steps steps={steps} isAdmin={isAdmin} />}
      {timeline.isSuccess && !steps.some((s) => s.article_id != null) && (
        <p className="mt-2 text-sm text-slate-500 dark:text-slate-400">
          We have no stories linked to this notice.
        </p>
      )}
      {steps.length > 1 && (
        <p className="mt-3 text-xs text-slate-500 dark:text-slate-400">
          What was reported and filed, and when. It does not say that one thing caused another.{" "}
          <Sources />
        </p>
      )}
      {isAdmin && <Rejected noticeId={notice.notice_id} />}
    </section>
  );
}

export function CompanyTimeline({ companyId }: { companyId: number }) {
  const timeline = useQuery({
    queryKey: ["company", companyId, "timeline"],
    queryFn: () => api.getCompanyTimeline(companyId),
  });
  const steps = timeline.data ?? [];
  const isAdmin = useAuth().data?.role === "admin";
  // The filings have their own list on the page.
  if (!steps.some((s) => s.article_id != null)) return null;

  return (
    <section className="card">
      <h2 className="text-lg font-semibold">Timeline</h2>
      <Steps steps={steps} isAdmin={isAdmin} />
      <p className="mt-3 text-xs text-slate-500 dark:text-slate-400">
        <Sources />
      </p>
    </section>
  );
}

function Sources() {
  return (
    <>
      Stories are matched automatically by name and date, so one may concern another site. From
      company websites, SEC filings and the{" "}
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
    </>
  );
}

/** Oldest first. The less relevant steps wait behind a button. */
function Steps({ steps, isAdmin }: { steps: TimelineStepOut[]; isAdmin: boolean }) {
  const [showAll, setShowAll] = useState(false);
  const shown = showAll ? steps : steps.filter((s) => s.top);
  const more = steps.length - shown.length;

  return (
    <>
      {more > 0 && (
        <button
          type="button"
          className="mt-3 text-sm font-medium text-sky-700 hover:underline dark:text-sky-400"
          onClick={() => setShowAll(true)}
        >
          Show {fmtNum(more)} more
        </button>
      )}
      <ol className="ml-1 mt-4 space-y-5 border-l border-slate-200 dark:border-slate-700">
        {shown.map((s) => (
          <Step key={s.article_id ?? `${s.kind} ${s.date} ${s.url}`} step={s} isAdmin={isAdmin} />
        ))}
      </ol>
    </>
  );
}

/** For admins: stories the nightly check took off, to bring back a good one. */
function Rejected({ noticeId }: { noticeId: string }) {
  const client = useQueryClient();
  const rejected = useQuery({
    queryKey: ["notice", noticeId, "timeline", "rejected"],
    queryFn: () => api.adminRejectedArticles(noticeId),
  });
  const keep = useMutation({
    mutationFn: api.adminKeepArticle,
    onSuccess: () => client.invalidateQueries({ queryKey: ["notice", noticeId, "timeline"] }),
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

const TITLE = "font-medium text-slate-900 hover:underline dark:text-slate-100";

function Step({ step: s, isAdmin }: { step: TimelineStepOut; isAdmin: boolean }) {
  // Stays in the list until the page is reloaded, so a slip can be undone.
  const [hidden, setHidden] = useState(false);
  const hide = useMutation({
    mutationFn: ({ id, next }: { id: number; next: boolean }) =>
      api.adminSetArticleHidden(id, next),
    onSuccess: (saved) => setHidden(saved.hidden),
  });
  const id = s.article_id;
  const details = [
    fmtDate(s.date),
    s.topic && (TOPIC_LABEL[s.topic] ?? s.topic),
    s.kind === "company" ? `${s.source_name} (company website)` : s.source_name,
    s.workers != null && `${fmtNum(s.workers)} workers`,
  ].filter(Boolean);

  return (
    <li className="relative flex items-start justify-between gap-3 pl-5">
      <span
        aria-hidden
        className={`absolute -left-[5px] top-1.5 h-[9px] w-[9px] rounded-full ring-4 ring-white dark:ring-slate-900 ${
          s.current ? "bg-brand" : "bg-slate-300 dark:bg-slate-600"
        }`}
      />
      <div className={hidden ? "min-w-0 opacity-50" : "min-w-0"}>
        {s.current ? (
          <span className="font-semibold">This notice</span>
        ) : s.kind === "notice" ? (
          <Link to={s.url} className={TITLE}>
            {s.title}
          </Link>
        ) : (
          <a className={TITLE} href={s.url} target="_blank" rel="noreferrer">
            {s.title}
          </a>
        )}
        {s.elsewhere && (
          <span className="ml-2 inline-block rounded bg-slate-100 px-1.5 py-0.5 text-xs font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
            Other location: {s.elsewhere}
          </span>
        )}
        <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
          {details.join(" · ")}
          {/* Our own pages and the SEC keep theirs for good. */}
          {(s.kind === "news" || s.kind === "company") && (
            <>
              {" · "}
              <a
                className="underline"
                href={archivedUrl(s)}
                target="_blank"
                rel="noreferrer"
                aria-label={`Archived copy: ${s.title}`}
              >
                Archived copy
              </a>
            </>
          )}
        </p>
        {s.text && <Quote text={s.text} />}
        {hide.isError && (
          <p className="mt-0.5 text-xs text-red-600 dark:text-red-400">
            Could not save. Try again.
          </p>
        )}
      </div>
      {isAdmin && id != null && (
        <button
          type="button"
          className="shrink-0 text-xs font-medium text-sky-700 hover:underline disabled:opacity-50 dark:text-sky-400"
          disabled={hide.isPending}
          aria-label={`${hidden ? "Undo hiding" : "Hide"}: ${s.title}`}
          onClick={() => hide.mutate({ id, next: !hidden })}
        >
          {hidden ? "Undo" : "Hide"}
        </button>
      )}
    </li>
  );
}

const QUOTE_CHARS = 320;

/** The employer's own words, from its letter or its report to the SEC. */
function Quote({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > QUOTE_CHARS;
  const cut = text.lastIndexOf(" ", QUOTE_CHARS);

  return (
    <blockquote className="mt-2 border-l-2 border-slate-200 pl-3 text-sm text-slate-700 dark:border-slate-700 dark:text-slate-300">
      {long && !open ? `${text.slice(0, cut > 0 ? cut : QUOTE_CHARS)}… ` : text}
      {long && !open && (
        <button
          type="button"
          className="font-medium text-sky-700 hover:underline dark:text-sky-400"
          onClick={() => setOpen(true)}
        >
          Read more
        </button>
      )}
    </blockquote>
  );
}
