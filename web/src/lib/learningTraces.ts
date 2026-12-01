import { t } from "./locale.ts";
// Rendering projections only; model statements never become execution outcomes.
export function object(value: unknown): Record<string, unknown> {
    return value != null && typeof value === "object" && !Array.isArray(value)
        ? value as Record<string, unknown> : {};
}
export function pretty(value: unknown): string {
    if (typeof value === "string") {
        try { return JSON.stringify(JSON.parse(value), null, 2); } catch { return value; }
    }
    return JSON.stringify(value ?? null, null, 2);
}
export function tracePayload(value: unknown): Record<string, unknown> {
    const record = object(value);
    return record.payload ? object(record.payload) : record;
}
export function transcriptMessages(value: unknown): Record<string, unknown>[] {
    const payload = tracePayload(value);
    const messages = Array.isArray(payload.messages) ? payload.messages
        : [...(Array.isArray(payload.phase_input) ? payload.phase_input : []),
           ...(Array.isArray(payload.history) ? payload.history : [])];
    return messages.map(object);
}

export function candidateStatusLabel(status?: string | null): string {
    switch (status) {
        case "pending": return "待审批";
        case "approved": return "已批准";
        case "rejected": return "已拒绝";
        default: return "状态未知";
    }
}

export function learningPhaseLabel(phase: string): string {
    switch (phase) {
        case "diagnosis": return "轨迹分析";
        case "history_reads": return "读取执行记录";
        case "candidate_review": return "候选审查";
        case "learning_outcome": return "学习结束";
        case "retained_conversation": return "历史学习会话";
        default: return phase;
    }
}

export function learningMetrics(cost: unknown) {
    const data = object(cost);
    const usage = object(data.provider_usage);
    const measured = (value: unknown) => typeof value === "number" ? value : undefined;
    const values = (Array.isArray(usage.records) ? usage.records : []).map(row => measured(object(row).total_tokens));
    const tokens = usage.unknown_responses === 0 ? measured(usage.total_tokens) ?? (
        values.length && values.every(value => value != null) ? values.reduce<number>((sum, value) => sum + (value ?? 0), 0) : undefined
    ) : undefined;
    return { calls: measured(data.calls), actions: measured(data.actions), seconds: measured(data.seconds), tokens,
        reserved: Boolean(data.calls_include_reserved_upper_bounds || data.actions_include_reserved_upper_bounds) };
}
export function learningCost(cost: unknown): string {
    const { calls, actions, seconds, tokens, reserved } = learningMetrics(cost);
    return t("{value0} 次请求 · {value1} 次动作 · {value2} s · tokens {value3}{value4}", {
        value0: calls ?? "unknown", value1: actions ?? "unknown", value2: seconds ?? "unknown",
        value3: tokens ?? "unknown", value4: reserved ? t(" · 含预留上界") : "",
    });
}
