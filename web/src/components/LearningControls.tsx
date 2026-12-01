import { t } from "@/lib/locale";
import { useLocale } from "@/lib/useLocale";
import { useEffect, useId, useState } from "react";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ChevronDown, FileBarChart, Sparkles } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  cancelTask, cancelTaskSkillLoop, getLearningContribution, getLearningPreferences, getLearningDefaults,
  getTaskSkillLoop, learnFromTask,
} from "@/api/client";
import { skillLoopApiError, skillLoopIsActive, skillLoopReasonLabel, skillLoopStatusLabel } from "@/lib/skillLoop";
import "./skillLearning.css";

const origins = {
  reused: "已复用验证过的用例。",
  recorded: "已补录并登记用例。",
  existing: "已验证并登记现有用例。",
};

export function LearningControls({ taskId }: { taskId: string }) {
  useLocale();
  const qc = useQueryClient();
  const prefs = useQuery({ queryKey: ["learning-preferences"], queryFn: getLearningPreferences });
  const defaults = useQuery({ queryKey: ["learning-defaults"], queryFn: getLearningDefaults });
  const loopKey = ["skill-loop", taskId];
  const loopQuery = useQuery({
    queryKey: loopKey,
    queryFn: () => getTaskSkillLoop(taskId),
    refetchInterval: query => skillLoopIsActive(query.state.data?.closure) ? 1500 : false,
  });
  const loop = loopQuery.data?.closure;
  const modeName = useId();
  const [panel, setPanel] = useState<"learn" | "report" | null>(null);
  const [runRegression, setRunRegression] = useState(false);
  const [acceptCost, setAcceptCost] = useState(false);
  const [allowDevice, setAllowDevice] = useState(false);
  const [calls, setCalls] = useState(24);
  const [actions, setActions] = useState(30);
  const [seconds, setSeconds] = useState(900);
  const [preview, setPreview] = useState<Record<string, unknown> | null>(null);
  const [budgetEdited, setBudgetEdited] = useState(false);
  useEffect(() => {
    if (defaults.data && !budgetEdited) {
      setCalls(defaults.data.max_calls); setActions(defaults.data.max_actions); setSeconds(defaults.data.max_seconds);
    }
  }, [defaults.data, budgetEdited]);
  useEffect(() => { if (!prefs.data?.contribution_enabled) setPreview(null); }, [prefs.data?.contribution_enabled]);
  const learningMutationKey = ["skill-learning", taskId];
  const learningOnDevice = useIsMutating({
    mutationKey: learningMutationKey,
    predicate: mutation => mutation.state.variables === false,
  }) > 0;
  const optimize = useMutation({
    mutationKey: learningMutationKey,
    mutationFn: (regression: boolean) => learnFromTask(taskId, { accept_model_cost: acceptCost,
      allow_device_operations: allowDevice, max_calls: calls, max_actions: actions, max_seconds: seconds,
      run_regression: regression }),
    onSuccess: result => {
      if (result.closure) qc.setQueryData(loopKey, { closure: result.closure });
      void qc.invalidateQueries({ queryKey: ["learning-traces", taskId] });
      if (!result.closure) {
        void qc.invalidateQueries({ queryKey: ["skills"] });
        void qc.invalidateQueries({ queryKey: ["skill-links", taskId] });
      }
    },
    onSettled: () => qc.invalidateQueries({ queryKey: loopKey }),
  });
  const stop = useMutation({
    mutationFn: async (regression: boolean) => regression ? cancelTaskSkillLoop(taskId) : cancelTask(taskId),
    onSuccess: result => { if ("closure" in result) qc.setQueryData(loopKey, result); },
    onSettled: () => qc.invalidateQueries({ queryKey: loopKey }),
  });
  const contribution = useMutation({
    mutationFn: () => getLearningContribution(taskId),
    onSuccess: setPreview,
  });
  const validBudget = Number.isInteger(calls) && calls >= 12 && calls <= 64 &&
    Number.isInteger(actions) && actions >= 1 && actions <= 100 &&
    Number.isInteger(seconds) && seconds >= 30 && seconds <= 1800;
  const loopStatus = loop?.status;
  const active = skillLoopIsActive(loop);
  const starting = optimize.isPending || learningOnDevice;
  const stoppingOnDevice = stop.data && "cancel_requested" in stop.data && stop.data.cancel_requested;
  useEffect(() => {
    if (loopStatus && loopStatus !== "queued" && loopStatus !== "running") {
      void qc.invalidateQueries({ queryKey: ["skills"] });
      void qc.invalidateQueries({ queryKey: ["learning-traces", taskId] });
      void qc.invalidateQueries({ queryKey: ["skill-links", taskId] });
    }
  }, [loopStatus, qc, taskId]);
  const deviceResult = !runRegression && optimize.variables === false ? optimize.data : undefined;
  const deviceHasCandidate = deviceResult?.reason === "awaiting_human_approval" && deviceResult.pending_id;
  const loopHasCandidate = loop?.status === "awaiting_publication_review" && loop.pending_id;
  const deviceReasonLabel = deviceHasCandidate ? "本次学习已生成候选。" : skillLoopReasonLabel(deviceResult?.reason);
  const loopReasonLabel = loopHasCandidate ? undefined : skillLoopReasonLabel(loop?.reason);
  return (
    <div className="learning-controls">
      <div className="learning-controls-actions">
        <button type="button" aria-expanded={panel === "learn"} aria-controls={`${modeName}-learn`}
          onClick={() => setPanel(panel === "learn" ? null : "learn")}>
          <Sparkles size={15} aria-hidden />{t("Skills 自学习")}<ChevronDown size={14} aria-hidden />
        </button>
        <button type="button" aria-expanded={panel === "report"} aria-controls={`${modeName}-report`}
          onClick={() => setPanel(panel === "report" ? null : "report")}>
          <FileBarChart size={15} aria-hidden />{t("任务统计报告")}<ChevronDown size={14} aria-hidden />
        </button>
        {(active || learningOnDevice) && panel !== "learn" && <span role="status" className="text-xs text-text-mute">{t("学习运行中")}</span>}
      </div>
      <section hidden={panel !== "learn"} id={`${modeName}-learn`} className="learning-controls-body">
        <fieldset className="learning-controls-config" disabled={starting || active}>
          <fieldset className="learning-mode-grid">
            <legend>{t("学习方式")}</legend>
            {[
              { regression: false, title: "在原任务设备上学习", description: "从任务记录提炼改进，必要时在原设备上核对。" },
              { regression: true, title: "在专用模拟器上回归", description: "从同一快照对比旧版和候选 Skill。" },
            ].map(mode => <label className="learning-mode" key={mode.title}>
              <input type="radio" name={modeName} checked={runRegression === mode.regression}
                onChange={() => { setRunRegression(mode.regression); setAllowDevice(false); }} />
              <span><strong>{t(mode.title)}</strong><small>{t(mode.description)}</small></span>
            </label>)}
          </fieldset>
          <fieldset className="learning-budget-grid">
            <legend>{t("运行预算")}</legend>
            <label>{t("模型请求上限")}<input type="number" min={12} max={64} value={calls} onChange={e => { setBudgetEdited(true); setCalls(Number(e.target.value)); }} /></label>
            <label>{t("动作上限")}<input type="number" min={1} max={100} value={actions} onChange={e => { setBudgetEdited(true); setActions(Number(e.target.value)); }} /></label>
            <label>{t("总时限（秒）")}<input type="number" min={30} max={1800} value={seconds} onChange={e => { setBudgetEdited(true); setSeconds(Number(e.target.value)); }} /></label>
          </fieldset>
          <fieldset className="learning-consent">
            <legend>{t("本次授权")}</legend>
            <label><input type="checkbox" checked={acceptCost} onChange={e => setAcceptCost(e.target.checked)} /> {t("接受上述预算内的模型开销")}</label>
            <label><input type="checkbox" checked={allowDevice} onChange={e => setAllowDevice(e.target.checked)} /> {t(runRegression ? "授权本次运行操作测试设备" : "授权本次学习操作原任务设备")}</label>
          </fieldset>
        </fieldset>
        <div className="learning-controls-footer">
          <Button type="button" size="sm" disabled={!acceptCost || !allowDevice || !validBudget || starting || active}
            onClick={() => { stop.reset(); optimize.mutate(runRegression); }}>{starting ? t("正在启动学习…") : t("开始学习")}</Button>
          {(active || learningOnDevice) && <Button type="button" variant="outline" size="sm"
            disabled={stop.isPending || (learningOnDevice ? Boolean(stoppingOnDevice) : loop?.phase === "cancelling")}
            onClick={() => stop.mutate(!learningOnDevice)}>{t("停止本次学习")}</Button>}
        </div>
        {learningOnDevice && <p role="status">{t(stoppingOnDevice ? "正在停止 Skills 自学习…" : "正在使用原任务设备学习…")}</p>}
        {deviceResult && <div role="status" className="space-y-1">
          <p>{t(deviceReasonLabel ?? (deviceResult.ok ? "原设备学习已结束。" : "本次 Skills 自学习未能完成。"))}</p>
          {!deviceReasonLabel && deviceResult.reason && <p className="break-words text-text-mute">{deviceResult.reason}</p>}
          {deviceResult.reason === "awaiting_human_approval" && deviceResult.pending_id && (
            <Link className="text-cyan hover:underline" to={`/skills?id=${encodeURIComponent(deviceResult.pending_id)}&tab=pending`}>
              {t("查看候选详情")}
            </Link>
          )}
        </div>}
        {loop && (runRegression || active) && <div role="status" className="space-y-1">
          <p>{t(loopHasCandidate ? "配对回归已通过。" : skillLoopStatusLabel(loop))}</p>
          {loop.case_origin && <p className="text-text-mute">{t(origins[loop.case_origin])}</p>}
          {loopReasonLabel && <p className="text-text-mute">{t(loopReasonLabel)}</p>}
          {loop.reason && !loopReasonLabel && !active && !loopHasCandidate && (
            <details className="text-text-mute">
              <summary>{t("查看结束原因")}</summary>
              <p className="break-words font-mono">{loop.reason}</p>
            </details>
          )}
          {loop.status === "awaiting_publication_review" && loop.pending_id && (
            <Link className="text-cyan hover:underline" to={`/skills?id=${encodeURIComponent(loop.pending_id)}&tab=pending`}>
              {t("查看候选详情")}
            </Link>
          )}
        </div>}
        {(runRegression || active) && loopQuery.isError && <p role="alert" className="text-err">{t("无法读取 Skills 自学习状态。")}</p>}
        {[optimize.error, stop.error].map((error, i) => error && <p key={i} role="alert" className="text-err">{t(skillLoopApiError(error))}</p>)}
        {defaults.error && <p className="text-err" role="alert">{String(defaults.error)}</p>}
      </section>
      <section hidden={panel !== "report"} id={`${modeName}-report`} className="learning-controls-body">
        <p>{t("报告导出默认关闭；报告不包含指令、截图、输入内容或设备标识。可手动下载后用于反馈，不会自动上传。")}</p>
        {prefs.data && !prefs.data.contribution_enabled && <Link className="text-cyan hover:underline" to="/setup">{t("打开导出设置")}</Link>}
        <Button variant="outline" size="sm" className="w-fit" disabled={!prefs.data?.contribution_enabled || contribution.isPending}
          onClick={() => contribution.mutate()}>{t("预览任务统计报告")}</Button>
        {preview && prefs.data?.contribution_enabled && <div>
          <pre className="max-h-48 overflow-auto whitespace-pre-wrap">{JSON.stringify(preview, null, 2)}</pre>
          <Button variant="outline" size="sm" onClick={() => {
            const blob = new Blob([JSON.stringify(preview, null, 2)], { type: "application/json" });
            const url = URL.createObjectURL(blob);
            const link = document.createElement("a"); link.href = url; link.download = "learning-contribution.json";
            link.click(); URL.revokeObjectURL(url);
          }}>{t("下载报告")}</Button>
        </div>}
        {[prefs.error, contribution.error].filter(Boolean).map((error, i) =>
          <p key={i} className="text-err">{String(error)}</p>)}
      </section>
    </div>
  );
}
