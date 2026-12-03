import assert from "node:assert/strict";
import test from "node:test";
import type { RoleCall, TraceEvent } from "../src/api/types.ts";
import { mergeWorkbenchEvents, selectWorkbenchStepFrame, suggestedScreenWidth, workbenchActionCall, workbenchExchanges,
  workbenchSteps, workbenchSummaryTool, workbenchToolFields, type FeedRow, type WorkbenchStep } from "../src/lib/workbenchFeed.ts";

function event(kind: TraceEvent["kind"], ts: number, payload: TraceEvent["payload"]): TraceEvent {
  return { task_id: "task", kind, level: "INFO", message: "", ts, payload };
}

test("workbench replays durable calls without reopening finished tools or thinking", () => {
  const round = { round_id: "inv:round:1", role: "planner" };
  const tool = { call_id: "call", invocation_id: "inv", name: "submit_planner_decision" };
  const start = event("agent_llm_round_started", 1, round);
  const stream = event("agent_llm_stream", 2, { ...round, attempt: 1, sequence: 1, progress_text: "Checking" });
  const latest = event("agent_llm_stream", 3, { ...round, attempt: 1, sequence: 2, progress_text: "Checking dates" });
  const finish = event("agent_llm_round_finished", 4, { ...round, progress_text: "Checked dates" });
  const started = event("agent_tool_started", 5, tool);
  const finished = event("agent_tool_finished", 6, { ...tool, status: "succeeded" });
  let rows = mergeWorkbenchEvents(new Map<string, FeedRow>(), [start, latest, stream]);
  const activeRound = rows.get("round:inv:round:1");
  assert.equal(activeRound?.kind, "thinking");
  assert.equal(activeRound.text, "Checking dates");
  rows = mergeWorkbenchEvents(rows, [finish, finished, start, stream, started]);
  assert.equal(rows.size, 2);
  const finishedRound = rows.get("round:inv:round:1");
  const finishedTool = rows.get("tool:inv:call");
  assert.equal(finishedRound?.kind, "thinking");
  assert.equal(finishedRound.text, "Checked dates");
  assert.equal(finishedTool?.kind, "tool");
  assert.equal(finishedTool.ts, 5);
  assert.equal(finishedTool.decidedAt, 6);
  assert.equal(finishedTool.status, "succeeded");
});

test("an action selects Executor evidence even when a later Planner decision shares its step number", () => {
  const executor: RoleCall = { call_key: "executor", role: "executor", step_seq: 3,
    executor: { kind: "executor_tick", action: { type: "scroll" } } };
  const planner: RoleCall = { call_key: "planner", role: "planner", step_seq: 3 };
  assert.equal(workbenchActionCall([executor, planner], 3), executor);
  assert.equal(workbenchActionCall([planner], 3), undefined);
});

test("live workbench output clears failed attempts and keeps the completed format after late chunks", () => {
  const round = { round_id: "round", role: "executor" };
  const first = event("agent_llm_stream", 1, { ...round, attempt: 1, sequence: 1, progress_text: "Partial" });
  const failed = event("agent_llm_stream", 2, { ...round, attempt: 1, sequence: -1, status: "failed" });
  let rows = mergeWorkbenchEvents(new Map(), [first, failed, first]);
  assert.equal(rows.get("round:round")?.text, "");
  const retry = event("agent_llm_stream", 3, { ...round, attempt: 2, sequence: 0, status: "started" });
  const retryText = event("agent_llm_stream", 4, { ...round, attempt: 2, sequence: 1, progress_text: "New attempt" });
  rows = mergeWorkbenchEvents(rows, [retry, retryText, failed]);
  assert.equal(rows.get("round:round")?.text, "New attempt");
  const done = event("agent_llm_round_finished", 5, { ...round, progress_text: "Final result" });
  rows = mergeWorkbenchEvents(rows, [done, retryText]);
  const completed = rows.get("round:round");
  assert.equal(completed?.kind, "thinking");
  assert.equal(completed.phase, "finished");
  assert.equal(completed.text, "Final result");
});

test("the conversation counts role invocations in timeline order, including calls at the same runtime position", () => {
  const calls: RoleCall[] = [
    { call_key: "plan-1", role: "planner", step_seq: 0, wall_started_at: 10 },
    { call_key: "action", role: "executor", step_seq: 1, wall_started_at: 20,
      executor: { kind: "executor_tick", summary: "Open the report", action: { type: "launch" } } },
    { call_key: "plan-2", role: "planner", step_seq: 1, wall_started_at: 40 },
    { call_key: "handoff", role: "executor", step_seq: 1, wall_started_at: 50,
      executor: { kind: "executor_tick", decision: "request_review" } },
    { call_key: "review", role: "reviewer", step_seq: 1, wall_started_at: 60 },
    { call_key: "review-retry", role: "reviewer", step_seq: 1, wall_started_at: 70 },
  ];
  const rows = mergeWorkbenchEvents(new Map(), [
    event("agent_tool_finished", 25, { call_id: "one", invocation_id: "action", name: "get_observation", status: "succeeded" }),
    event("agent_tool_finished", 26, { call_id: "two", invocation_id: "action", name: "submit_executor_step", status: "succeeded" }),
    { ...event("executor_tick", 30, { action_type: "launch", progress_text: "Open the report" }), step_seq: 1 },
  ]);
  assert.deepEqual(workbenchSteps(calls, rows).map(step =>
    [step.key, step.number, step.ts, step.kind === "role" ? step.action?.name : undefined]), [
    ["plan-1", 1, 10, undefined],
    ["action", 2, 30, "launch"],
    ["plan-2", 3, 40, undefined],
    ["handoff", 4, 50, undefined],
    ["review", 5, 60, undefined],
    ["review-retry", 6, 70, undefined],
  ]);
});

test("a live question keeps its numbered position after the reply and owns only its own tool call", () => {
  const ask = { call_id: "ask", invocation_id: "inv", name: "ask_user", role: "planner",
    questions: [{ prompt: "Which app?", options: ["Browser", "Pause"] }] };
  const started = mergeWorkbenchEvents(new Map(), [
    { ...event("agent_tool_started", 10, ask), step_seq: 1 },
  ]);
  assert.deepEqual(workbenchSteps([], started).map(step => [step.key, step.number, step.kind]), [
    ["tool:inv:ask", 1, "question"],
  ]);
  const completed = mergeWorkbenchEvents(started, [
    { ...event("agent_tool_finished", 20, { ...ask, status: "succeeded" }), step_seq: 2 },
    event("agent_tool_finished", 25, { call_id: "plan", invocation_id: "inv", name: "submit_planner_decision", status: "succeeded" }),
    event("agent_tool_failed", 27, { ...ask, call_id: "rejected", status: "failed" }),
  ]);
  const call: RoleCall = { call_key: "plan", role: "planner", step_seq: 2, wall_started_at: 5,
    planner: { kind: "planner_decision", tool_calls: [
      { call_id: "ask", invocation_id: "inv", name: "ask_user", role: "planner", order: 1, llm_round_order: 1,
        category: "knowledge", status: "succeeded", arguments: {} },
    ] } };
  const steps = workbenchSteps([call], completed);
  assert.deepEqual(steps.map(step => [step.kind, step.number, step.ts, step.tools.map(tool => tool.callId)]), [
    ["question", 1, 10, ["ask"]],
    ["role", 2, 25, ["plan", "rejected"]],
  ]);
  assert.equal(steps[0].kind === "question" && steps[0].question.step, 1);
  assert.equal(steps[0].tools[0].round, 1);
});

test("a question and its continuation keep each model input paired with its own tool output", () => {
  const round = (order: number) => ({ round_id: `round-${order}`, invocation_id: "inv", role: "planner" as const,
    order, stop_reason: "tool_calls", latency_ms: 0, usage: {}, message_count: 1, image_count: 0,
    stable_prefix_hash: "", tool_catalog_hash: "", request_ref: `llm/request-${order}.json` });
  const rows = mergeWorkbenchEvents(new Map(), [
    event("agent_tool_finished", 5, { invocation_id: "inv", call_id: "search", name: "search", llm_round_order: 1, status: "succeeded" }),
    event("agent_tool_started", 10, {
      invocation_id: "inv", call_id: "ask", name: "ask_user", llm_round_order: 2,
      questions: [{ prompt: "Which app?", options: ["Browser"] }],
    }),
    event("agent_tool_finished", 30, { invocation_id: "inv", call_id: "retry", name: "submit_planner_decision", llm_round_order: 3, status: "failed" }),
    event("agent_tool_finished", 40, { invocation_id: "inv", call_id: "plan", name: "submit_planner_decision", llm_round_order: 4, status: "succeeded" }),
    event("agent_tool_finished", 41, { invocation_id: "inv", call_id: "legacy", name: "observe", status: "succeeded" }),
  ]);
  const call: RoleCall = { call_key: "plan", role: "planner", step_seq: 2,
    planner: { kind: "planner_decision", agent_rounds: [1, 2, 3, 4].map(round) } };
  const steps = workbenchSteps([call], rows);
  assert.deepEqual(steps.map(step => workbenchExchanges(step.rounds, step.tools).map(exchange =>
    [exchange.round?.request_ref, exchange.tools.map(tool => tool.callId)])), [
    [["llm/request-1.json", ["search"]], ["llm/request-2.json", ["ask"]]],
    [["llm/request-3.json", ["retry"]], ["llm/request-4.json", ["plan"]], [undefined, ["legacy"]]],
  ]);
});

test("an action defaults to its after frame and only offers comparison for two distinct frames", () => {
  assert.deepEqual(selectWorkbenchStepFrame("before", "after", "after"), { side: "after", ref: "after", comparable: true });
  assert.deepEqual(selectWorkbenchStepFrame("before", "after", "before"), { side: "before", ref: "before", comparable: true });
  assert.deepEqual(selectWorkbenchStepFrame("only", null, "after"), { side: "before", ref: "only", comparable: false });
  assert.deepEqual(selectWorkbenchStepFrame("same", "same", "after"), { side: "after", ref: "same", comparable: false });
});

test("preview width follows image aspect ratio and preserves space for the composer", () => {
  assert.equal(suggestedScreenWidth(1440, 9 / 20, false), 360);
  assert.equal(Math.round(suggestedScreenWidth(1440, 16 / 9, false)), 806);
  assert.equal(suggestedScreenWidth(1000, 16 / 9, false), 552);
  assert.equal(suggestedScreenWidth(1000, 16 / 9, true), 642);
});

test("workbench keeps the plan goal separate from its rationale and tentative outcomes", () => {
  const call = { call_id: "plan", invocation_id: "inv", name: "submit_planner_decision" };
  const rows = mergeWorkbenchEvents(new Map(), [
    event("agent_tool_started", 1, { ...call, headline: "Open the report", decision: "execute",
      reason: "The report is available in the browser", roadmap: ["Verify the date"] }),
    event("agent_tool_finished", 2, { ...call, status: "succeeded" }),
  ]);
  const plan = rows.get("tool:inv:plan");
  assert.equal(plan?.kind, "tool");
  assert.equal(plan.text, "Open the report");
  assert.equal(plan.decision, "execute");
  assert.equal(plan.reason, "The report is available in the browser");
  assert.deepEqual(plan.roadmap, ["Verify the date"]);
});

test("an action summary is attached to the accepted submission in its own model round", () => {
  const call: RoleCall = { call_key: "action", role: "executor", step_seq: 1 };
  const step: WorkbenchStep = { kind: "role", role: "executor", call, key: call.call_key, ts: 0, number: 1,
    rounds: [], tools: [
      { callId: "a", invocationId: "inv", name: "submit_executor_step", status: "failed", round: 1, summary: "Click search" },
      { callId: "b", invocationId: "inv", name: "submit_executor_step", status: "succeeded", round: 2, summary: "Click search" },
      { callId: "c", invocationId: "inv", name: "save_summary", status: "succeeded", round: 2 },
    ] };
  assert.equal(workbenchSummaryTool(step, "Click search")?.callId, "b");
  assert.equal(workbenchSummaryTool({ ...step, tools: [step.tools[2]] }, "Click search"), undefined);
  assert.equal(workbenchSummaryTool({ ...step, tools: [step.tools[2]] }, "")?.name, "save_summary");
});

test("tool details expose meaningful fields directly and keep explicit zero and false", () => {
  assert.deepEqual(workbenchToolFields({ arguments: { summary: "Click search", action: { type: "tap" }, elapsed: 7 },
    result: { status: "succeeded", summary: "", data: { matches: [] }, evidence: null, evidence_refs: [],
      attachments: [], provider_status: null, error: null, changed: false, elapsed: 0 },
    summary: null, error: null }), [
    { name: "summary", message: "Click search" }, { name: "action", message: { type: "tap" } },
    { name: "elapsed", message: 7 }, { name: "data", message: { matches: [] } },
    { name: "changed", message: false }, { name: "result.elapsed", message: 0 },
  ]);
});
