import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { openTaskStream } from "@/api/sse";
import type { TraceEvent } from "@/api/types";
import { mergeWorkbenchEvents, type FeedRow } from "@/lib/workbenchFeed";

export function useWorkbenchFeed(taskId: string, streamEnabled: boolean, finished: boolean, savedEvents?: TraceEvent[]) {
  const cache = useQueryClient();
  const [rows, setRows] = useState(() => new Map<string, FeedRow>());
  const [connection, setConnection] = useState<"connecting" | "open" | "retrying" | "closed">("connecting");
  useEffect(() => {
    if (!taskId || !streamEnabled) return;
    const pending: TraceEvent[] = [];
    let animation = 0;
    const flush = () => {
      cancelAnimationFrame(animation);
      animation = 0;
      const batch = pending.splice(0);
      if (!batch.length) return;
      setRows(previous => mergeWorkbenchEvents(previous, batch));
      if (batch.some(event => event.kind === "agent_llm_round_finished" || event.kind === "agent_tool_finished" ||
        event.kind === "agent_tool_failed" || event.kind === "executor_tick")) {
        void cache.invalidateQueries({ queryKey: ["timeline", taskId] }, { cancelRefetch: false });
      }
    };
    const stream = openTaskStream(taskId, {
      onEvent: event => {
        pending.push(event);
        if (!animation) animation = requestAnimationFrame(flush);
        if (pending.length >= 100) flush();
      },
      onOpen: () => setConnection("open"),
      onError: () => {
        flush();
        setConnection(finished ? "closed" : "retrying");
        return !finished;
      },
    }, "workbench");
    return () => { stream.close(); cancelAnimationFrame(animation); };
  }, [cache, taskId, streamEnabled, finished]);
  useEffect(() => {
    if (savedEvents?.length) setRows(previous => mergeWorkbenchEvents(previous, savedEvents));
  }, [savedEvents]);
  return { rows, connection };
}
