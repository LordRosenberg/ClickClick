export type SetupRequest = <T>(path: string, body?: unknown) => Promise<T>;
export type Mode = "api" | "subscription";
// Shortcut names, not an account entitlement list. Keep custom IDs available.
// Sources: OpenAI's API model catalog and the bundled Codex model list.
const GPT_PRESETS = [
  ["gpt-6.2-sol", "GPT-6.2 Sol"],
  ["gpt-6.2-astra", "GPT-6.2 Astra"],
  ["gpt-6.1-terra", "GPT-6.1 Terra"],
  ["gpt-6.1-sol", "GPT-6.1 Sol"],
  ["gpt-6-astra", "GPT-6 Astra"],
  ["gpt-6-sol", "GPT-6 Sol"],
  ["gpt-6-luna", "GPT-6 Luna"],
  ["gpt-5.6-sol", "GPT-5.6 Sol"],
  ["gpt-5.6-terra", "GPT-5.6 Terra"],
  ["gpt-5.6-luna", "GPT-5.6 Luna"],
] as const;
export type ModelPreset = { id: string; label: string };
const subscriptionCatalogKey = "clickclick.subscription-model-catalog";
const codexCatalogUrl = "https://raw.githubusercontent.com/openai/codex/main/codex-rs/models-manager/models.json";
const gptSlug = /^gpt-\d[-.a-z0-9]{0,75}$/;

export function modelPresets(mode: Mode, subscriptionPresets?: ModelPreset[]) {
  if (mode === "subscription" && subscriptionPresets?.length) return subscriptionPresets;
  return GPT_PRESETS.map(([slug, label]) => ({ id: `${mode === "api" ? "openai" : "chatgpt"}/${slug}`, label }));
}

export function loadSubscriptionModelPresets(): ModelPreset[] | undefined {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(subscriptionCatalogKey) ?? "null");
    if (Array.isArray(saved) && saved.length && saved.every(model =>
      typeof model?.id === "string" && model.id.startsWith("chatgpt/") && gptSlug.test(model.id.slice(8)) &&
      typeof model.label === "string" && model.label.length <= 80)) return saved;
  } catch { /* Browser storage is optional. */ }
  return undefined;
}

export async function refreshSubscriptionModelPresets(): Promise<ModelPreset[]> {
  const response = await fetch(codexCatalogUrl, {
    cache: "no-store", credentials: "omit", referrerPolicy: "no-referrer", signal: AbortSignal.timeout(12_000),
  });
  if (!response.ok) throw new Error("Codex model catalog unavailable");
  const catalog: unknown = await response.json();
  const entries = catalog && typeof catalog === "object" && "models" in catalog ? catalog.models : undefined;
  const presets = new Map<string, ModelPreset>();
  if (Array.isArray(entries)) {
    for (const entry of entries) {
      if (entry?.visibility !== "list" || typeof entry.slug !== "string" || !gptSlug.test(entry.slug)) continue;
      const id = `chatgpt/${entry.slug}`;
      const label = typeof entry.display_name === "string" ? entry.display_name.trim().slice(0, 80) : "";
      if (!presets.has(id)) presets.set(id, { id, label: label || entry.slug });
    }
  }
  if (!presets.size) throw new Error("No selectable Codex models");
  const models = [...presets.values()];
  try { localStorage.setItem(subscriptionCatalogKey, JSON.stringify(models)); } catch { /* Browser storage is optional. */ }
  return models;
}
export const ROLE_LABELS = {
  default_model: "默认模型", manager_model: "Planner + Reviewer", executor_model: "Executor",
  skill_learner_model: "Skill Learner", skill_reviewer_model: "Skill Reviewer",
} as const;
export type Role = keyof typeof ROLE_LABELS;
export type ModelSettings = {
  id: string; base_url: string; api_key?: string; api_key_configured?: boolean; user_agent: string;
  stream: boolean; reasoning_supported: boolean; reasoning_effort: string; reasoning_summary: string;
  max_tokens: number | null; history_tokens: number | null; max_input_tokens: number | null;
  tool_choice: "required" | "auto"; allowed_openai_params: string[];
  extra_body: string | null; extra_body_configured?: boolean;
  credentials_from?: string;
};
export type Profile = Record<Role, string> & { models: ModelSettings[] };
export type RuntimeSettings = {
  hitl_enabled?: boolean;
  agent_architecture: "plan_executor" | "plan_reviewer";
  executor_context_tokens: number; chatgpt_history_tokens: number | null;
  default_task_executor_decisions?: number;
  default_task_model_calls: number | null; default_task_device_actions: number | null; default_task_seconds: number | null;
  learning_default_calls: number; learning_default_actions: number; learning_default_seconds: number;
};
export type JevSettings = {
  mode: "off" | "shadow" | "enforce"; base_url: string; model: string;
  api_key?: string; api_key_configured?: boolean; timeout_s: number; failure_policy: "bypass" | "rollback";
};
export type SettingsSummary = RuntimeSettings & { mode: Mode; profiles: Partial<Record<Mode, Profile>>; jev?: JevSettings };
const RUNTIME_KEYS: Array<keyof RuntimeSettings> = ["agent_architecture", "hitl_enabled", "executor_context_tokens", "chatgpt_history_tokens",
  "default_task_executor_decisions",
  "default_task_model_calls", "default_task_device_actions", "default_task_seconds",
  "learning_default_calls", "learning_default_actions", "learning_default_seconds"];

export function emptyModel(): ModelSettings {
  return { id: "", base_url: "", api_key: "", user_agent: "", stream: false, reasoning_supported: false,
    reasoning_effort: "", reasoning_summary: "", max_tokens: null, history_tokens: null, max_input_tokens: null,
    tool_choice: "required", allowed_openai_params: [], extra_body: null };
}
export function emptyProfile(mode: Mode = "api"): Profile {
  const model = emptyModel();
  model.id = "openai/gpt-5.6-sol";
  if (mode === "subscription") {
    // Same initial subscription example as the deployment guide; editable for
    // the account's actual model availability, never an entitlement claim.
    model.id = "chatgpt/gpt-5.6-sol"; model.stream = true;
    model.reasoning_supported = true; model.reasoning_effort = "high"; model.reasoning_summary = "concise";
  }
  return { models: [model], default_model: model.id, manager_model: "", executor_model: "",
    skill_learner_model: "", skill_reviewer_model: "" };
}
export function renameModel(profile: Profile, index: number, id: string): Profile {
  const model = profile.models[index];
  const old = model.id;
  const credentials_from = model.credentials_from || (model.api_key_configured ? old : undefined);
  const result = { ...profile, models: profile.models.map((model, i) => i === index ? { ...model, id, credentials_from } : model) };
  for (const role of Object.keys(ROLE_LABELS) as Role[]) {
    if (result[role] === old && (old !== "" || role === "default_model")) result[role] = id;
  }
  return result;
}
export function roleModelOptions(mode: Mode, profile: Profile, presets = modelPresets(mode)) {
  const ids = new Set(presets.map(model => model.id));
  return [...presets, ...profile.models.filter(model => model.id && !ids.has(model.id))
    .map(model => ({ id: model.id, label: model.id }))];
}
export function resolvedRoleModel(profile: Profile, role: Role): string {
  if (role === "skill_reviewer_model") return profile.skill_reviewer_model || resolvedRoleModel(profile, "skill_learner_model");
  if (role === "skill_learner_model") return profile.skill_learner_model || resolvedRoleModel(profile, "manager_model");
  return profile[role] || profile.default_model;
}
export function selectRoleModel(profile: Profile, role: Role, id: string, mode: Mode, presets = modelPresets(mode)): Profile {
  if (!id || profile.models.some(model => model.id === id)) return { ...profile, [role]: id };
  if (!presets.some(model => model.id === id)) return profile;
  return addRoleModel(profile, role, id, mode);
}
export function selectCustomRoleModel(profile: Profile, role: Role, name: string, mode: Mode): Profile {
  const value = name.trim();
  const id = value.includes("/") ? value : `${mode === "api" ? "openai" : "chatgpt"}/${value}`;
  if (!value || id.length > 200 || !/^[^\s/]+\/\S+$/.test(id) || /[\x00-\x1f\x7f]/.test(id)) {
    throw new Error("请输入有效的模型名称或服务商/模型 ID，不要包含空格。");
  }
  if ((mode === "subscription") !== id.startsWith("chatgpt/") || id.startsWith("subscription/")) {
    throw new Error("模型前缀与接入方式不一致：订阅使用 chatgpt/，API 使用对应服务商前缀。");
  }
  if (profile.models.some(model => model.id === id)) return { ...profile, [role]: id };
  return addRoleModel(profile, role, id, mode);
}
function addRoleModel(profile: Profile, role: Role, id: string, mode: Mode): Profile {
  const source = profile.models.find(model => model.id === profile.default_model) ?? profile.models[0];
  const model = { ...(source ?? emptyModel()), id };
  if (mode === "api") model.credentials_from = source?.credentials_from || (source?.api_key_configured ? source.id : undefined);
  return { ...profile, [role]: id, models: [...profile.models, model] };
}
export function settingsPayload(mode: Mode, profile: Profile, runtime: RuntimeSettings, jev?: JevSettings) {
  const values = Object.fromEntries(RUNTIME_KEYS.map(key => [key, runtime[key]]));
  const jevValues = jev ? { mode: jev.mode, base_url: jev.base_url, model: jev.model,
    api_key: jev.api_key ?? "", timeout_s: jev.timeout_s, failure_policy: jev.failure_policy } : undefined;
  return { ...values, ...profile, mode, ...(jevValues ? { jev: jevValues } : {}), models: profile.models.map(({ api_key_configured: _key,
    extra_body_configured: _extra, ...model }) => ({ ...model, api_key: model.api_key ?? "" })) };
}
