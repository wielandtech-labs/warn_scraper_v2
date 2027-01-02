import { useQuery } from "@tanstack/react-query";

import { api } from "../api/client";

/** Whether questions can be asked now. False until we know. */
export function useAskOpen(enabled = true): boolean {
  const status = useQuery({ queryKey: ["ask-status"], queryFn: api.askStatus, enabled });
  return status.data?.available === true;
}
