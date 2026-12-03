import type { AgentLlmRound, AgentToolCall, RoleCall, RoleCallRole, TraceEvent } from "../api/types";
import type { WorkbenchToolDetails } from "../api/client";
import { roundsForCall } from "./expandRoleCalls.ts";

type DatedRow = { id: string; ts: number; step?: number };
export type ThinkingRow = DatedRow & {
  kind: "thinking"; role: string; text: string; model: string;
  phase: "started" | "streaming" | "retrying" | "finished"; attempt: number; sequence: number; toolCount: number; latency: number;
  usage?: { input: number | null; output: number | null; cached: number | null };
};
export type ToolRow = DatedRow & {
  name: string; status: "running" | "succeeded" | "failed" | "recorded";
  duration?: number; text?: string;
} & ({ kind: "tool"; callId: string; invocationId: string; role?: string; round?: number; lines?: string[];
  decision?: string; decidedAt?: number; finishedAt?: number; reason?: string; roadmap?: string[];
  failure?: string; questions?: { prompt: string; reason?: string; options: string[] }[] } | { kind: "action"; stage?: string });
export type FeedRow = ThinkingRow | ToolRow | (DatedRow & { kind: "human"; outcome: string; answers?: string[] })
  | (DatedRow & { kind: "lifecycle"; event: string });

const text = (value: unknown) => typeof value === "string" ? value : "";
const number = (value: unknown) => typeof value === "number" && Number.isFinite(value) ? value : 0;
const measured = (value: unknown) => typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
const strings = (value: unknown) => Array.isArray(value) ? value.map(text).filter(Boolean) : [];

export const isWorkbenchPlan = (name: string) => name === "submit_planner_decision" || name === "submit_steering_decision";

export const workbenchRoles = { planner: "Planner", executor: "Executor", learner: "Learner", reviewer: "Reviewer" } as const;

type ToolCallRow = Extract<ToolRow, { kind: "tool" }>;
export type WorkbenchTool = {
  callId: string; invocationId: string; name: string; round?: number; status: string; summary?: string;
  decision?: string; feedback?: string; appSearch?: { query: string; count: number };
};
type StepEntry = { key: string; ts: number; role?: RoleCallRole; rounds: AgentLlmRound[]; tools: WorkbenchTool[] } & (
  { kind: "role"; call: RoleCall; plan?: ToolCallRow; action?: Extract<ToolRow, { kind: "action" }> } |
  { kind: "question"; question: ToolCallRow }
);
export type WorkbenchStep = StepEntry & { number: number };
export type WorkbenchRoleStep = Extract<WorkbenchStep, { kind: "role" }>;

const toolKey = (invocation: string, call: string) => `tool:${invocation}:${call}`;

function recordedTool(call: AgentToolCall): WorkbenchTool {
  const query = text(call.arguments?.query).trim();
  const candidates = call.result?.candidates;
  return { callId: call.call_id, invocationId: call.invocation_id, name: call.name,
    round: call.llm_round_order, status: call.status,
    decision: text(call.arguments?.decision) || undefined,
    summary: text(call.arguments?.summary || (isWorkbenchPlan(call.name) ? call.arguments?.reason : undefined)).trim(),
    appSearch: call.name === "search_installed_apps" && query && Array.isArray(candidates) ? { query, count: candidates.length } : undefined,
    feedback: text(call.model_result?.error || call.model_result?.summary || call.error || call.result_summary).trim() };
}

export function workbenchSummaryTool(step: WorkbenchStep, headline: string): WorkbenchTool | undefined {
  if (step.kind === "question") return step.tools.find(tool =>
    tool.callId === step.question.callId && tool.invocationId === step.question.invocationId);
  if (!headline) return step.tools[0];
  if (step.plan) return step.tools.find(tool =>
    tool.callId === step.plan?.callId && tool.invocationId === step.plan?.invocationId);
  const candidates = step.tools.filter(tool => tool.status === "succeeded" &&
    (step.role === "executor" ? tool.name === "submit_executor_step" :
      step.role === "reviewer" ? tool.name === "submit_reviewer_decision" : isWorkbenchPlan(tool.name)));
  return [...candidates].reverse().find(tool => tool.summary === headline) ?? candidates.at(-1);
}

export function workbenchToolFields({ arguments: args, result, summary, error }: WorkbenchToolDetails) {
  const fields = new Map(Object.entries(args ?? {}));
  const returned = Object.entries(result ?? {});
  const envelope = typeof result?.status === "string" && Object.hasOwn(result, "data");
  for (const [key, value] of returned) {
    if (envelope && (key === "status" || value == null || value === "" ||
      (typeof value === "object" && Object.keys(value).length === 0))) continue;
    fields.set(fields.has(key) ? `result.${key}` : key, value);
  }
  for (const [key, value] of Object.entries({ summary, error })) {
    if (value && result?.[key] !== value && args?.[key] !== value)
      fields.set(fields.has(key) ? `result.${key}` : key, value);
  }
  return [...fields].map(([name, message]) => ({ name, message }));
}

/** Pair tools with the model request that emitted them. Keep unlinked records visible. */
export function workbenchExchanges(rounds: AgentLlmRound[], tools: WorkbenchTool[]) {
  const counts = new Map<string, number>();
  for (const round of rounds) counts.set(round.invocation_id, (counts.get(round.invocation_id) ?? 0) + 1);
  const remaining = new Set(tools);
  const exchanges: { key: string; round?: AgentLlmRound; tools: WorkbenchTool[] }[] = rounds.map(round => {
    const matches = tools.filter(tool => tool.invocationId === round.invocation_id &&
      (tool.round === round.order || (tool.round == null && counts.get(tool.invocationId) === 1)));
    for (const tool of matches) remaining.delete(tool);
    return { key: round.round_id, round, tools: matches };
  });
  if (remaining.size) exchanges.push({ key: "unlinked-tools", tools: [...remaining] });
  return exchanges;
}

export function workbenchStepToolRows(step: WorkbenchStep, exchanges = workbenchExchanges(step.rounds, step.tools)) {
  const rows = exchanges.flatMap(exchange => exchange.tools.map(call => ({
    call, exchange, key: JSON.stringify([call.invocationId, call.callId]),
  })));
  return rows.map((row, index) => ({ ...row, substep: rows.length > 1 ? `${step.number}.${index + 1}` : undefined }));
}

export function workbenchStepHeadline(call: RoleCall): string {
  const action = call.executor?.dispatched_action ?? call.executor?.action;
  return call.executor?.summary || call.planner?.plan?.current_stage?.goal || call.planner?.next_subgoal ||
    call.planner?.reason || call.reviewer?.final_text_to_user || call.reviewer?.reason ||
    [action?.type, action?.app || action?.key || action?.direction].filter(Boolean).join(" · ");
}

/** Number role results and explicit user questions in the same timeline. */
export function workbenchSteps(calls: RoleCall[], rows: Map<string, FeedRow>): WorkbenchStep[] {
  const tools = new Map<string, ToolCallRow[]>();
  const actions = new Map<number | undefined, Extract<ToolRow, { kind: "action" }>[]>();
  const questions: ToolCallRow[] = [];
  for (const row of rows.values()) {
    if (row.kind === "tool") {
      if (row.name === "ask_user" && row.questions?.length && row.status !== "failed") questions.push(row);
      if (row.invocationId) {
        const group = tools.get(row.invocationId) ?? [];
        group.push(row);
        tools.set(row.invocationId, group);
      }
    } else if (row.kind === "action") {
      const group = actions.get(row.step) ?? [];
      group.push(row);
      actions.set(row.step, group);
    }
  }

  const questionOwners = new Map<string, { role: RoleCallRole; rounds: AgentLlmRound[]; tools: WorkbenchTool[] }>();
  const questionKeys = new Set(questions.map(row => row.id));
  const matchedActions = new Set<string>();
  let previousTime = 0;
  const entries = calls.map((call): StepEntry => {
    const rounds = roundsForCall(call);
    const tick = call[call.role];
    const recorded = tick?.tool_calls ?? [];
    const ids = new Set([...rounds, ...recorded].map(item => item.invocation_id).filter(Boolean));
    const invocationTools = [...ids].flatMap(id => tools.get(id) ?? []);
    const plan = [...invocationTools].reverse().find(row => isWorkbenchPlan(row.name) && row.status === "succeeded");
    const callsByKey = new Map(recorded.map(tool => [toolKey(tool.invocation_id, tool.call_id), recordedTool(tool)]));
    for (const row of invocationTools) {
      if (!callsByKey.has(row.id)) callsByKey.set(row.id, {
        ...row, summary: row.name === "submit_executor_step" ? row.text : undefined,
        feedback: row.failure ?? (row.name === "search_installed_apps" ? row.text : undefined),
      });
    }
    const availableTools = Array.from(callsByKey.values()).filter(tool => tool.invocationId && tool.callId);
    const claimedTools = new Set<WorkbenchTool>();
    const claimedRounds = new Set<AgentLlmRound>();
    let questionTime = 0;
    for (const row of invocationTools.filter(row => questionKeys.has(row.id)).sort((a, b) => a.ts - b.ts)) {
      const ask = callsByKey.get(row.id)!;
      const invocationRounds = rounds.filter(round => round.invocation_id === row.invocationId);
      const order = ask.round ?? (invocationRounds.length === 1 ? invocationRounds[0].order : undefined);
      const inputRounds = invocationRounds.filter(round => order != null && round.order <= order && !claimedRounds.has(round));
      const questionTools = availableTools.filter(tool => {
        if (tool === ask) return true;
        return !claimedTools.has(tool) && !questionKeys.has(toolKey(tool.invocationId, tool.callId)) &&
          inputRounds.some(round => round.invocation_id === tool.invocationId && round.order === tool.round);
      });
      for (const round of inputRounds) claimedRounds.add(round);
      for (const tool of questionTools) claimedTools.add(tool);
      questionOwners.set(row.id, { role: call.role, rounds: inputRounds, tools: questionTools });
      questionTime = Math.max(questionTime, row.finishedAt ?? row.ts);
    }
    const summary = call.executor?.summary;
    const actionType = (call.executor?.dispatched_action ?? call.executor?.action)?.type;
    const action = summary && actionType ? actions.get(call.step_seq ?? undefined)?.find(row =>
      row.text === summary && row.name === actionType && !matchedActions.has(row.id)) : undefined;
    if (action) matchedActions.add(action.id);
    const roundTime = rounds.map(round => rows.get(`round:${round.round_id}`)?.ts).find(ts => ts != null && ts > 0);
    const invocationTime = roundTime ?? call.wall_started_at ?? invocationTools[0]?.ts;
    const ts = Math.max(previousTime, questionTime, plan?.decidedAt ?? action?.ts ?? invocationTime ?? previousTime);
    previousTime = ts;
    return { kind: "role", key: call.call_key, role: call.role, call, ts, plan, action,
      rounds: rounds.filter(round => !claimedRounds.has(round)),
      tools: availableTools.filter(tool => !claimedTools.has(tool)) };
  });
  const questionSteps = questions.map((question): StepEntry => {
    const owner = questionOwners.get(question.id);
    const role = question.role === "planner" || question.role === "executor" || question.role === "reviewer"
      ? question.role : owner?.role;
    const questionTools = owner?.tools ?? (question.invocationId ? [question] : []);
    return { kind: "question", key: question.id, ts: question.ts, role, question,
      rounds: owner?.rounds ?? [], tools: questionTools };
  });
  return [...questionSteps, ...entries].sort((a, b) => a.ts - b.ts)
    .map((entry, index) => ({ ...entry, number: index + 1 }));
}

export function workbenchActionCall(calls: RoleCall[], step: number | null) {
  return step == null ? undefined : [...calls].reverse().find(call => call.step_seq === step &&
    call.role === "executor" && (call.executor?.dispatched_action || call.executor?.action));
}

export type StepFrameSide = "before" | "after";

export function selectWorkbenchStepFrame(before: string | null | undefined, after: string | null | undefined, preferred: StepFrameSide) {
  const comparable = Boolean(before && after && before !== after);
  const side: StepFrameSide = after && (!before || preferred === "after") ? "after" : "before";
  return { side, ref: side === "after" ? after : before, comparable };
}

export function mergeWorkbenchEvents(previous: Map<string, FeedRow>, events: TraceEvent[]): Map<string, FeedRow> {
  const rows = new Map(previous);
  for (const event of events) {
    const p = event.payload;
    const ts = number(event.ts);
    if (event.kind === "agent_llm_round_started" || event.kind === "agent_llm_stream" || event.kind === "agent_llm_round_finished") {
      const round = text(p.round_id);
      if (!round) continue;
      const id = `round:${round}`;
      const before = rows.get(id) as ThinkingRow | undefined;
      const phase = event.kind === "agent_llm_round_finished" ? "finished" :
        p.status === "failed" ? "retrying" :
        event.kind === "agent_llm_round_started" || p.status === "started" ? "started" : "streaming";
      const attempt = number(p.attempt);
      const sequence = number(p.sequence);
      if (before && phase !== "finished" && (before.phase === "finished" || attempt < before.attempt ||
        (attempt === before.attempt && (before.phase === "retrying" || (phase !== "retrying" && sequence <= before.sequence))))) {
        if (ts < before.ts && event.kind === "agent_llm_round_started") rows.set(id, { ...before, ts });
        continue;
      }
      const sameAttempt = !before || !attempt || attempt === before.attempt;
      const usage = p.usage as Record<string, unknown> | undefined;
      rows.set(id, {
        id, kind: "thinking", ts: Math.min(before?.ts ?? ts, ts), phase, attempt, sequence,
        step: event.step_seq ?? before?.step,
        role: text(p.role) || before?.role || "",
        text: phase === "retrying" ? "" : text(p.progress_text).trim() || (sameAttempt ? before?.text : "") || "",
        model: text(p.model) || before?.model || "",
        toolCount: number(p.tool_call_count) || (sameAttempt ? before?.toolCount : 0) || 0,
        latency: number(p.latency_ms) || before?.latency || 0,
        usage: usage ? { input: measured(usage.input_tokens), output: measured(usage.output_tokens),
          cached: measured(usage.cached_read_tokens) } : before?.usage,
      });
    } else if (event.kind === "agent_tool_started" || event.kind === "agent_tool_finished" || event.kind === "agent_tool_failed") {
      const call = text(p.call_id);
      if (!call || !p.name) continue;
      const invocation = text(p.invocation_id);
      const id = toolKey(invocation, call);
      const before = rows.get(id) as ToolRow | undefined;
      const running = event.kind === "agent_tool_started";
      if (running && before) {
        if (ts < before.ts) rows.set(id, { ...before, ts });
        continue;
      }
      rows.set(id, {
        id, ts: Math.min(before?.ts ?? ts, ts), kind: "tool", name: text(p.name),
        callId: call, invocationId: invocation,
        round: measured(p.llm_round_order) ?? (before?.kind === "tool" ? before.round : undefined),
        role: text(p.role) || (before?.kind === "tool" ? before.role : undefined),
        text: text(p.headline) || before?.text,
        decision: text(p.decision) || (before?.kind === "tool" ? before.decision : undefined),
        decidedAt: !running && p.status === "succeeded" && isWorkbenchPlan(text(p.name)) ? ts : undefined,
        finishedAt: !running ? ts : undefined,
        reason: text(p.reason) || (before?.kind === "tool" ? before.reason : undefined),
        roadmap: Array.isArray(p.roadmap) ? strings(p.roadmap) : before?.kind === "tool" ? before.roadmap : undefined,
        lines: Array.isArray(p.lines) ? strings(p.lines) : before?.kind === "tool" ? before.lines : undefined,
        questions: Array.isArray(p.questions) ? p.questions.flatMap(entry => {
          const prompt = text(entry?.prompt);
          return prompt ? [{ prompt, reason: text(entry.reason), options: strings(entry.options) }] : [];
        }) : before?.kind === "tool" ? before.questions : undefined,
        failure: text(p.failure) || undefined,
        status: running ? "running" : p.status === "succeeded" ? "succeeded" : "failed",
        duration: measured(p.elapsed_ms) ?? undefined,
        step: (p.name === "ask_user" ? before?.step : undefined) ?? event.step_seq ?? before?.step,
      });
    } else if (event.kind === "executor_tick" && (p.action_type || p.progress_text)) {
      const id = `action:${event.step_seq}:${ts}`;
      rows.set(id, {
        id, ts, kind: "action", name: text(p.action_type), text: text(p.progress_text),
        status: p.success === true ? "succeeded" : p.success === false ? "failed" : "recorded",
        step: event.step_seq ?? undefined, duration: measured(p.elapsed_ms) ?? undefined,
        stage: text(p.stage_goal) || undefined,
      });
    } else if (event.kind === "system" && p.interaction_id) {
      const id = `human:${text(p.interaction_id)}`;
      rows.set(id, { id, ts, kind: "human", outcome: text(p.outcome) });
    } else if (event.kind === "system" && typeof p.event === "string") {
      const id = `lifecycle:${p.event}:${ts}`;
      rows.set(id, { id, ts, kind: "lifecycle", event: p.event });
    }
  }
  return rows;
}

export function suggestedScreenWidth(total: number, aspect: number, expanded: boolean): number {
  const preferred = expanded ? total * 0.72 :
    aspect < 0.85 ? 360 : aspect < 1.4 ? total * 0.44 : total * 0.56;
  return clampScreenWidth(total, preferred, expanded);
}

export function clampScreenWidth(total: number, width: number, expanded: boolean): number {
  const minExecution = expanded ? 350 : 440;
  return Math.max(280, Math.min(width, total - minExecution - 8));
}
