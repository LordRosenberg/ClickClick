import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { approveScriptGeneration, getScriptActivity } from "@/api/client";
import type { RoleCall } from "@/api/types";
import type { WorkbenchObservation } from "@/components/WorkbenchScreen";
import { HarnessInputTree } from "@/components/HarnessInputTree";
import { WorkbenchRoleDisclosure, WorkbenchRoleMessage } from "@/components/WorkbenchRoleMessage";
import { referenceForCall, WorkbenchRoleCallMessage } from "@/components/WorkbenchTaskPanels";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { taskStatusLabel } from "@/lib/taskLifecycle";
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

export function WorkbenchScriptPanel({ taskId, calls, onObservation, onSourceStep }: {
  taskId: string; calls: RoleCall[]; onObservation: (frame?: WorkbenchObservation) => void; onSourceStep: (step: number) => void;
}) {
  const cache = useQueryClient();
  const [attempt, setAttempt] = useState<number>();
  const key = ["script-activity", taskId];
  const query = useQuery({
    queryKey: key,
    queryFn: () => getScriptActivity(taskId),
    refetchInterval: ({ state }) => ["waiting", "queued", "running", "verifying"].includes(state.data?.generation?.status ?? "") ? 1500 : false,
  });
  const approve = useMutation({
    mutationFn: () => approveScriptGeneration(taskId),
    onSuccess: () => void cache.invalidateQueries({ queryKey: key }),
  });
  const data = query.data;
  const generation = data?.generation;
  const run = data?.runs.find(item => item.attempt === attempt) ?? data?.runs.at(-1);
  const stateLabel = run && (taskStatusLabel[run.status as keyof typeof taskStatusLabel] || run.status);
  return <div className="space-y-3">
    {query.isPending && <p className="text-sm text-text-mute" role="status">{t("正在读取录制脚本状态…")}</p>}
    {query.isError && <p role="alert" className="text-err">{t("无法读取录制脚本状态")}</p>}
    {generation && <WorkbenchRoleMessage role="ClickClick" caption={`ClickClick · ${t("录制")}`}>
      <p className="wb-feed-step" role="status">{t(scriptVerificationMessages[generation.verification_status ?? ""] ?? scriptMessages[generation.status])}</p>
      <div className="wb-step-choices mt-2 items-center">
        {(generation.verification_reason || generation.reason) && <span className="text-xs text-text-mute">{generation.verification_reason || generation.reason}</span>}
        {generation.bundle_ref && <a className="wb-button" href={`/api/tasks/${encodeURIComponent(taskId)}/script-generation/download`}>{t("下载脚本草稿")}</a>}
        {generation.verification_status === "verified_pending_review" && <button className="wb-button" type="button"
          disabled={approve.isPending} onClick={() => approve.mutate()}>{t("批准登记脚本")}</button>}
        {approve.isError && <span role="alert" className="text-err">{t("脚本登记失败，请核对复验结果")}</span>}
      </div>
    </WorkbenchRoleMessage>}
    <Tabs defaultValue="record" onValueChange={() => onObservation(undefined)}>
      <TabsList aria-label={t("脚本录制与回放")}>
        <TabsTrigger value="record">{t("录制")}</TabsTrigger>
        <TabsTrigger value="replay">{t("回放")}</TabsTrigger>
      </TabsList>
      <TabsContent value="record" className="wb-dialogue">
        {query.isSuccess && !generation && <p className="text-text-mute text-sm">{t("该任务没有录制脚本。可在新建任务时选择录制脚本。")}</p>}
        {!!data?.steps.length && calls.length > 0 && <details className="wb-step-card">
          <summary className="cursor-pointer text-sm">{t("录制来源")}</summary>
          <div className="wb-dialogue pt-2">{calls.map((call, index) => {
            const label = t("第 {value0} 步", { value0: index + 1 });
            const executor = call.executor;
            return <WorkbenchRoleCallMessage key={call.call_key} taskId={taskId} call={call} step={index + 1}
              onSelect={() => onObservation(executor?.dispatched_action || executor?.post_annotated_ref ? {
                taskId, label, frames: { before: call.observation?.som_ref, after: executor.post_annotated_ref },
              } : { ...referenceForCall(taskId, calls, call), label })}
              onVisual={visual => onObservation({
                ...referenceForCall(taskId, calls, call, visual), label: visual ? `${label} · ${visual.label}` : label,
              })} />;
          })}</div>
        </details>}
        {data?.steps.map((step, index) => <WorkbenchRoleDisclosure key={step.id}
          role="Learner" caption={`Learner · ${t("录制")}`} number={index + 1} summary={scriptAction(step.action, step.id)}
          onSelect={() => onObservation({ taskId,
            label: `${t("录制来源")} · ${t("第 {value0} 步", { value0: index + 1 })}`,
            frames: { before: step.before_ref, after: step.after_ref },
          })}>
          {step.source_step != null && <button type="button" className="wb-button mt-2" onClick={() => onSourceStep(step.source_step!)}>
            {t("在对话中查看来源步骤")}
          </button>}
          <ScriptFields fields={[["脚本步骤", step.id], ["前置条件", step.before], ["脚本动作", step.action], ["预期结果", step.after]]} />
        </WorkbenchRoleDisclosure>)}
        {data?.review && <WorkbenchRoleDisclosure role="Reviewer" caption={`Reviewer · ${t("审查")}`}
          summary={data.review.reason || t("审查")} status={data.review.decision ?? undefined}>
          <ScriptFields fields={[["审查", data.review]]} />
        </WorkbenchRoleDisclosure>}
      </TabsContent>
      <TabsContent value="replay" className="wb-dialogue">
        {query.isSuccess && !run && <p className="text-text-mute text-sm">{t("暂无回放记录")}</p>}
        {run && <>
          <div className="wb-step-choices">
            {data?.runs.map(item => <button className="wb-button" key={item.attempt} type="button"
              aria-pressed={run.attempt === item.attempt} onClick={() => { setAttempt(item.attempt); onObservation(undefined); }}>
              {t("回放 {value0}", { value0: item.attempt })}
            </button>)}
          </div>
          <p className="text-sm" role="status">{t(stateLabel ?? run.status)}{run.reason ? ` · ${run.reason}` : ""}</p>
          {run.final_asserted === true && <p className="text-xs text-neon">{t("最终条件已验证")}</p>}
          {run.steps.map(step => {
            const expected = data?.steps.find(item => item.id === step.script_step_id)?.after;
            const select = (before: boolean) => onObservation({
              taskId: run.task_id, ref: before ? step.before_ref : step.after_ref,
              label: `${t("回放 {value0}", { value0: run.attempt })} · #${step.seq} · ${t(before ? "操作前" : "操作后")}`,
            });
            const role = step.origin === "takeover" ? "Executor" : t("脚本执行器");
            const success = step.result?.success;
            return <WorkbenchRoleDisclosure key={step.seq} role={role}
              avatar={step.origin === "takeover" ? "E" : "S"} roleId={step.origin === "takeover" ? "executor" : "script"}
              caption={`${role} · ${t("回放")}`} number={step.seq}
              summary={scriptAction(step.action, step.script_step_id ?? t("脚本动作"))}
              onSelect={() => onObservation({ taskId: run.task_id,
                label: `${t("回放 {value0}", { value0: run.attempt })} · #${step.seq}`,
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
              label: `${t("回放 {value0}", { value0: run.attempt })} · ${check.step_id}`,
              frames: { before: check.before_ref, after: check.after_ref },
            })}>
            {(check.before_ref || check.after_ref) && <div className="wb-step-choices">
              {(["before", "after"] as const).map(side => {
                const ref = check[side === "before" ? "before_ref" : "after_ref"];
                const label = t(side === "before" ? "操作前" : "操作后");
                return ref && <button className="wb-button" key={side} type="button" onClick={() => onObservation({
                  taskId: run.task_id, ref, label: `${t("回放 {value0}", { value0: run.attempt })} · ${check.step_id} · ${label}`,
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
