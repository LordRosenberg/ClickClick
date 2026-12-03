import { useMemo, useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { Activity, ChevronLeft, ChevronRight, History, ListOrdered, Plus } from "lucide-react";
import { getTaskPage } from "@/api/client";
import type { RoleCall, TaskTimeline } from "@/api/types";
import { toolTypeLabel, workbenchActionLabel, workbenchConversationSummary, workbenchToolHeadline } from "@/components/WorkbenchFeed";
import { StepInspector } from "@/components/StepInspector";
import { WorkbenchRoleDisclosure } from "@/components/WorkbenchRoleMessage";
import type { WorkbenchObservation } from "@/components/WorkbenchScreen";
import { aggregateCallMetrics } from "@/lib/expandRoleCalls";
import { resolveObservationImage } from "@/lib/observationImage";
import type { ConversationVisual } from "@/lib/agentCalls";
import { taskStatusLabel } from "@/lib/taskLifecycle";
import { workbenchRoles, workbenchStepHeadline, workbenchStepToolRows, type WorkbenchStep } from "@/lib/workbenchFeed";
import { formatMs } from "@/lib/utils";
import { t } from "@/lib/locale";
import { useTaskTimeline } from "@/state/useTaskTimeline";

const historyPageSize = 20;

export function WorkbenchHistory({ taskId }: { taskId?: string }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedPage = Number(searchParams.get("historyPage") ?? 1);
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1;
  const history = useQuery({
    queryKey: ["tasks", "page", "all", page, historyPageSize],
    queryFn: () => getTaskPage(page, historyPageSize),
    placeholderData: keepPreviousData,
    refetchInterval: query => query.state.data?.indexing ? 1500 : 5000,
  });
  const data = history.isPlaceholderData ? undefined : history.data;
  const currentPage = data?.page ?? page;
  const totalPages = Math.max(1, Math.ceil((history.data?.total ?? 0) / historyPageSize));
  const showPagination = totalPages > 1 || page > 1;
  const taskSearch = currentPage > 1 ? `?historyPage=${currentPage}` : "";

  function goToPage(nextPage: number) {
    const nextParams = new URLSearchParams(searchParams);
    if (nextPage === 1) nextParams.delete("historyPage");
    else nextParams.set("historyPage", String(nextPage));
    setSearchParams(nextParams, { preventScrollReset: true });
  }

  return <>
    <div className="flex items-center justify-between gap-1">
      <h2 className="text-sm font-semibold">{t("任务列表")}</h2>
      <Link to="/workbench" className="wb-button"><Plus size={14} />{t("新任务")}</Link>
    </div>
    <nav key={page} className="wb-history-list" aria-label={t("任务历史")}>
      {(history.isPending || history.isPlaceholderData) && <p className="text-xs text-text-mute">{t("正在加载任务")}</p>}
      {history.isError && <p className="text-xs text-err" role="alert">{t("无法加载任务")}</p>}
      {data?.indexing && <p className="text-xs text-text-mute">{t("正在索引历史任务 · 已发现 {value0} 条", { value0: data.total })}</p>}
      {data?.index_error && <p className="text-xs text-err" role="alert">{t("历史任务索引暂不可用，稍后重试。")}</p>}
      {data?.total === 0 && !data.indexing && !data.index_error && <p className="text-xs text-text-mute">{t("暂无任务")}</p>}
      {data?.items.map(task => <Link key={task.id} to={`/tasks/${encodeURIComponent(task.id)}${taskSearch}`}
        className="wb-history-item" aria-current={taskId === task.id ? "page" : undefined}>
        <span className="truncate text-sm" title={task.instruction}>{task.instruction.split("\n")[0]}</span>
        <span className="text-xs text-text-mute">{t(taskStatusLabel[task.status])}</span>
      </Link>)}
    </nav>
    {showPagination && <nav className="wb-history-pagination" aria-label={t("任务列表分页")}>
      <button type="button" className="wb-button wb-icon" aria-label={t("上一页")} title={t("上一页")}
        disabled={currentPage <= 1 || history.isPlaceholderData} onClick={() => goToPage(currentPage - 1)}>
        <ChevronLeft size={16} aria-hidden />
      </button>
      <span className="text-center text-xs tabular-nums text-text-mute" aria-live="polite">
        {data ? t("第 {value0} / {value1} 页", { value0: currentPage, value1: totalPages }) : t("第 {value0} 页", { value0: page })}
      </span>
      <button type="button" className="wb-button wb-icon" aria-label={t("下一页")} title={t("下一页")}
        disabled={!data || data.indexing || currentPage >= totalPages} onClick={() => goToPage(currentPage + 1)}>
        <ChevronRight size={16} aria-hidden />
      </button>
    </nav>}
    <Link to="/" className="flex items-center gap-2 px-2 py-1 text-sm text-cyan"><History size={14} />{t("全部历史")}</Link>
  </>;
}

export function StepSelect({ steps, selected, selectedToolKey, onSelect, allowAll = false, showSubsteps = false }: {
  steps: WorkbenchStep[]; selected: string | null; selectedToolKey?: string;
  onSelect: (key: string | null, toolKey?: string) => void; allowAll?: boolean; showSubsteps?: boolean;
}) {
  const optionValue = (key: string, toolKey?: string) => toolKey ? JSON.stringify([key, toolKey]) : key;
  const preview = (summary?: string) => {
    const headline = (summary ?? "").replace(/\s+/g, " ").trim();
    return headline.length > 85 ? `${headline.slice(0, 85)}…` : headline;
  };
  return <label className="wb-step-index inline-flex items-center gap-2">
    <ListOrdered size={15} aria-hidden />
    <select className="wb-select" aria-label={t("步骤索引")} value={selected ? optionValue(selected, selectedToolKey) : ""}
      onChange={event => {
        const option = event.currentTarget.selectedOptions[0];
        onSelect(option?.dataset.parentStep ?? (event.currentTarget.value || null), option?.dataset.toolKey);
      }}>
      <option value="" disabled={!allowAll}>{t(allowAll ? "全部步骤" : "跳到步骤")}</option>
      {steps.map(step => {
        const { title, tool } = workbenchConversationSummary(step);
        const headline = title || step.tools.map(tool => tool.name).join(", ");
        const role = step.role ? workbenchRoles[step.role] : "ClickClick";
        const label = `${t("第 {value0} 步", { value0: step.number })} · ${role}${step.kind === "question" ? ` · ${t("向你提问")}` : ""}`;
        return [
          <option value={step.key} key={step.key} title={headline}>{label}{headline && ` · ${preview(headline)}`}</option>,
          ...(!showSubsteps ? [] : workbenchStepToolRows(step).flatMap(({ call, key, substep }) => {
            if (!substep) return [];
            const text = (call === tool && title) || workbenchToolHeadline(call);
            const value = optionValue(step.key, key);
            const decision = call === tool && step.kind === "role" ? step.call.executor?.decision : undefined;
            return [<option key={value} value={value} data-parent-step={step.key} data-tool-key={key} title={text}>
              {`\u00a0\u00a0${t("第 {value0} 步", { value0: substep })} · ${role} · ${toolTypeLabel(call, decision)} · ${preview(text)}`}
            </option>];
          })),
        ];
      })}
    </select>
  </label>;
}

export function WorkbenchRunStats({ timeline, elapsed, calls }: {
  timeline?: TaskTimeline; elapsed?: number; calls: RoleCall[];
}) {
  const live = useMemo(() => aggregateCallMetrics(calls), [calls]);
  const stored = timeline?.metrics;
  const usage = live.round_count && live.round_count >= (stored?.round_count ?? 0) ? live : stored;
  const input = usage?.input_tokens_total;
  const output = usage?.output_tokens_total;
  const cached = usage?.cache_read_tokens_total;
  const ratio = usage?.cache_read_ratio;
  const percentiles = (live.round_count ?? 0) > (stored?.round_count ?? 0) ? live : stored;
  const rounds = calls.flatMap(call => (call.executor ?? call.planner ?? call.reviewer)?.agent_rounds ?? []);
  const reported = rounds.filter(round => round.usage?.cache_hit != null || round.usage?.cached_read_tokens != null);
  const hits = reported.filter(round => round.usage?.cache_hit ?? (round.usage?.cached_read_tokens ?? 0) > 0).length;
  const tools = calls.reduce((sum, call) => sum + ((call.executor ?? call.planner ?? call.reviewer)?.tool_calls?.length ?? 0), 0);
  const requests = stored?.provider_requests ? Object.values(stored.provider_requests).reduce((sum, value) => sum + value, 0)
    : timeline?.role_invocation_count;
  const count = (value?: number | null) => value?.toLocaleString() ?? "—";
  const primaryStats = [
    [t("总耗时"), formatMs(elapsed ?? timeline?.execution_elapsed_ms)],
    [t("模型耗时 P95"), formatMs(percentiles?.llm_latency_ms_p95 ?? live.llm_latency_ms_p95)],
    [t("总 Tokens"), count(input != null && output != null ? input + output : null)],
    [t("输入 Tokens"), count(input)],
    [t("输出 Tokens"), count(output)],
    [t("缓存命中"), count(cached) + (ratio != null ? ` (${Math.round(ratio * 100)}%)` : "")],
  ];
  const detailStats = [
    [t("输入 Tokens P95"), count(percentiles?.input_tokens_p95 ?? live.input_tokens_p95)],
    [t("输出 Tokens P95"), count(percentiles?.output_tokens_p95 ?? live.output_tokens_p95)],
    [t("缓存命中轮次"), reported.length ? `${hits}/${reported.length}` : "–"],
    [t("模型请求"), count(requests)],
    [t("工具调用"), calls.length ? count(tools) : "–"],
  ];
  return <div className="wb-metrics-summary">
    <dl className="wb-metrics-inline">
      {primaryStats.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
    </dl>
    <details className="wb-popover wb-run-stats">
      <summary className="wb-button"><Activity size={15} aria-hidden />{t("运行统计")}</summary>
      <dl className="wb-popup">
        {detailStats.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
    </details>
  </div>;
}

export function referenceForCall(taskId: string, calls: RoleCall[], call: RoleCall | null, visual?: ConversationVisual): WorkbenchObservation {
  const image = resolveObservationImage(calls, call, false, visual);
  const step = call?.step_seq;
  const stepLabel = step == null ? t("界面观测") : t("第 {value0} 步", { value0: step });
  return { taskId, label: visual ? `${stepLabel} · ${visual.label}` : stepLabel, ref: image?.artifactRef };
}

export function WorkbenchStepDetail({ call, selected }: { call: RoleCall; selected: number }) {
  const stepLabel = t("第 {value0} 步", { value0: selected });
  const action = call.executor?.dispatched_action ?? call.executor?.action;
  return <section className="wb-step-summary" aria-label={stepLabel} tabIndex={-1}>
    <div className="wb-step-facts">
      {action?.type && <dl className="wb-step-action-type">
        <dt>{t("动作类型")}</dt>
        <dd>{workbenchActionLabel(action.type)}</dd>
      </dl>}
      {call.elapsed_ms != null && <span title={t("耗时")}>{formatMs(call.elapsed_ms)}</span>}
    </div>
  </section>;
}

export function WorkbenchRoleCallMessage({ call, step, taskId, onVisual, onSelect }: {
  call: RoleCall; step: number; taskId: string; onVisual: (visual?: ConversationVisual) => void; onSelect?: () => void;
}) {
  const [visualKey, setVisualKey] = useState<string>();
  const role = workbenchRoles[call.role];
  const type = t({ planner: "规划", executor: "执行", learner: "学习", reviewer: "审查" }[call.role]);
  return <WorkbenchRoleDisclosure role={role} caption={`${role} · ${type}`} number={step}
    summary={workbenchStepHeadline(call) || type} onSelect={onSelect}>
    <div className="wb-step-choices items-center">
      {call.observation && <button type="button" className="wb-button" onClick={() => { setVisualKey(undefined); onVisual(); }}>{t("打开观测")}</button>}
      {call.elapsed_ms != null && <span className="text-xs text-text-mute">{formatMs(call.elapsed_ms)}</span>}
    </div>
    <StepInspector taskId={taskId} call={call} selectedVisualKey={visualKey} onSelectVisual={visual => {
        setVisualKey(visual.rowKey); onVisual(visual);
    }} />
  </WorkbenchRoleDisclosure>;
}

export function WorkbenchLearningExecution({ run, onObservation }: {
  run: { task_id: string; namespace: string };
  onObservation: (image: WorkbenchObservation) => void;
}) {
  const { timeline } = useTaskTimeline(run.task_id, "poll");
  const calls = timeline.data?.calls ?? [];
  return <section className="wb-dialogue">
    {timeline.isPending && <p className="text-xs text-text-mute">{t("正在加载任务")}</p>}
    {timeline.isError && <p role="alert" className="text-err">{t("无法加载任务")}</p>}
    {timeline.isSuccess && !calls.length && <p className="text-xs text-text-mute">{t("暂无步骤详情")}</p>}
    {calls.map((call, index) => <WorkbenchRoleCallMessage key={call.call_key} taskId={run.task_id} call={call} step={index + 1} onVisual={visual => {
      const frame = referenceForCall(run.task_id, calls, call, visual);
      const step = t("第 {value0} 步", { value0: index + 1 });
      onObservation({ ...frame, label: [run.namespace, step, visual?.label].filter(Boolean).join(" · ") });
    }} />)}
  </section>;
}
