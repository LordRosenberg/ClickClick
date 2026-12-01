import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import type { WorkbenchTask } from "@/api/client";
import { WorkbenchScreen, type WorkbenchObservation } from "@/components/WorkbenchScreen";
import { t } from "@/lib/locale";
import { clampScreenWidth, suggestedScreenWidth } from "@/lib/workbenchFeed";

function isDesktop(device: string | undefined): boolean {
  return /(?:windows|linux|macos|desktop)/i.test(device ?? "");
}

const historyWidthKey = "clickclick.workbench.history-width";
const defaultHistoryWidth = 224;
const minHistoryWidth = 176;

function savedHistoryWidth() {
  try {
    const value = Number(localStorage.getItem(historyWidthKey));
    return Number.isFinite(value) && value >= minHistoryWidth ? value : defaultHistoryWidth;
  } catch { return defaultHistoryWidth; }
}

export function WorkbenchLayout({ execution, composer, task, device, history, observation, onLive }: {
  execution: ReactNode; composer?: ReactNode; task?: WorkbenchTask; device?: string;
  history?: ReactNode; observation?: WorkbenchObservation; onLive?: () => void;
}) {
  const layout = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [aspect, setAspect] = useState<number>();
  const [manualWidth, setManualWidth] = useState<number>();
  const [historyWidth, setHistoryWidth] = useState(savedHistoryWidth);
  const [expanded, setExpanded] = useState(false);
  const [tab, setTab] = useState<"history" | "flow" | "screen">("flow");
  const desktop = isDesktop(device);
  const shape = aspect ?? (desktop ? 16 / 9 : 9 / 19.5);
  const maxHistoryWidth = width ? Math.max(minHistoryWidth, Math.min(460, width - 440 - 280 - 16)) : 460;
  const clampHistory = (value: number) => Math.round(Math.max(minHistoryWidth, Math.min(maxHistoryWidth, value)));
  const sidebarWidth = clampHistory(historyWidth);
  const availableWidth = width - (width > 960 && history ? sidebarWidth + 8 : 0);
  const preferred = suggestedScreenWidth(availableWidth, observation?.frames ? shape * 2 : shape, expanded);
  const screenWidth = manualWidth !== undefined && !expanded ? clampScreenWidth(availableWidth, manualWidth, false) : preferred;

  useEffect(() => {
    try { localStorage.setItem(historyWidthKey, String(historyWidth)); } catch { /* storage may be disabled */ }
  }, [historyWidth]);

  useEffect(() => {
    const element = layout.current;
    if (!element) return;
    const resize = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width));
    resize.observe(element);
    return () => resize.disconnect();
  }, []);

  return <>
    <div className="wb-tabs" role="group" aria-label={t("工作台视图")}>
      {history && <button type="button" className="wb-button" aria-pressed={tab === "history"} onClick={() => setTab("history")}>{t("任务历史")}</button>}
      <button type="button" className="wb-button" aria-pressed={tab === "flow"} onClick={() => setTab("flow")}>{t("执行流")}</button>
      <button type="button" className="wb-button" aria-pressed={tab === "screen"} onClick={() => setTab("screen")}>{t("设备画面")}</button>
    </div>
    <div ref={layout} className="wb-layout" data-tab={tab} style={{
      "--screen-width": width ? `${screenWidth}px` : "36%", "--history-width": `${sidebarWidth}px`,
    } as CSSProperties}>
      {history && <aside className="wb-history">{history}</aside>}
      {history && <div className="wb-divider wb-history-divider" role="separator" aria-label={t("调整任务列表宽度")}
        aria-orientation="vertical" aria-valuenow={sidebarWidth} aria-valuemin={minHistoryWidth} aria-valuemax={maxHistoryWidth}
        tabIndex={0} onDoubleClick={() => setHistoryWidth(defaultHistoryWidth)}
        onPointerDown={event => {
          event.preventDefault();
          event.currentTarget.focus();
          event.currentTarget.setPointerCapture(event.pointerId);
        }}
        onPointerMove={event => {
          if (!event.currentTarget.hasPointerCapture(event.pointerId) || !layout.current) return;
          setHistoryWidth(clampHistory(event.clientX - layout.current.getBoundingClientRect().left));
        }}
        onKeyDown={event => {
          if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
          event.preventDefault();
          setHistoryWidth(event.key === "Home" ? defaultHistoryWidth : event.key === "End" ? maxHistoryWidth :
            clampHistory(sidebarWidth + (event.key === "ArrowLeft" ? -24 : 24)));
        }}><span /></div>}
      <section className="wb-execution" aria-label={t("执行流")}>{execution}</section>
      <div className="wb-divider wb-screen-divider" role="separator" aria-label={t("调整设备画面宽度")} aria-orientation="vertical"
        aria-valuenow={screenWidth} aria-valuemin={280} aria-valuemax={clampScreenWidth(availableWidth, availableWidth, expanded)} tabIndex={0}
        onDoubleClick={() => { setManualWidth(undefined); setExpanded(false); }}
        onPointerDown={event => {
          event.preventDefault();
          event.currentTarget.focus();
          event.currentTarget.setPointerCapture(event.pointerId);
        }}
        onPointerMove={event => {
          if (!event.currentTarget.hasPointerCapture(event.pointerId) || !layout.current) return;
          const desired = layout.current.getBoundingClientRect().right - event.clientX;
          setExpanded(false);
          setManualWidth(clampScreenWidth(availableWidth, desired, false));
        }}
        onKeyDown={event => {
          if (!["ArrowLeft", "ArrowRight", "Home"].includes(event.key)) return;
          event.preventDefault();
          setExpanded(false);
          setManualWidth(event.key === "Home" ? undefined :
            clampScreenWidth(availableWidth, screenWidth + (event.key === "ArrowLeft" ? 24 : -24), false));
        }}><span /></div>
      <WorkbenchScreen task={task} device={device} expanded={expanded} observation={observation} onLive={onLive}
        onExpand={() => setExpanded(previous => !previous)} onAspect={setAspect} />
      {composer && <div className="wb-composer">{composer}</div>}
    </div>
  </>;
}
