import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowDown, ArrowRight, Check, ChevronDown, CircleAlert, Clock3, LoaderCircle, MessageCircle, Minus, Pause, Play, UserRound, Wrench } from "lucide-react";
import { Link } from "react-router-dom";
import { HarnessInputTree } from "@/components/HarnessInputTree";
import { WorkbenchRoleMessage } from "@/components/WorkbenchRoleMessage";
import { getArtifactText, getWorkbenchToolDetails, type TaskAdjustment, type WorkbenchTask } from "@/api/client";
import { conversationArtifactQueryKey, visibleArtifactPayload } from "@/lib/agentCalls";
import { t } from "@/lib/locale";
import { taskStatusLabel } from "@/lib/taskLifecycle";
import { workbenchExchanges, workbenchRoles, workbenchStepHeadline, workbenchStepToolRows, workbenchSummaryTool, workbenchToolFields,
  type FeedRow, type ThinkingRow, type ToolRow, type WorkbenchStep, type WorkbenchTool } from "@/lib/workbenchFeed";
import { formatMs } from "@/lib/utils";

const actionLabels: Record<string, string> = {
  launch: "打开应用", tap: "点击", tap_xy: "点击", double_tap: "双击", type: "输入文本",
  replace_text: "替换文本", scroll: "滚动", swipe: "滑动", drag: "拖动", long_press: "长按",
  key: "按键", back: "返回", home: "回到主屏幕", sleep: "等待",
};
export const workbenchActionLabel = (name: string) => t(actionLabels[name] ?? "执行动作");
const toolTypes = new Map([
  ["save_summary", "摘要"], ["submit_executor_step", "动作"], ["observe_screen", "观察屏幕"],
  ["submit_planner_decision", "规划"], ["submit_steering_decision", "调整计划"], ["submit_reviewer_decision", "审查"],
  ["search_installed_apps", "查找应用"], ["ask_user", "向你提问"], ["load_skill", "加载技能"],
  ["read_history", "读取历史"], ["write_note", "记录笔记"], ["read_official_skill", "读取官方技能"],
  ["research_environment", "研究环境"],
]);

export function toolTypeLabel(tool: WorkbenchTool, fallbackDecision?: string) {
  if (tool.name === "submit_executor_step") {
    const decision = tool.decision ?? fallbackDecision;
    if (decision === "review" || decision === "request_review") return t("请求审查");
    if (decision === "replan" || decision === "request_replan") return t("请求重新规划");
  }
  return t(toolTypes.get(tool.name) ?? "工具调用");
}

export function workbenchToolHeadline(tool: WorkbenchTool) {
  return tool.appSearch
    ? t("查找「{value0}」· {value1} 个候选应用", { value0: tool.appSearch.query, value1: tool.appSearch.count })
    : tool.summary || t(toolTypes.get(tool.name) ?? tool.name);
}

export function workbenchConversationSummary(step: WorkbenchStep) {
  if (step.kind === "question") return { title: step.question.questions?.[0]?.prompt, tool: workbenchSummaryTool(step, "") };
  const { call, plan } = step;
  const decision = plan?.decision ?? call.planner?.decision?.decision;
  const goal = call.planner?.plan?.current_stage?.goal || call.planner?.next_subgoal ||
    (decision === "execute" ? plan?.text : undefined);
  const hasGoal = call.role === "planner" && Boolean(goal) && (!decision || decision === "execute");
  const headline = hasGoal ? goal ?? "" : decision === "complete" ? t("确认任务结果") :
    decision === "inconclusive" ? t("任务未完成") :
    decision === "review" ? t("请求审查") :
    workbenchStepHeadline(call) || step.action?.text || "";
  const tool = workbenchSummaryTool(step, headline);
  const title = headline || tool?.summary || (call.executor?.decision === "request_review" ? t("请求审查") :
    call.executor?.decision === "request_replan" ? t("请求重新规划") : undefined);
  return { title, tool, goal: hasGoal ? goal : undefined };
}

const outcomes: Record<string, string> = {
  answered: "已提交回答", confirmed: "已确认操作", declined: "已拒绝操作",
  unable_to_answer: "无法回答", cancel_task: "请求取消任务", pause_task: "请求暂停任务",
};
const lifecycleLabels: Record<string, string> = {
  operator_pause_requested: "已请求暂停", task_paused: "任务已暂停", operator_resume_requested: "已请求恢复",
};

type Message = Exclude<FeedRow, ToolRow>
  | { kind: "adjustment"; id: string; ts: number; adjustment: TaskAdjustment }
  | { kind: "step"; id: string; ts: number; step: WorkbenchStep };

function UserMessage({ children, adjustment, paused = false }: { children: ReactNode; adjustment?: TaskAdjustment; paused?: boolean }) {
  const receipt = adjustment && ({
    accepted: paused ? "已收到，继续后处理" : "已收到",
    applied: "已应用", cancelled: "未应用", follow_up: "已创建后续任务",
  })[adjustment.status];
  return <WorkbenchRoleMessage role={t("你")} roleId="user" side="right" avatar={<UserRound size={16} />}>
    <div className="wb-bubble">{children}</div>
    {receipt && <div className="wb-receipt">
      {t(receipt)}
      {adjustment?.followup_task_id && <Link className="ml-2 text-cyan" to={`/workbench/${encodeURIComponent(adjustment.followup_task_id)}`}>
        {t("打开后续任务")}
      </Link>}
    </div>}
  </WorkbenchRoleMessage>;
}

function ModelArtifact({ taskId, reference, view }: { taskId: string; reference: string; view: "request" | "response" }) {
  const artifact = useQuery({
    queryKey: conversationArtifactQueryKey(taskId, reference),
    queryFn: () => getArtifactText(reference, taskId),
    staleTime: Infinity,
  });
  const request = view === "request";
  const content = artifact.data == null ? undefined : visibleArtifactPayload(artifact.data, view);
  // The corresponding tool cards already show the model's tool calls and their results.
  const response = content != null && typeof content === "object" && "tool_calls" in content
    ? ("content" in content ? content.content : undefined) : content;
  return <div className="wb-model-artifact">
    {artifact.isPending && <p role="status">{t(request ? "正在加载模型输入" : "正在加载模型响应")}</p>}
    {artifact.isError && <p role="alert">{t(request ? "无法加载模型输入" : "无法加载模型响应")}</p>}
    {artifact.isSuccess && <HarnessInputTree value={request ? content : response ?? t("未记录模型文本")}
      label={t(request ? "模型输入" : "模型响应")} />}
  </div>;
}

const savedArtifact = (reference?: string | null) => reference && !reference.startsWith("sha256:") ? reference : undefined;

function ToolCallDetails({ taskId, tool, showStatus }: { taskId: string; tool: WorkbenchTool; showStatus: boolean }) {
  const details = useQuery({
    queryKey: ["workbench-tool", taskId, tool.invocationId, tool.callId, tool.status],
    queryFn: ({ signal }) => getWorkbenchToolDetails(taskId, tool.invocationId, tool.callId, signal),
    staleTime: Infinity,
  });
  const fields = details.data && workbenchToolFields(details.data);
  return <div className="wb-tool-details">
    <div className="wb-tool-details-name">
      <span className="wb-tool-details-label"><Wrench size={14} aria-hidden />{t("工具调用")}</span>
      <code>{tool.name}</code>
      {showStatus && <StepStatus state={toolStatus(tool)} />}
    </div>
    {details.isPending && <p role="status">{t("正在加载工具记录")}</p>}
    {details.isError && <p role="alert">{t("无法加载工具记录")}</p>}
    {!details.isPending && !fields?.length && tool.feedback && <p>{tool.feedback}</p>}
    {fields && fields.length > 0 && <HarnessInputTree value={fields} />}
  </div>;
}

const stepStatuses = {
  succeeded: { label: "成功", icon: Check },
  failed: { label: "失败", icon: CircleAlert },
  uncertain: { label: "结果待确认", icon: CircleAlert },
  running: { label: "执行中", icon: Clock3 },
  recorded: { label: "已记录", icon: Minus },
} as const;

function toolStatus(tool: WorkbenchTool): keyof typeof stepStatuses {
  if (tool.status === "started" || tool.status === "running") return "running";
  if (tool.status === "succeeded" || tool.status === "recorded") return tool.status;
  return "failed";
}

function StepStatus({ state, id, receipt = false, duration }: {
  state: keyof typeof stepStatuses; id?: string; receipt?: boolean; duration?: number;
}) {
  const { label, icon: Icon } = stepStatuses[state];
  return <span id={id} className="wb-step-status" data-status={state}>
    <Icon size={13} aria-hidden />
    <span>{receipt && `${t("设备回执")} · `}{t(label)}</span>
    {duration != null && <span className="wb-row-duration">{formatMs(duration)}</span>}
  </span>;
}

function Plan({ reason, roadmap }: { reason?: string; roadmap: string[] }) {
  if (!reason && !roadmap.length) return null;
  return <article className="wb-plan">
    {reason && <div className="wb-plan-note">
      <h4>{t("规划理由")}</h4>
      <p>{reason}</p>
    </div>}
    {roadmap.length > 0 && <div className="wb-plan-note">
      <h4>{t("后续计划")}</h4>
      <ul>{roadmap.map((item, index) => <li key={index}>{item}</li>)}</ul>
    </div>}
  </article>;
}

function Question({ row, promptInSummary }: {
  row: Extract<WorkbenchStep, { kind: "question" }>["question"]; promptInSummary: boolean;
}) {
  const questions = row.questions ?? [];
  const [first] = questions;
  if (promptInSummary && questions.length === 1 && (!first.reason || first.reason === first.prompt) && !first.options.length)
    return null;
  return <article className="wb-question">
    {questions.map(({ prompt, reason, options }, index) => <div className="wb-question-body" key={index}>
      {(!promptInSummary || index > 0) && <p className="wb-question-prompt">{prompt}</p>}
      {reason && reason !== prompt && <p className="wb-question-reason">{reason}</p>}
      {options.length > 0 && <ul>{options.map((option, i) => <li key={i}>{option}</li>)}</ul>}
    </div>)}
  </article>;
}

function LiveModelOutput({ row }: { row: ThinkingRow }) {
  return <div className="wb-model-pending" data-live-round={row.id}>
    <div className="wb-model-output-status" role="status">
      <LoaderCircle size={15} className="motion-safe:animate-spin" aria-hidden />
      {t(row.phase === "retrying" ? "等待模型重试" : row.text ? "正在生成" : "正在等待模型输出")}
    </div>
    {row.text && <p className="wb-model-output-text">{row.text}</p>}
  </div>;
}

function Progress({ row }: { row: ThinkingRow }) {
  return <details className="wb-disclosure wb-progress">
    <summary><ChevronDown size={14} aria-hidden />{t("模型进展")}</summary>
    <p>{row.text}</p>
  </details>;
}

type Exchange = ReturnType<typeof workbenchExchanges>[number];

function StepDetails({ taskId, exchanges, rows, tool, detail, showToolStatus = false }: {
  taskId: string; exchanges: Exchange[]; rows: Map<string, FeedRow>;
  tool?: WorkbenchTool; detail?: ReactNode; showToolStatus?: boolean;
}) {
  const panels = exchanges.map(({ key, round, tools }) => {
    const call = tool && tools.includes(tool) ? tool : undefined;
    if (tools.length && !call) return null;
    const row = round && rows.get(`round:${round.round_id}`);
    const request = savedArtifact(round?.request_ref);
    const response = round?.response_content_count !== 0 && savedArtifact(round?.response_ref);
    const progress = !response && row?.kind === "thinking" && row.phase === "finished" && row.text ? row : undefined;
    if (!request && !response && !progress && !call) return null;
    return <div className="wb-model-exchange" data-round={round?.order} key={key}>
      {(response || progress || call) && <section className="wb-exchange-output">
        <h3>{t("输出")}</h3>
        {response && <ModelArtifact taskId={taskId} reference={response} view="response" />}
        {progress && <Progress row={progress} />}
        {call && detail}
        {call && <ToolCallDetails taskId={taskId} tool={call} showStatus={showToolStatus} />}
      </section>}
      {request && <section className="wb-exchange-input">
        <h3>{t("输入")}</h3>
        <ModelArtifact taskId={taskId} reference={request} view="request" />
      </section>}
    </div>;
  });
  if (!detail && !panels.some(Boolean)) return null;
  return <div className="wb-inline-step" data-selected-step>
    {!tool && detail}
    {panels}
  </div>;
}

function ToolCallRow({ taskId, tool, exchange, rows, role, substep, substepKey, selected, onClose }: {
  taskId: string; tool: WorkbenchTool; exchange: Exchange; rows: Map<string, FeedRow>; role: string;
  substep?: string; substepKey?: string; selected: boolean; onClose: () => void;
}) {
  const [open, setOpen] = useState(false);
  const details = useRef<HTMLDetailsElement>(null);
  useLayoutEffect(() => {
    if (selected && details.current) details.current.open = true;
  }, [selected]);
  return <WorkbenchRoleMessage role={role} caption={`${role} · ${toolTypeLabel(tool)}`}>
    <details className="wb-tool-call" ref={details} onToggle={event => {
      const expanded = event.currentTarget.open;
      setOpen(expanded);
      if (selected && !expanded) onClose();
    }}>
      <summary className="wb-feed-step" data-tool-name={tool.name} data-substep-key={substepKey} title={tool.name}>
        {substep && <span className="wb-step-number">{substep}</span>}
        <span className="wb-row-title">{workbenchToolHeadline(tool)}</span>
        <StepStatus state={toolStatus(tool)} />
        <ChevronDown className="wb-action-arrow" size={15} aria-hidden />
      </summary>
      {open && <StepDetails taskId={taskId} exchanges={[exchange]} rows={rows} tool={tool} />}
    </details>
  </WorkbenchRoleMessage>;
}

function StepRow({ taskId, row, title, tool, selected, selectedToolKey, onStep, onCloseSubstep, rows, activeRoundId, detail, preview }: {
  taskId: string; row: WorkbenchStep; title?: string; tool?: WorkbenchTool; selected: boolean;
  selectedToolKey?: string; onCloseSubstep: () => void; rows: Map<string, FeedRow>; activeRoundId?: string;
  onStep: (key: string, button: HTMLButtonElement) => void; detail?: ReactNode; preview?: ReactNode;
}) {
  const statusId = useId();
  const executor = row.kind === "role" ? row.call.executor : undefined;
  const action = row.kind === "role" ? row.action : undefined;
  const result = executor?.dispatched_action || executor?.action ? executor.action_result : undefined;
  const role = row.role ? workbenchRoles[row.role] : "ClickClick";
  const effect = result?.receipt?.effect_outcome;
  const uncertain = effect === "unknown" || effect === "timeout";
  const statusKey = result?.success === false || effect === "failed" || effect === "suppressed" ? "failed"
    : result?.success === true ? "succeeded" : action?.status ?? "recorded";
  const hasReceipt = Boolean(result || action?.name);
  const status = hasReceipt ? (uncertain ? "uncertain" : statusKey) : tool && toolStatus(tool);
  const type = tool ? toolTypeLabel(tool, executor?.decision) : row.kind === "question" ? t("向你提问") : undefined;
  const exchanges = workbenchExchanges(row.rounds, row.tools);
  const toolRows = workbenchStepToolRows(row, exchanges);
  const summarySelected = selected && (selectedToolKey == null || toolRows.some(item => item.call === tool && item.key === selectedToolKey));
  const caption = type ? `${role} · ${type}` : role;
  const active = activeRoundId && row.rounds.some(round => `round:${round.round_id}` === activeRoundId)
    ? rows.get(activeRoundId) : undefined;
  const liveRound = active?.kind === "thinking" ? active : undefined;
  const summaryRow = (key: string, substep?: string) => <WorkbenchRoleMessage key={key} role={role} caption={caption}>
    <button type="button" className="wb-feed-step" aria-expanded={summarySelected} data-step-key={row.key} data-tool-name={tool?.name}
      data-substep-key={substep ? key : undefined}
      aria-label={`${t("第 {value0} 步", { value0: substep ?? row.number })} · ${caption} · ${title || tool?.name || t("未记录模型文本")}`}
      aria-describedby={status ? statusId : undefined}
      onClick={event => onStep(row.key, event.currentTarget)}>
      <span className="wb-step-number" aria-hidden="true">{substep ?? row.number}</span>
      {row.kind === "question" && <MessageCircle size={14} aria-hidden />}
      {title || !tool ? <span className="wb-row-title" title={title}>{title || t("未记录模型文本")}</span> : <code>{tool.name}</code>}
      {status && <StepStatus id={statusId} state={status} receipt={hasReceipt} duration={hasReceipt ? action?.duration : undefined} />}
      <ChevronDown className="wb-action-arrow" size={15} aria-hidden />
    </button>
    {preview}
    {summarySelected && <StepDetails taskId={taskId} exchanges={exchanges} rows={rows} tool={tool} detail={detail} showToolStatus={hasReceipt} />}
  </WorkbenchRoleMessage>;
  return <div className="wb-step-item">
    <div className="wb-step-calls">
      {!tool && (liveRound && !title ? <WorkbenchRoleMessage role={role}><LiveModelOutput row={liveRound} /></WorkbenchRoleMessage> : summaryRow(row.key))}
      {toolRows.map(({ call, exchange, key, substep }) => {
        if (call === tool) return summaryRow(key, substep);
        return <ToolCallRow key={key} taskId={taskId} tool={call} exchange={exchange} rows={rows}
          role={role} substep={substep} substepKey={substep ? key : undefined}
          selected={selected && selectedToolKey === key} onClose={onCloseSubstep} />;
      })}
    </div>
    {liveRound && (tool || title) && <WorkbenchRoleMessage role={role}><LiveModelOutput row={liveRound} /></WorkbenchRoleMessage>}
  </div>;
}

export function WorkbenchFeed({ task, steps, rows, connection, renderQuestion, onStep, onCloseSubstep, onViewScriptProgress, selectedStep, selectedToolKey, jumpRequest, stepDetail }: {
  task: WorkbenchTask; steps: WorkbenchStep[]; rows: Map<string, FeedRow>; connection: string;
  renderQuestion?: (fallback?: ReactNode) => ReactNode;
  onStep: (key: string) => void;
  onCloseSubstep: () => void;
  onViewScriptProgress?: () => void;
  selectedStep: string | null; selectedToolKey?: string; jumpRequest: object | null; stepDetail?: ReactNode;
}) {
  const scroll = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const [atEnd, setAtEnd] = useState(true);
  useEffect(() => {
    const element = content.current;
    if (!element) return;
    const resize = new ResizeObserver(() => {
      if (follow.current && scroll.current?.clientHeight) scroll.current.scrollTop = scroll.current.scrollHeight;
    });
    resize.observe(element);
    return () => resize.disconnect();
  }, []);

  const replay = new Map(rows);
  for (const reply of task.human_replies ?? []) {
    const id = `human:${reply.interaction_id}`;
    replay.set(id, { kind: "human", id, ts: reply.ts, outcome: reply.outcome, answers: reply.answers });
  }
  const eventTime = (row: FeedRow | Extract<Message, { kind: "adjustment" }>) =>
    row.kind === "tool" ? row.decidedAt ?? row.ts : row.ts;
  const ordered = [...replay.values(), ...task.adjustments.map(adjustment =>
    ({ kind: "adjustment" as const, id: `instruction:${adjustment.revision}`, ts: adjustment.created_at, adjustment }))]
    .sort((a, b) => eventTime(a) - eventTime(b));
  const live = task.status === "running" || task.status === "pausing";
  const lastRound = [...ordered].reverse().find(row => row.kind === "thinking");
  const activeRoundId = live && lastRound?.phase !== "finished" ? lastRound?.id : undefined;
  const latestQuestion = renderQuestion ? [...steps].reverse().find(step =>
    step.kind === "question" && step.question.status === "running") : undefined;
  const chosenStep = steps.find(step => step.key === selectedStep);
  const selectedRegion = useRef<HTMLDivElement>(null);
  const previousStep = useRef<{ key: string; toolKey?: string }>();
  const handledJump = useRef<{ request: object; anchor: HTMLElement }>();
  const clickedStep = useRef<{ button: HTMLButtonElement; top: number }>();
  const toggleStep = (step: string, button: HTMLButtonElement) => {
    follow.current = false;
    clickedStep.current = { button, top: button.getBoundingClientRect().top };
    onStep(step);
  };
  useLayoutEffect(() => {
    const previous = previousStep.current;
    previousStep.current = selectedStep == null ? undefined : { key: selectedStep, toolKey: selectedToolKey };
    const pane = scroll.current;
    if (!pane) return;
    const clicked = clickedStep.current;
    clickedStep.current = undefined;
    // Closing a previous detail above the clicked row can move that row up.
    if (clicked?.button.isConnected) {
      pane.scrollTop += clicked.button.getBoundingClientRect().top - clicked.top;
    }
    if (selectedStep == null) {
      if (previous) {
        const selector = previous.toolKey ? `[data-substep-key="${CSS.escape(previous.toolKey)}"]` : `[data-step-key="${CSS.escape(previous.key)}"]`;
        pane.querySelector<HTMLElement>(selector)?.focus({ preventScroll: true });
      }
      return;
    }
    if (!jumpRequest) return;
    const exchange = selectedRegion.current;
    const anchor = exchange?.querySelector<HTMLElement>(selectedToolKey
      ? `[data-substep-key="${CSS.escape(selectedToolKey)}"]` : "[data-step-key]");
    if (!anchor || (handledJump.current?.request === jumpRequest && handledJump.current.anchor === anchor)) return;
    handledJump.current = { request: jumpRequest, anchor };
    follow.current = false;
    const anchorTop = anchor.getBoundingClientRect().top;
    const exchangeTop = (selectedToolKey ? anchor.closest(".wb-step-message") : exchange)?.getBoundingClientRect().top ?? anchorTop;
    const top = anchorTop - exchangeTop < pane.clientHeight * 0.4 ? exchangeTop : anchorTop;
    pane.scrollTop += top - pane.getBoundingClientRect().top - 12;
    anchor.focus({ preventScroll: true });
  }, [selectedStep, selectedToolKey, chosenStep, jumpRequest]);

  const messages: Message[] = steps.map(step => ({ kind: "step", id: step.key, ts: step.ts, step }));
  const displayedRounds = new Set(steps.flatMap(step => step.rounds.map(round => `round:${round.round_id}`)));
  for (const row of ordered) {
    if (row.kind === "action" || row.kind === "tool") continue;
    if (row.kind === "thinking" && (displayedRounds.has(row.id) ||
      (!row.text && row.id !== activeRoundId))) continue;
    if (row.kind === "lifecycle" && !lifecycleLabels[row.event]) continue;
    messages.push(row);
  }
  messages.sort((a, b) => a.ts - b.ts);
  return <>
    {connection === "retrying" && live && <div className="wb-flow-notice" role="status">{t("正在重连执行流")}</div>}
    <div className="wb-scroll" ref={scroll} tabIndex={0} aria-label={t("任务对话")} onScroll={event => {
      const el = event.currentTarget;
      const bottom = el.scrollHeight - el.clientHeight - el.scrollTop < 40;
      if (selectedStep == null) follow.current = bottom;
      setAtEnd(bottom);
    }}>
      <div className="wb-feed" ref={content}>
        <UserMessage>{task.instruction}</UserMessage>
        {!messages.length && task.status === "queued" && <p className="wb-tool-text">{t("等待任务开始")}</p>}
        {!messages.length && task.status === "running" && <p className="wb-tool-text" role="status">{t("任务已派发，正在等待首条执行记录")}</p>}
        {messages.map(row => {
          switch (row.kind) {
            case "adjustment":
              return <UserMessage key={row.id} adjustment={row.adjustment} paused={task.status === "paused" || task.status === "pausing"}>
                {row.adjustment.instruction}
              </UserMessage>;
            case "human":
              return <UserMessage key={row.id}>{row.answers?.length ? row.answers.join("\n") : t(outcomes[row.outcome] || "已收到用户回复")}</UserMessage>;
            case "thinking":
              return row.id === activeRoundId ? <WorkbenchRoleMessage key={row.id}
                role={workbenchRoles[row.role as keyof typeof workbenchRoles] ?? "ClickClick"}>
                <LiveModelOutput row={row} />
              </WorkbenchRoleMessage> : <Progress key={row.id} row={row} />;
            case "lifecycle": {
              const Icon = row.event === "operator_resume_requested" ? Play : Pause;
              return <div key={row.id} className="wb-event-label"><Icon size={14} aria-hidden />{t(lifecycleLabels[row.event])}</div>;
            }
            case "step": {
              const step = row.step;
              const selected = step.key === selectedStep;
              const { title, tool, goal } = workbenchConversationSummary(step);
              if (step.kind === "question") {
                const pending = step === latestQuestion;
                const prompt = pending ? undefined : title;
                const fallback = <Question row={step.question} promptInSummary={Boolean(prompt)} />;
                return <div className="wb-exchange wb-step-exchange" data-role={step.role ?? "system"}
                  key={step.key} ref={selected ? selectedRegion : undefined}>
                  <StepRow taskId={task.id} row={step} rows={rows} activeRoundId={activeRoundId} title={prompt || t("向你提问")}
                    tool={tool} selected={selected} selectedToolKey={selectedToolKey} onStep={toggleStep} onCloseSubstep={onCloseSubstep}
                    preview={pending && renderQuestion ? renderQuestion(fallback) : fallback} />
                </div>;
              }
              const { call, plan } = step;
              const reason = call.planner?.reason || plan?.reason;
              const planDetail = goal && <Plan reason={reason === goal ? undefined : reason}
                roadmap={plan?.roadmap ?? plan?.lines ?? call.planner?.plan?.assumption_roadmap ?? []} />;
              return <div className="wb-exchange wb-step-exchange" data-role={call.role} key={row.id} ref={selected ? selectedRegion : undefined}>
                <StepRow taskId={task.id} row={step} rows={rows} activeRoundId={activeRoundId} title={title} tool={tool}
                  selected={selected} selectedToolKey={selectedToolKey} onStep={toggleStep} onCloseSubstep={onCloseSubstep}
                  detail={goal ? planDetail : selected && (call.executor?.action || call.executor?.dispatched_action) ? stepDetail : undefined} />
              </div>;
            }
          }
        })}
        {!latestQuestion && renderQuestion?.()}
        {task.status === "waiting_for_input" && !renderQuestion && <p className="wb-waiting" role="status">{t("等待你回复或修改任务")}</p>}
        {["succeeded", "failed", "cancelled"].includes(task.status) && <div className="wb-exchange">
          <article className="wb-result" data-status={task.status}>
            <header className="wb-event-label">
              {task.status === "succeeded" ? <Check size={16} aria-hidden /> : <CircleAlert size={16} aria-hidden />}
              {t(task.status === "succeeded" ? "任务结果" : task.status === "failed" ? "任务未完成" : "任务已取消")}
            </header>
            <p>{(task.status === "succeeded" ? task.result : task.failure_reason?.replace(/^[a-z][a-z0-9_]+:\s*/i, "")) || t(taskStatusLabel[task.status])}</p>
          </article>
          {onViewScriptProgress && <button type="button" className="wb-button wb-result-script-link" onClick={onViewScriptProgress}>
            {t("查看脚本录制进展")}<ArrowRight size={15} aria-hidden />
          </button>}
        </div>}
      </div>
    </div>
    {!atEnd && <button type="button" className="wb-button wb-jump" onClick={() => {
      follow.current = true;
      if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight;
      setAtEnd(true);
    }}><ArrowDown size={14} aria-hidden />{t("回到最新")}</button>}
  </>;
}
