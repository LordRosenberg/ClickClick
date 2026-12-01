import { useEffect, useState } from "react";
import { Maximize2, Minimize2, Monitor, RotateCcw } from "lucide-react";
import { artifactUrl, type WorkbenchTask } from "@/api/client";
import { t } from "@/lib/locale";
import { taskIsNonterminal } from "@/lib/taskLifecycle";
import { startTaskPreview, type PreviewView } from "@/lib/taskPreview";
import type { StepFrameSide } from "@/lib/workbenchFeed";

export type WorkbenchObservation = {
  taskId: string; label: string; ref?: string | null;
  comparison?: { side: StepFrameSide; onChange: (side: StepFrameSide) => void };
  frames?: Partial<Record<StepFrameSide, string | null>>;
};

function ComparisonFrame({ src, label, actualSize }: { src?: string; label: string; actualSize: boolean }) {
  const [broken, setBroken] = useState(false);
  const available = Boolean(src) && !broken;
  return <figure>
    <figcaption>{label}</figcaption>
    <div className={actualSize && available ? "wb-screen-image actual-size" : "wb-screen-image"}
      tabIndex={actualSize && available ? 0 : undefined}>
      {available ? <img src={src} alt={label} draggable={false} onError={() => setBroken(true)} />
        : <div className="wb-screen-empty"><Monitor size={22} aria-hidden />{t("当前步骤没有已保存的截图")}</div>}
    </div>
  </figure>;
}

export function WorkbenchScreen({ task, device, expanded, onExpand, onAspect, observation, onLive }: {
  task?: WorkbenchTask; device?: string;
  expanded: boolean; onExpand: () => void; onAspect: (aspect: number) => void;
  observation?: WorkbenchObservation; onLive?: () => void;
}) {
  const [preview, setPreview] = useState<PreviewView>();
  const [broken, setBroken] = useState<string>();
  const [actualSize, setActualSize] = useState(false);
  const enabled = !observation && task?.preview_supported && taskIsNonterminal(task.status);
  const id = task?.id;
  useEffect(() => {
    if (id && enabled) return startTaskPreview(id, setPreview);
  }, [id, enabled]);

  const last = enabled ? preview?.imageUrl : null;
  const saved = task?.screenshot?.ref && artifactUrl(task.screenshot.ref, id);
  const live = Boolean(last && preview?.live && preview.ageMs < 2500);
  const selected = observation?.ref && artifactUrl(observation.ref, observation.taskId);
  const frame = observation ? (selected !== broken ? selected : null) :
    last && last !== broken ? last : saved !== broken ? saved : null;
  const screenStatus = observation ? observation.label : frame && frame === last
    ? live ? t("实时画面") : t("最后一帧")
    : frame ? t("最近截图")
    : !task ? t("派发后显示设备画面")
    : enabled ? t(preview?.error ? "画面暂时不可用" : "等待设备画面")
    : t("暂无任务截图");
  const timestamp = !observation && frame && (frame === last
    ? t("{value0} 秒前更新", { value0: Math.floor((preview?.ageMs ?? 0) / 1000) })
    : task?.screenshot?.recorded_at
      ? new Date(task.screenshot.recorded_at * 1000).toLocaleTimeString()
      : null);
  const returnLabel = t(task?.preview_supported && taskIsNonterminal(task.status) ? "回到实时" : "返回任务画面");
  const comparison = observation?.comparison;
  const paired = observation?.frames;
  const canZoom = Boolean(frame || paired?.before || paired?.after);
  const frameLabel = comparison ? `${screenStatus} · ${t(comparison.side === "before" ? "操作前" : "操作后")}` : screenStatus;

  return <section className="wb-screen" aria-label={t("设备画面")}>
    <header className="wb-screen-header">
      <div className="min-w-0">
        <h2 className="truncate text-sm font-semibold">{t("设备画面")}{device && <span className="ml-2 font-normal text-text-mute">{device}</span>}</h2>
        <p className="mt-1 flex items-center gap-2 text-xs text-text-mute">
          <span className={live && frame === last ? "wb-screen-dot is-live" : "wb-screen-dot"} />
          {screenStatus}
          {timestamp && <span>· {timestamp}</span>}
        </p>
      </div>
      <div className="flex items-center gap-1">
        {observation && <button type="button" className="wb-button wb-screen-return" onClick={onLive}
          title={returnLabel} aria-label={returnLabel}><RotateCcw size={14} aria-hidden /><span>{returnLabel}</span></button>}
        <button type="button" className="wb-button" disabled={!canZoom} aria-pressed={!actualSize}
          onClick={() => setActualSize(false)}>{t("适应")}</button>
        <button type="button" className="wb-button" disabled={!canZoom} aria-pressed={actualSize}
          onClick={() => setActualSize(true)}>100%</button>
        <button type="button" className="wb-button wb-expand" aria-pressed={expanded} onClick={onExpand}
          title={t(expanded ? "还原画面大小" : "放大画面")} aria-label={t(expanded ? "还原画面大小" : "放大画面")}>
          {expanded ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
        </button>
      </div>
    </header>
    {comparison && <div className="wb-screen-comparison" role="group" aria-label={t("步骤截图")}>
      <span aria-hidden="true">{t("步骤截图")}</span>
      <div className="wb-step-frame-switch">
        {(["before", "after"] as const).map(side => <button key={side} className="wb-step-frame-option"
          type="button" aria-pressed={comparison.side === side} onClick={() => comparison.onChange(side)}>
          {t(side === "before" ? "操作前" : "操作后")}
        </button>)}
      </div>
    </div>}
    {paired && observation ? <div className="wb-screen-pair" role="group" aria-label={t("步骤截图")}>
      {(["before", "after"] as const).map(side => {
        const ref = paired[side];
        const src = ref ? artifactUrl(ref, observation.taskId) : undefined;
        return <ComparisonFrame key={`${side}:${src ?? ""}`} src={src} actualSize={actualSize}
          label={t(side === "before" ? "操作前" : "操作后")} />;
      })}
    </div> : <div className={actualSize && frame ? "wb-screen-image actual-size" : "wb-screen-image"} tabIndex={actualSize && frame ? 0 : undefined}>
      {frame ? <img src={frame} alt={frameLabel} draggable={false}
        onLoad={event => {
          const image = event.currentTarget;
          if (image.naturalHeight) onAspect(image.naturalWidth / image.naturalHeight);
        }} onError={() => setBroken(frame)} />
        : <div className="wb-screen-empty"><Monitor size={28} aria-hidden />{observation ? t("当前步骤没有已保存的截图") : screenStatus}</div>}
    </div>}
  </section>;
}
