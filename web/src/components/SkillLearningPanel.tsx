import { t } from "@/lib/locale";
import { useLocale } from "@/lib/useLocale";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useIsMutating, useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ChevronDown, RefreshCw } from "lucide-react";
import { getArtifactJson, getPendingSkill, getTaskLearningTraces, type LearningTraceEntry, type LearningTraces } from "@/api/client";
import { WorkbenchRoleDisclosure } from "@/components/WorkbenchRoleMessage";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { candidateStatusLabel, learningCost, learningMetrics, learningPhaseLabel, object, pretty,
  tracePayload, transcriptMessages } from "@/lib/learningTraces";
import { taskStatusLabel } from "@/lib/taskLifecycle";
import { formatWallTime } from "@/lib/utils";
import "./skillLearning.css";

function JsonFold({ title, value, open = false }: { title: string; value: unknown; open?: boolean }) {
  useLocale();
  if (value == null) return null;
  return <details className="rounded border border-border bg-bg-2 p-2" open={open || undefined}>
    <summary className="cursor-pointer font-mono text-xs text-text-mute">{title}</summary>
    <pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] leading-5">{pretty(value)}</pre>
  </details>;
}
function Transcript({ value }: { value: unknown }) {
  useLocale();
  const payload = tracePayload(value);
  const messages = transcriptMessages(value);
  const analysis = payload.analysis ?? object(payload.decision).trajectory_analysis;
  const decision = object(payload.decision);
  const { trajectory_analysis: _analysis, ...decisionSummary } = decision;
  return <div className="space-y-2">
    {payload.analysis_current === false && <p className="text-xs text-amber">{t("此分析是保留的检查点，尚未覆盖最新交流。")}</p>}
    {analysis != null && <JsonFold title={t("轨迹分析 · 模型判断")} value={analysis} open />}
    <JsonFold title={t("提案 / 审查结论 · 模型判断")} value={payload.decision == null ? null : decisionSummary} open />
    <JsonFold title={t("主机返回的学习结束结果 · 接收与收益验证分开解释")} value={payload.result} open />
    <JsonFold title={t("引用与实际读取记录")} value={payload.evidence_reads} />
    {messages.length > 0 && <p className="font-mono text-xs text-text-mute">{t("已持久化交流 ·")}{messages.length} {t("条消息 · 图片字节按原记录省略")}</p>}
    {messages.map((message, index) => <div key={index} className="space-y-1">
      <JsonFold title={`${index + 1} · ${String(message.role || "unknown")} ${message.tool_call_id ? `· ${String(message.tool_call_id)}` : ""}`}
        value={message.content} open={payload.decision == null && message.role === "assistant" && index === messages.length - 1} />
      <JsonFold title={t("请求的工具及参数")} value={message.tool_calls} />
    </div>)}
    <JsonFold title={t("完整观测记录")} value={value} />
  </div>;
}
function PendingReview({ id }: { id: string }) {
  useLocale();
  const query = useQuery({ queryKey: ["skill-pending", id], queryFn: () => getPendingSkill(id) });
  if (query.isLoading) return <p className="text-xs text-text-mute" role="status">{t("正在加载审查记录…")}</p>;
  if (query.error) return <p className="text-err">{String(query.error)}</p>;
  const review = object(object(query.data?.meta).review);
  return <div className="space-y-2">
    <Link className="text-cyan text-xs hover:underline" to={`/skills?id=${encodeURIComponent(id)}&tab=pending`}>{t("查看候选详情")}</Link>
    <JsonFold title={t("Reviewer 独立审查 · 模型判断")} value={review.review} />
    <JsonFold title={t("候选预审")} value={review.preflight} />
    <JsonFold title={t("验证记录 · 以实际匹配和评测证据为准")} value={review.validation} />
    <JsonFold title={t("适用条件与收益主张 · 模型判断")} value={review.candidate_contract} />
    <p className="font-mono text-xs text-text-mute">{learningCost(review.cost)} {t("· 累计快照")}</p>
  </div>;
}

function CandidateCard({ item }: { item: LearningTraces["pending"][number] }) {
  const [open, setOpen] = useState(false);
  return <details className="wb-learning-candidate" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>
      <span className="wb-learning-candidate-main">
        <strong title={item.target}>{item.target?.replace(/\/SKILL\.md$/, "").split("/").pop() || item.id}</strong>
        {item.gist && <span>{item.gist}</span>}
      </span>
      <span className="wb-learning-status" data-status={item.status}>{t(candidateStatusLabel(item.status))}</span>
      <ChevronDown className="wb-action-arrow" size={15} aria-hidden />
    </summary>
    {open && <div className="wb-learning-candidate-detail">
      <code className="break-all text-xs text-text-mute">{item.id}</code>
      <PendingReview id={item.id} />
    </div>}
  </details>;
}

function LearningRoleMessage({ taskId, entry }: { taskId: string; entry: LearningTraceEntry }) {
  const ref = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (visible || !ref.current) return;
    const observer = new IntersectionObserver(([item]) => {
      if (item.isIntersecting) setVisible(true);
    }, { rootMargin: "240px" });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [visible]);
  const artifact = useQuery({ queryKey: ["learning-trace-artifact", taskId, entry.ref],
    queryFn: () => getArtifactJson<unknown>(entry.ref, taskId), enabled: visible || open, staleTime: Infinity });
  const payload = tracePayload(artifact.data);
  const decision = object(payload.decision);
  const analysis = object(payload.analysis ?? decision.trajectory_analysis);
  const candidate = object(decision.candidate);
  const phase = t(learningPhaseLabel(entry.phase));
  const headline = [decision.reason, decision.rationale, decision.gist, candidate.gist,
    analysis.candidate_value, decision.verdict === "pass" ? t("审查通过") : undefined]
    .find(value => typeof value === "string" && value.trim());
  const outcome = entry.phase === "learning_outcome";
  const statusLabels: Record<string, string> = { started: "已开始", recorded: "已记录", output_received: "已收到输出", completed: "已完成" };
  const role = entry.role === "learner" ? "Learner" : "Reviewer";
  return <div ref={ref}>
    <WorkbenchRoleDisclosure role={role} caption={`${role} · ${phase}`} number={entry.order}
      summary={!outcome && typeof headline === "string" ? headline.slice(0, 2000) : phase}
      status={outcome ? undefined : t(statusLabels[entry.status] ?? taskStatusLabel[entry.status as keyof typeof taskStatusLabel] ?? entry.status)}
      failed={["failed", "error"].includes(entry.status)} onOpenChange={setOpen}>
      <p className="mb-2 text-xs text-text-mute">{[formatWallTime(entry.created_at), entry.model, entry.phase].filter(Boolean).join(" · ")}</p>
      {artifact.isPending ? <p className="text-xs text-text-mute" role="status">{t("正在加载调用详情")}</p> :
        artifact.isError ? <p className="text-xs text-err" role="alert">{t("无法加载调用详情")}</p> : <Transcript value={artifact.data} />}
    </WorkbenchRoleDisclosure>
  </div>;
}

export function SkillLearningPanel({ taskId, renderExecution, onClearObservation, controls }: {
  taskId: string; renderExecution?: (history: { task_id: string; namespace: string }) => ReactNode;
  onClearObservation?: () => void; controls?: ReactNode;
}) {
  useLocale();
  const learningActive = useIsMutating({ mutationKey: ["skill-learning", taskId] }) > 0;
  const [sessionOffset, setSessionOffset] = useState(0);
  const [resultOffset, setResultOffset] = useState(0);
  const [beforeEntry, setBeforeEntry] = useState<number | null>(null);
  const query = useQuery({ queryKey: ["learning-traces", taskId, sessionOffset, resultOffset],
    queryFn: () => getTaskLearningTraces(taskId, {session_offset: sessionOffset, result_offset: resultOffset}),
    refetchInterval: query => query.state.data?.running || learningActive || query.state.data?.pending.some(item => item.status === "pending") ? 5000 : false });
  const [jobId, setJobId] = useState<string | null>(null);
  const [selectedRef, setSelectedRef] = useState<string | null>(null);
  const [role, setRole] = useState<"all" | "learner" | "reviewer">("all");
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [followLatest, setFollowLatest] = useState(true);
  const data = query.data;
  const session = data?.sessions.find(item => item.job_id === jobId) ?? data?.sessions[0];
  const older = useQuery({ queryKey: ["learning-traces-older", taskId, session?.job_id, beforeEntry],
    queryFn: () => getTaskLearningTraces(taskId, {job_id: session!.job_id, entry_before: beforeEntry!}),
    enabled: !!session && beforeEntry != null, staleTime: Infinity });
  const entryPage = beforeEntry == null ? session : older.data?.sessions[0];
  const entries = entryPage?.entries.filter(item => role === "all" || item.role === role) ?? [];
  const histories = session?.histories ?? [];
  const process = [
    ...entries.map(item => ({ kind: "entry" as const, item, ts: item.created_at })),
    ...(renderExecution && role === "all" && beforeEntry == null ? histories.map(item =>
      ({ kind: "execution" as const, item, ts: item.created_at ?? Infinity })) : []),
  ].sort((a, b) => a.ts - b.ts);
  const selected = (!followLatest && entries.find(item => item.ref === selectedRef)) || entries[entries.length - 1];
  const artifact = useQuery({ queryKey: ["learning-trace-artifact", taskId, selected?.ref],
    queryFn: () => getArtifactJson<unknown>(selected!.ref, taskId),
    enabled: !renderExecution && !!selected && pendingId == null, staleTime: Infinity });
  if (query.isLoading) return <>{controls}<p className="text-xs text-text-mute">{t("正在加载学习记录…")}</p></>;
  if (query.isError && !data) return <>{controls}<p className="text-xs text-err" role="alert">{String(query.error)}</p></>;
  if (!data) return null;
  const { calls, actions, seconds, tokens, reserved } = learningMetrics(session?.cost);
  return <div className={renderExecution ? "wb-learning-panel" : "space-y-3"}>
    {renderExecution && <>
      {data.pending.length > 0 && <section className="wb-learning-results" aria-label={t("学习结果")}>
        <h2>{t("学习结果")}</h2>
        {data.pending.map(item => <CandidateCard key={item.id} item={item} />)}
      </section>}
      {controls}
      <div className="wb-learning-heading"><h2>{t("学习过程")}</h2>
        {data.running && <span role="status" className="wb-learning-status">{t("学习运行中")}</span>}
      </div>
    </>}
    {!renderExecution && data.running && <Badge variant="outline">{t("学习运行中")}</Badge>}
    {query.isRefetchError && <p className="text-xs text-amber" role="status">{t("刷新失败，显示上次记录")}</p>}
    {data.notes.map((note, index) => <p key={index} className="text-xs text-amber">{note}</p>)}
    {(session || !renderExecution) && <div className={renderExecution ? "wb-learning-toolbar" : "flex flex-wrap items-center gap-2"}>
      <label className={renderExecution ? "wb-learning-session" : "font-mono text-xs"}>{t("学习会话")}<select title={session?.job_id} value={session?.job_id || ""} onChange={event => {
        setJobId(event.target.value); setSelectedRef(null); setPendingId(null); setFollowLatest(true); setBeforeEntry(null); onClearObservation?.();
      }} className={renderExecution ? "wb-select" : "ml-2 rounded border border-border bg-bg-2 p-1"}>
        {data.sessions.map(item => <option key={item.job_id} value={item.job_id}>{formatWallTime(item.updated_at)} · {item.job_id.slice(0, 6)}{item.origin.startsWith("legacy") ? ` · ${t("历史")}` : ""}</option>)}
      </select></label>
      <div className="wb-learning-filter" role="group" aria-label={t("按角色筛选")}>
        {(["all", "learner", "reviewer"] as const).map(value => <button key={value} type="button" aria-pressed={role === value}
          onClick={() => { setRole(value); setPendingId(null); onClearObservation?.(); }}>{value === "all" ? t("全部") : value === "learner" ? "Learner" : "Reviewer"}</button>)}
      </div>
      <button type="button" className="wb-button wb-learning-refresh" onClick={() => void query.refetch()} disabled={query.isFetching}>
        <RefreshCw size={14} aria-hidden />{t("刷新记录")}
      </button>
      {!renderExecution && <label className="ml-auto text-xs"><input type="checkbox" checked={followLatest} onChange={event => { setFollowLatest(event.target.checked); if (event.target.checked) setBeforeEntry(null); }} /> {t("跟随最新记录")}</label>}
    </div>}
    {data.session_total > data.session_limit && <div className="flex items-center gap-2 text-xs">
      <Button size="sm" variant="ghost" disabled={sessionOffset === 0} onClick={() => { setSessionOffset(Math.max(0,sessionOffset - data.session_limit)); setJobId(null); setBeforeEntry(null); }}>{t("上一页会话")}</Button>
      <span>{sessionOffset + 1}–{Math.min(sessionOffset + data.session_limit,data.session_total)} / {data.session_total} {t("个会话")}</span>
      <Button size="sm" variant="ghost" disabled={sessionOffset + data.session_limit >= data.session_total} onClick={() => { setSessionOffset(sessionOffset + data.session_limit); setJobId(null); setBeforeEntry(null); }}>{t("下一页会话")}</Button>
    </div>}
    {session && (renderExecution ? <dl className="wb-learning-metrics" aria-label={t("会话累计成本")}>
      {[[t("模型请求"), calls], [t("设备动作"), actions], [t("耗时"), seconds == null ? undefined : `${seconds.toLocaleString()} s`], [t("总 Tokens"), tokens]].map(([label, value]) =>
        <div key={label}><dt>{label}</dt><dd>{value?.toLocaleString() ?? "—"}</dd></div>)}
      {reserved && <div className="wb-learning-reserved"><dt>{t("预算口径")}</dt><dd>{t("含预留上界")}</dd></div>}
    </dl> : <p className="font-mono text-xs text-text-mute">{learningCost(session.cost)} · {session.latest_phase === "learning_outcome" ? t("结束时累计成本") : t("会话累计采样快照")}{t("，不按条目相加 · 记录至")}{formatWallTime(session.updated_at)}</p>)}
    {!renderExecution && session?.histories.length ? <div className="flex flex-wrap gap-2 font-mono text-xs">
      {session.histories.map(history => history.available
        ? <Link key={history.namespace} to={`/tasks/${encodeURIComponent(history.task_id)}`} className="text-cyan hover:underline">{history.namespace} · {history.status || "unknown"} {t("· 打开执行轨迹")}</Link>
        : <span key={history.namespace} className="text-text-mute">{history.namespace} {t("· 原任务不可用，执行结果 unknown")}</span>)}
    </div> : null}
    {!renderExecution && data.pending.length > 0 && <div className="flex flex-wrap gap-2">{data.pending.map(item => <Button key={item.id} size="sm" variant={pendingId === item.id ? "secondary" : "ghost"}
      onClick={() => { setPendingId(previous => previous === item.id ? null : item.id); onClearObservation?.(); }} title={item.gist}>{t("候选")} {item.id} · {t(candidateStatusLabel(item.status))}</Button>)}</div>}
    {session && (!renderExecution || Boolean(entryPage?.older_entry_count) || beforeEntry != null) && <div className="flex items-center gap-2 text-xs text-text-mute">
      <span>{t("显示")}{entryPage?.entries.length ?? 0} / {session.entry_total} {t("条轨迹；其余保留在原始记录中。")}</span>
      <Button size="sm" variant="ghost" disabled={older.isFetching || !entryPage?.older_entry_count}
        onClick={() => { setBeforeEntry(entryPage!.entries[0].order); setSelectedRef(null); setPendingId(null); setFollowLatest(false); }}>{t("更早记录")}</Button>
      {beforeEntry != null && <Button size="sm" variant="ghost" onClick={() => { setBeforeEntry(null); setSelectedRef(null); setFollowLatest(true); }}>{t("最新记录")}</Button>}
      {older.error && <span className="text-err">{String(older.error)}</span>}
    </div>}
    {data.pending_omitted_count > 0 && <Link className="text-xs text-cyan" to="/skills?tab=pending">{t("另有")}{data.pending_omitted_count} {t("个候选，打开现有技能列表查看")}</Link>}
    {renderExecution ? <div className="wb-dialogue">
      {process.map(({ kind, item }) => kind === "entry" ? <LearningRoleMessage key={item.ref} taskId={taskId} entry={item} /> :
        <section className="wb-dialogue border-t border-border pt-3" key={item.namespace}>
          <p className="text-xs text-text-mute">{t("设备执行")} · {item.namespace} · {item.available ? item.status : t("原任务不可用")} · {formatWallTime(item.created_at)}</p>
          {item.available && renderExecution(item)}
        </section>)}
      {process.length === 0 && !pendingId && <p className="text-sm text-text-mute">{t("暂无学习过程记录")}</p>}
      {data.results.length > 0 && <details className="wb-learning-used">
        <summary>{t("历史学习结果")} <span>{data.result_total}</span></summary>
        <div className="grid gap-2">{data.results.map(result => <ResultRecord key={result.ref} taskId={taskId} record={result} />)}</div>
      </details>}
    </div> : <div className="grid gap-3 lg:grid-cols-[200px_1fr]">
      <Card className="min-w-0 lg:max-h-[65vh] overflow-auto"><CardContent className="p-2 space-y-1">
        {entries.map(item => <button key={item.ref} type="button" aria-pressed={selected?.ref === item.ref && !pendingId}
          onClick={() => { setSelectedRef(item.ref); setPendingId(null); setFollowLatest(false); }}
          className={`w-full rounded p-2 text-left font-mono text-[11px] ${selected?.ref === item.ref && !pendingId ? "bg-bg-2 text-cyan" : "text-text-mute hover:bg-bg-2"}`}>
          <div>#{item.order} {item.role === "learner" ? "Learner" : "Reviewer"}</div>
          <div>{item.phase} · {item.status}</div><div>{formatWallTime(item.created_at)}</div>
        </button>)}
        {process.length === 0 && <p className="text-xs text-text-mute p-2">{t("没有已持久化的")}{role === "all" ? t("学习") : role}{t("记录。历史缺失不代表未执行。")}</p>}
      </CardContent></Card>
      <Card className="min-w-0"><CardContent className="p-3 space-y-2">
        {pendingId ? <PendingReview id={pendingId} /> : selected ? <>
          <p className="font-mono text-xs">{selected.role === "learner" ? "Learner" : "Reviewer"} · {selected.model || "model unknown"} · {selected.phase}</p>
          {artifact.isLoading ? <p>loading transcript…</p> : artifact.error ? <p className="text-err">{String(artifact.error)}</p> : <Transcript value={artifact.data} />}
        </> : <p className="text-xs text-text-mute">{t("此任务尚无可展示的学习会话。启动个人优化后，记录会在此更新。")}</p>}
      </CardContent></Card>
    </div>}
    {!renderExecution && data.results.map(result => <ResultRecord key={result.ref} taskId={taskId} record={result} />)}
    {data.result_total > data.result_limit && <div className="flex items-center gap-2 text-xs">
      <Button size="sm" variant="ghost" disabled={resultOffset === 0} onClick={() => setResultOffset(Math.max(0,resultOffset - data.result_limit))}>{t("上一页结果")}</Button>
      <span>{resultOffset + 1}–{Math.min(resultOffset + data.result_limit,data.result_total)} / {data.result_total} {t("个结束结果")}</span>
      <Button size="sm" variant="ghost" disabled={resultOffset + data.result_limit >= data.result_total} onClick={() => setResultOffset(resultOffset + data.result_limit)}>{t("下一页结果")}</Button>
    </div>}
  </div>;
}
function ResultRecord({ taskId, record }: { taskId: string; record: LearningTraces["results"][number] }) {
  useLocale();
  const [open, setOpen] = useState(false);
  const query = useQuery({ queryKey: ["learning-result", taskId, record.ref], queryFn: () => getArtifactJson<unknown>(record.ref, taskId), enabled: open, staleTime: Infinity });
  const details = query.isPending ? <p className="text-xs text-text-mute" role="status">{t("正在加载调用详情")}</p> :
    query.error ? <p className="text-err" role="alert">{String(query.error)}</p> :
      <JsonFold title={t("原始结束结果")} value={query.data} open />;
  return <details className="rounded border border-border p-2 text-xs" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer">{t("学习结束记录")} · {formatWallTime(record.created_at)} · {learningCost(record.cost)}</summary>
    {open && details}
  </details>;
}
