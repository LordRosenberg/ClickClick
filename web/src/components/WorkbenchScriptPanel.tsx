import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, FileCode2, Play, RotateCcw } from "lucide-react";
import { Link } from "react-router-dom";
import { approveScriptGeneration, deviceLabel, getScriptActivity, listDevices, regenerateScriptDraft, replayScriptDraft, type ManualScriptReplay } from "@/api/client";
import type { RoleCall } from "@/api/types";
import type { WorkbenchObservation } from "@/components/WorkbenchScreen";
import { HarnessInputTree } from "@/components/HarnessInputTree";
import { WorkbenchRoleDisclosure } from "@/components/WorkbenchRoleMessage";
import { referenceForCall, WorkbenchRoleCallMessage } from "@/components/WorkbenchTaskPanels";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { taskIsNonterminal, taskStatusLabel } from "@/lib/taskLifecycle";
import { t } from "@/lib/locale";
import { object } from "@/lib/learningTraces";

export const scriptMessages = {
  waiting: "等待生成脚本", queued: "等待生成脚本", running: "正在生成录制脚本…",
  verifying: "正在专用模拟器独立回放脚本…", draft: "脚本草稿已生成，等待回放验证",
  blocked: "未能从轨迹生成完整脚本", error: "脚本生成失败",
};
export const scriptVerificationMessages: Record<string, string> = {
  automatically_registered: "两次独立回放通过，脚本已自动登记",
  approved: "脚本已批准登记", verified_pending_review: "两次独立回放通过，脚本待发布审批",
  validation_incomplete: "脚本草稿已生成，独立复验未通过",
  automatic_enrollment_deferred: "脚本草稿已生成，登记条件未满足",
  blocked: "脚本草稿已生成，暂不能复验", error: "脚本草稿已生成，复验失败",
};

export const scriptFailureMessages: Record<string, string> = {
  script_reviewer_rejected: "脚本未通过审查",
  script_review_binding_mismatch: "审查结果与当前草稿不匹配",
};

const reviewLabels: Record<string, string> = { pending: "待审查", accept: "审查通过", reject: "审查未通过" };

function ScriptFields({ fields }: { fields: [string, unknown][] }) {
  const items = fields.flatMap(([name, message]) => message == null ? [] : [{ name: t(name), message }]);
  return items.length > 0 && <HarnessInputTree value={items} />;
}

function scriptAction(action: unknown, fallback: string) {
  const value = object(action);
  const target = object(value.target);
  return [value.type, target.text ?? target.description ?? target.resource_id ?? value.app ?? value.direction ?? value.key]
    .filter(value => typeof value === "string" && value).join(" · ") || fallback;
}

function ReplayDraftForm({ taskId, draft, onClose, onStarted }: {
  taskId: string; draft: ManualScriptReplay; onClose: () => void; onStarted: (id: string) => void;
}) {
  const request = useRef<{ payload: string; key: string }>();
  const devices = useQuery({ queryKey: ["devices"], queryFn: listDevices, refetchInterval: 5000 });
  const online = devices.data?.filter(item =>
    item.driver_id === "local" && (item.platform ?? "android") === "android" && item.state === "device") ?? [];
  const allDevicesBusy = online.length > 0 && online.every(item => item.busy);
  const [deviceKey, setDeviceKey] = useState("");
  const replay = useMutation({
    mutationFn: (parameters: Record<string, string>) => {
      const payload = { device_key: deviceKey, script_hash: draft.script_hash, parameters, confirmed: true };
      const encoded = JSON.stringify(payload);
      if (request.current?.payload !== encoded) request.current = { payload: encoded, key: crypto.randomUUID() };
      return replayScriptDraft(taskId, { ...payload, request_key: request.current.key });
    },
    onSuccess: ({ task_id }) => onStarted(task_id),
  });
  const disabled = replay.isPending || !online.some(item => item.key === deviceKey && !item.busy);
  const errorCode = replay.error?.message.match(/"detail"\s*:\s*"(script_replay_[a-z_]+)"/)?.[1];
  const errors: Record<string, string> = {
    script_replay_draft_unavailable: "脚本草稿已变更，请重新打开试跑",
    script_replay_device_busy: "设备正忙，请选择空闲设备",
    script_replay_device_unavailable: "设备已断开，请重新连接",
    script_replay_invalid_draft_or_parameters: "无法试跑，请检查草稿和参数",
  };
  return <form className="wb-script-replay-form" onSubmit={event => {
    event.preventDefault();
    if (disabled) return;
    const form = new FormData(event.currentTarget);
    replay.mutate(Object.fromEntries(Object.keys(draft.parameters).map(name => [name, String(form.get(name) ?? "")])));
  }}>
    <label className="grid gap-1">
      {t("回放设备")}
      <select className="wb-select" value={deviceKey} onChange={event => setDeviceKey(event.target.value)} required disabled={replay.isPending}>
        <option value="">{t("选择已连接的 Android 设备")}</option>
        {online.map(item => <option key={item.key} value={item.key} disabled={item.busy}>
          {deviceLabel(item)}{item.busy ? ` · ${t("设备正忙")}` : ""}
        </option>)}
      </select>
    </label>
    {allDevicesBusy && <div className="grid gap-1 text-sm text-text-mute">
      <p role="status">{t("已连接的 Android 设备均被占用。")}</p>
      {online.map(item => item.busy_task_id && <Link className="w-fit underline" key={item.key}
        to={`/tasks/${encodeURIComponent(item.busy_task_id)}`}>
        {t("查看 {value0} 的占用任务", { value0: deviceLabel(item) })}
      </Link>)}
    </div>}
    {Object.entries(draft.parameters).map(([name, definition]) => <label className="grid gap-1" key={name}>
      {name}
      <textarea className="wb-script-parameter" name={name} rows={2} required
        maxLength={definition.max_length ?? 1024} disabled={replay.isPending} />
    </label>)}
    <label className="flex items-start gap-2">
      <input className="mt-0.5" type="checkbox" required disabled={replay.isPending} />
      {t("我确认在所选设备上执行脚本，包括脚本中的发送或提交操作。")}
    </label>
    {replay.isError && <p role="alert" className="wb-script-error">
      {t(errors[errorCode ?? ""] ?? "未能确认试跑已启动，请重试")}
    </p>}
    <div className="wb-step-choices">
      <button className="wb-button wb-script-approve" type="submit" disabled={disabled}>
        <Play size={14} aria-hidden />{t(replay.isPending ? "正在启动试跑…" : "开始试跑")}
      </button>
      <button className="wb-button" type="button" disabled={replay.isPending} onClick={onClose}>{t("取消")}</button>
    </div>
  </form>;
}

export function WorkbenchScriptPanel({ taskId, calls, onObservation, onSourceStep }: {
  taskId: string; calls: RoleCall[]; onObservation: (frame?: WorkbenchObservation) => void; onSourceStep: (step: number) => void;
}) {
  const cache = useQueryClient();
  const [runId, setRunId] = useState<string>();
  const [section, setSection] = useState("record");
  const [replayOpen, setReplayOpen] = useState(false);
  const key = ["script-activity", taskId];
  const query = useQuery({
    queryKey: key,
    queryFn: () => getScriptActivity(taskId),
    refetchInterval: ({ state }) => ["waiting", "queued", "running", "verifying"].includes(state.data?.generation?.status ?? "")
      || state.data?.runs.some(item => item.kind === "manual" && taskIsNonterminal(item.status)) ? 1500 : false,
  });
  const approve = useMutation({
    mutationFn: () => approveScriptGeneration(taskId),
    onSuccess: () => void cache.invalidateQueries({ queryKey: key }),
  });
  const regenerate = useMutation({
    mutationFn: () => regenerateScriptDraft(taskId),
    onSuccess: () => void cache.invalidateQueries({ queryKey: key }),
  });
  const data = query.data;
  const generation = data?.generation;
  const review = data?.review;
  const hasSource = Boolean(data?.steps.length && calls.length);
  const unreviewedDraft = generation?.status === "draft" && !generation.verification_status && review?.decision === "pending";
  const reviewStatus = review?.decision ? t(unreviewedDraft ? "未审查" : reviewLabels[review.decision] ?? review.decision) : undefined;
  const statusMessage = generation && (unreviewedDraft ? "草稿已保存，未审查"
    : scriptVerificationMessages[generation.verification_status ?? ""]
      ?? scriptFailureMessages[generation.reason ?? ""] ?? scriptMessages[generation.status]);
  const statusReason = generation?.reason === "script_reviewer_rejected"
    ? review ? undefined : t("这条历史记录未保存具体审查理由。")
    : generation?.verification_reason || (scriptFailureMessages[generation?.reason ?? ""] ? undefined : generation?.reason);
  const run = data?.runs.find(item => item.task_id === runId) ?? data?.runs.at(-1);
  const runLabel = (item: NonNullable<typeof run>) =>
    t(item.kind === "manual" ? "手动试跑 {value0}" : "回放 {value0}", { value0: item.attempt });
  const stateLabel = run && (taskStatusLabel[run.status as keyof typeof taskStatusLabel] || run.status);
  return <div className="space-y-3">
    {query.isPending && <p className="text-sm text-text-mute" role="status">{t("正在读取录制脚本状态…")}</p>}
    {query.isError && <p role="alert" className="text-err">{t("无法读取录制脚本状态")}</p>}
    <Tabs value={section} onValueChange={next => { setSection(next); onObservation(undefined); }}>
      <div className="wb-script-header">
        {generation && <div className="wb-script-header-main">
          <div className="wb-script-heading">
            <span className="wb-script-heading-icon" aria-hidden="true"><FileCode2 size={18} /></span>
            <div className="min-w-0">
              <p role="status" className="wb-script-status" data-unreviewed={unreviewedDraft || undefined}>{t(statusMessage ?? "")}</p>
              {(statusReason || Boolean(data?.steps.length)) && <p className="wb-script-meta">
                {statusReason || t("{value0} 个步骤", { value0: data?.steps.length ?? 0 })}
              </p>}
            </div>
          </div>
          <div className="wb-script-actions">
            {data?.can_regenerate && <button className="wb-button wb-script-approve" type="button"
              disabled={regenerate.isPending} onClick={() => regenerate.mutate()}>
              <RotateCcw size={14} aria-hidden />{t("从历史轨迹重新生成草稿")}
            </button>}
            {data?.manual_replay && <button className="wb-button wb-script-approve" type="button" aria-expanded={replayOpen}
              onClick={() => setReplayOpen(open => !open)}>
              <Play size={14} aria-hidden />{t("试跑草稿")}
            </button>}
            {generation.bundle_ref && <a className="wb-button" href={`/api/tasks/${encodeURIComponent(taskId)}/script-generation/download`}>
              <Download size={14} aria-hidden />{t("下载脚本草稿")}
            </a>}
            {generation.verification_status === "verified_pending_review" && <button className="wb-button wb-script-approve" type="button"
              disabled={approve.isPending} onClick={() => approve.mutate()}>{t("人工批准登记")}</button>}
          </div>
        </div>}
        {replayOpen && data?.manual_replay && <ReplayDraftForm key={data.manual_replay.script_hash} taskId={taskId} draft={data.manual_replay}
          onClose={() => setReplayOpen(false)} onStarted={id => {
            setReplayOpen(false);
            onObservation(undefined);
            setRunId(id);
            setSection("replay");
            void cache.invalidateQueries({ queryKey: key });
            void cache.invalidateQueries({ queryKey: ["devices"] });
          }} />}
        {approve.isError && <p role="alert" className="wb-script-error">{t("脚本登记失败，请核对复验结果")}</p>}
        {regenerate.isError && <p role="alert" className="wb-script-error">{t("未能重新生成脚本草稿")}</p>}
        <TabsList className="wb-script-nav" aria-label={t("脚本录制与回放")}>
          <TabsTrigger value="record">{t("脚本步骤")}</TabsTrigger>
          {hasSource && <TabsTrigger value="source">{t("来源轨迹")}</TabsTrigger>}
          <TabsTrigger value="replay">{t("回放记录")}</TabsTrigger>
        </TabsList>
      </div>
      <TabsContent value="record" className="wb-dialogue wb-script-content">
        {query.isSuccess && !generation && <p className="text-text-mute text-sm">{t("该任务没有录制脚本。可在新建任务时选择录制脚本。")}</p>}
        {data?.steps.map((step, index) => <WorkbenchRoleDisclosure key={step.id}
          role={t("脚本生成器")} roleId="script-author" avatar="S" number={index + 1} summary={scriptAction(step.action, step.id)}
          onSelect={() => onObservation({ taskId,
            label: `${t("录制来源")} · ${t("第 {value0} 步", { value0: index + 1 })}`,
            frames: { before: step.before_ref, after: step.after_ref },
          })}>
          {step.source_step != null && <button type="button" className="wb-button mt-2" onClick={() => onSourceStep(step.source_step!)}>
            {t("在对话中查看来源步骤")}
          </button>}
          <ScriptFields fields={[["脚本步骤", step.id], ["前置条件", step.before], ["脚本动作", step.action], ["预期结果", step.after]]} />
        </WorkbenchRoleDisclosure>)}
        {review && <WorkbenchRoleDisclosure role="Reviewer" caption={`Reviewer · ${t("审查")}`}
          summary={review.reason || t("独立审查")} status={reviewStatus} failed={review.decision === "reject"}>
          <ScriptFields fields={[["审查", review]]} />
        </WorkbenchRoleDisclosure>}
      </TabsContent>
      {hasSource && <TabsContent value="source" className="wb-dialogue wb-script-content">
        {calls.map((call, index) => {
          const label = t("第 {value0} 步", { value0: index + 1 });
          const executor = call.executor;
          return <WorkbenchRoleCallMessage key={call.call_key} taskId={taskId} call={call} step={index + 1}
            onSelect={() => onObservation(executor?.dispatched_action || executor?.post_annotated_ref ? {
              taskId, label, frames: { before: call.observation?.som_ref, after: executor.post_annotated_ref },
            } : { ...referenceForCall(taskId, calls, call), label })}
            onVisual={visual => onObservation({
              ...referenceForCall(taskId, calls, call, visual), label: visual ? `${label} · ${visual.label}` : label,
            })} />;
        })}
      </TabsContent>}
      <TabsContent value="replay" className="wb-dialogue wb-script-content">
        {query.isSuccess && !run && <p className="text-text-mute text-sm">{t("暂无回放记录")}</p>}
        {run && <>
          <div className="wb-step-choices">
            {data?.runs.map(item => <button className="wb-button" key={item.task_id} type="button"
              aria-pressed={run.task_id === item.task_id} onClick={() => { setRunId(item.task_id); onObservation(undefined); }}>
              {runLabel(item)}
            </button>)}
            {run.kind === "manual" && <Link className="wb-button" to={`/tasks/${encodeURIComponent(run.task_id)}`}>{t("查看试跑任务")}</Link>}
          </div>
          <p className="text-sm" role="status">{t(stateLabel ?? run.status)}{run.reason ? ` · ${run.reason}` : ""}</p>
          {run.final_asserted === true && <p className="text-xs text-neon">{t("最终条件已验证")}</p>}
          {run.steps.map(step => {
            const expected = run.kind !== "manual" || run.script_hash === generation?.script_hash
              ? data?.steps.find(item => item.id === step.script_step_id)?.after : undefined;
            const select = (before: boolean) => onObservation({
              taskId: run.task_id, ref: before ? step.before_ref : step.after_ref,
              label: `${runLabel(run)} · #${step.seq} · ${t(before ? "操作前" : "操作后")}`,
            });
            const role = step.origin === "takeover" ? "Executor" : t("脚本执行器");
            const success = step.result?.success;
            return <WorkbenchRoleDisclosure key={step.seq} role={role}
              avatar={step.origin === "takeover" ? "E" : "S"} roleId={step.origin === "takeover" ? "executor" : "script"}
              caption={`${role} · ${t("回放")}`} number={step.seq}
              summary={scriptAction(step.action, step.script_step_id ?? t("脚本动作"))}
              onSelect={() => onObservation({ taskId: run.task_id,
                label: `${runLabel(run)} · #${step.seq}`,
                frames: { before: step.before_ref, after: step.after_ref },
              })}
              status={t(success === true ? "成功" : success === false ? "失败" : "已记录")} failed={success === false}>
              <div className="wb-step-choices">
                {step.before_ref && <button className="wb-button" type="button" onClick={() => select(true)}>{t("操作前")}</button>}
                {step.after_ref && <button className="wb-button" type="button" onClick={() => select(false)}>{t("操作后")}</button>}
              </div>
              <ScriptFields fields={[["脚本步骤", step.script_step_id], ["脚本动作", step.action], ["预期结果", expected], ["实际执行结果", step.result]]} />
            </WorkbenchRoleDisclosure>;
          })}
          {run.checks.map((check, index) => <WorkbenchRoleDisclosure role={t("脚本执行器")} roleId="script" avatar="S"
            key={`${check.step_id}:${check.attempt}:${index}`} caption={`${t("脚本执行器")} · ${t("回放检查")}`}
            summary={check.reason || check.execution || check.step_id} status={t(check.succeeded ? "成功" : "失败")} failed={!check.succeeded}
            onSelect={() => onObservation({ taskId: run.task_id,
              label: `${runLabel(run)} · ${check.step_id}`,
              frames: { before: check.before_ref, after: check.after_ref },
            })}>
            {(check.before_ref || check.after_ref) && <div className="wb-step-choices">
              {(["before", "after"] as const).map(side => {
                const ref = check[side === "before" ? "before_ref" : "after_ref"];
                const label = t(side === "before" ? "操作前" : "操作后");
                return ref && <button className="wb-button" key={side} type="button" onClick={() => onObservation({
                  taskId: run.task_id, ref, label: `${runLabel(run)} · ${check.step_id} · ${label}`,
                })}>{label}</button>;
              })}
            </div>}
            <ScriptFields fields={[["脚本步骤", check.step_id], ["设备回执", check.receipt]]} />
          </WorkbenchRoleDisclosure>)}
        </>}
      </TabsContent>
    </Tabs>
  </div>;
}
