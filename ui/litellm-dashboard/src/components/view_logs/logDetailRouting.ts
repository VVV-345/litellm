import { parseAsString, useQueryStates } from "nuqs";
import { useCallback } from "react";

export const LOG_ID_QUERY_PARAM = "log_id";
export const LEGACY_LOG_QUERY_PARAM = "log";
export const SESSION_ID_QUERY_PARAM = "session_id";

export interface LogDetailRouting {
  logId: string | null;
  sessionId: string | null;
  openLog: (requestId: string) => void;
  openSession: (sessionId: string, requestId: string | null) => void;
  selectLog: (requestId: string, sessionId?: string | null) => void;
  close: () => void;
}

export function useLogDetailRouting(): LogDetailRouting {
  const [{ log_id, log, session_id }, setParams] = useQueryStates(
    { log_id: parseAsString, log: parseAsString, session_id: parseAsString },
    { history: "push" },
  );

  const openLog = useCallback(
    (requestId: string) => {
      void setParams({ log_id: requestId, log: null, session_id: null });
    },
    [setParams],
  );

  const openSession = useCallback(
    (sessionId: string, requestId: string | null) => {
      void setParams({ session_id: sessionId, log_id: requestId, log: null });
    },
    [setParams],
  );

  const selectLog = useCallback(
    (requestId: string, sessionId?: string | null) => {
      void setParams(
        sessionId ? { log_id: requestId, log: null, session_id: sessionId } : { log_id: requestId, log: null },
        { history: "replace" },
      );
    },
    [setParams],
  );

  const close = useCallback(() => {
    void setParams({ log_id: null, log: null, session_id: null });
  }, [setParams]);

  return {
    logId: log_id ?? log,
    sessionId: session_id,
    openLog,
    openSession,
    selectLog,
    close,
  };
}
