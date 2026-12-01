import { useEffect, useId, useState, type ReactNode } from "react";
import { Check, ChevronRight, CircleAlert, Copy } from "lucide-react";
import { t } from "@/lib/locale";

function InputBranch({ label, preview, value, children }: {
  label: string; preview: string; value: object | string; children: () => ReactNode;
}) {
  const childId = useId();
  const [open, setOpen] = useState(false);
  const [copyStatus, setCopyStatus] = useState<"copied" | "failed">();
  useEffect(() => {
    if (!copyStatus) return;
    const timer = window.setTimeout(() => setCopyStatus(undefined), 2200);
    return () => window.clearTimeout(timer);
  }, [copyStatus]);
  const copyLabel = t("复制 {value0}", { value0: label });
  const feedback = copyStatus === "copied" ? t("已复制") : copyStatus === "failed" ? t("复制失败") : "";
  const CopyIcon = copyStatus === "copied" ? Check : copyStatus === "failed" ? CircleAlert : Copy;
  async function copyValue() {
    try {
      const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
      await navigator.clipboard.writeText(text);
      setCopyStatus("copied");
    } catch {
      setCopyStatus("failed");
    }
  }
  return <div className="wb-json-branch">
    <div className="wb-json-branch-header">
      <button type="button" className="wb-json-toggle" aria-expanded={open} aria-controls={childId}
        onClick={() => setOpen(previous => !previous)}>
        <ChevronRight size={14} aria-hidden />
        <span className="wb-json-key">{label}</span>
        <span className="wb-json-preview">{preview}</span>
      </button>
      <button type="button" className="wb-json-copy" data-copy-status={copyStatus} aria-label={copyLabel}
        title={feedback || copyLabel} onClick={() => void copyValue()}>
        <CopyIcon size={14} aria-hidden />
      </button>
      <span className="sr-only" role="status">{feedback}</span>
    </div>
    <div id={childId} className="wb-json-children" hidden={!open}>{open && children()}</div>
  </div>;
}

function InputNode({ label, value }: { label: string; value: unknown }) {
  if (value !== null && typeof value === "object") {
    const array = Array.isArray(value);
    const count = array ? value.length : Object.keys(value).length;
    if (count > 0) {
      const preview = t(array ? "{value0} 项" : "{value0} 个字段", { value0: count });
      return <InputBranch label={label} preview={preview} value={value}>
        {() => Object.entries(value).map(([key, item]) =>
          <InputNode key={key} label={array ? `[${key}]` : key} value={item} />)}
      </InputBranch>;
    }
  }
  if (typeof value === "string" && (value.length > 120 || /[\r\n]/.test(value))) {
    const firstLine = value.split(/[\r\n]/, 1)[0];
    const preview = `${firstLine.slice(0, 72)}…`;
    return <InputBranch label={label} preview={preview} value={value}>{() => <pre>{value}</pre>}</InputBranch>;
  }
  return <div className="wb-json-leaf">
    <span className="wb-json-key">{label}</span>
    <code>{JSON.stringify(value)}</code>
  </div>;
}

function isRequestSection(value: unknown): value is { name: string; message: unknown } {
  return value !== null && typeof value === "object" && "name" in value &&
    typeof value.name === "string" && Object.hasOwn(value, "message") && Object.keys(value).length === 2;
}

export function HarnessInputTree({ value, label = t("模型输入") }: { value: unknown; label?: string }) {
  const sections = Array.isArray(value) && value.length > 0 && value.every(isRequestSection)
    ? value : [{ name: label, message: value }];
  return <div className="wb-json-tree">
    {sections.map(({ name, message }, index) => <InputNode key={index} label={name} value={message} />)}
  </div>;
}
