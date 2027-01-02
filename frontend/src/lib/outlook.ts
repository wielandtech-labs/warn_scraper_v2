import { useQuery } from "@tanstack/react-query";

import { ApiError, api } from "../api/client";

export const Q_GATE = 0.05;
export const Z_GATE = 1.96;

export const signed = (v: number) => `${v > 0 ? "+" : ""}${v.toFixed(0)}%`;
export const ciText = (lo: number, hi: number) => `${signed(lo)} to ${signed(hi)}`;

/** A 404 only means that the weekly job hasn't run yet. */
export const isMissing = (error: unknown) => error instanceof ApiError && error.status === 404;

/** The weekly tested trends, shown on both Outlook and Trends. */
export const useOutlook = () =>
  useQuery({
    queryKey: ["reports", "outlook"],
    queryFn: api.getOutlook,
    retry: (n, error) => !isMissing(error) && n < 2,
  });
