"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

JsonContainer = TypeVar("JsonContainer", dict, list)

# LiteLLM ChatGPT OAuth reads this env var for the token storage directory.
CHATGPT_TOKEN_DIR_ENV = "CHATGPT_TOKEN_DIR"

# .env JSON blobs commonly grow a trailing comma after the last property.
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def _loads_json(raw: str) -> Any:
    """Parse JSON, retrying once after stripping trailing commas."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        repaired = _TRAILING_COMMA.sub(r"\1", raw)
        if repaired == raw:
            raise
        return json.loads(repaired)


def _parse_json_container(raw: str, expected: type[JsonContainer]) -> JsonContainer | None:
    """Return one JSON object/array of the expected shape, or ``None``."""
    if not raw:
        return None
    try:
        value: Any = _loads_json(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, expected) else None


class Settings(BaseSettings):
    """Operator-controlled deployment and integration settings.

    Runtime policies and algorithm thresholds intentionally do not live here:
    once a rule is established, its owning module provides the canonical
    default.  This keeps environment configuration focused on values an
    operator may legitimately need to change between deployments. The opt-in
    Jev experiment exposes its frozen historical-replay profile explicitly.
    """

    model_config = SettingsConfigDict(env_prefix="CLICKCLICK_", env_file=".env", extra="ignore")

    agent_architecture: Literal["plan_reviewer", "plan_executor"] = "plan_executor"
    executor_context_tokens: int = Field(default=16000, ge=1)
    hitl_enabled: bool = False
    hitl_max_queries: int = Field(default=8, ge=1, le=50)
    hitl_timeout_seconds: int = Field(default=1800, ge=1, le=86400)
    task_recovery_policy: Literal["safe_auto", "manual", "disabled"] = "safe_auto"
    task_recovery_max_auto_attempts: int = Field(default=3, ge=1, le=100)
    task_recovery_scan_interval_s: float = Field(default=5, gt=0, le=300)
    task_recovery_backoff_s: list[Annotated[float,Field(ge=0,allow_inf_nan=False)]] = Field(default_factory=lambda: [1, 5, 15],min_length=1)
    task_recovery_attempt_timeout_s: float = Field(default=60, gt=0, le=600)
    task_recovery_device_wait_s: float = Field(default=300, gt=0, le=86400)
    # Opt-in text-fidelity harness; credentials are never part of model input.
    jev_mode: Literal["off", "shadow", "enforce"] = "off"
    # Experimental model-facing metadata; admission and checking are unchanged.
    jev_status_context: bool = False
    jev_allow_external: bool = False
    jev_api_key: SecretStr = Field(default="", repr=False, validation_alias=AliasChoices(
        "CLICKCLICK_JEV_API_KEY", "TYPESAFE_API_KEY", "jev_api_key"))
    jev_base_url: str = "https://api.typesafe.ai"
    jev_model: str = "jev-1.13.0"
    jev_check_strategy: Literal['relation','facets'] = 'facets'
    jev_fidelity_reject_threshold: float = Field(default=.88,ge=0,le=1)
    jev_whole_reject_threshold: float = Field(default=.95,ge=0,le=1)
    jev_detail_reject_threshold: float = Field(default=.74,ge=0,le=1)
    jev_failure_policy: Literal['bypass', 'rollback'] = 'bypass'
    jev_failure_cooldown_s: float = Field(default=60.0, gt=0, le=3600)
    # Frozen isolated profile; see docs/jev-final-harness-20261002.md.
    jev_support_threshold: float = Field(default=0.6, ge=0, le=1)
    jev_reject_threshold: float = Field(default=1.0, ge=0, le=1)
    jev_issue_threshold: float = Field(default=0.85, ge=0, le=1)
    jev_timeout_s: float = Field(default=8.0, gt=0, le=60)
    jev_compaction_timeout_s: float = Field(default=90.0, gt=0, le=600)
    jev_max_source_chars: int = Field(default=160000, ge=1, le=500000)
    jev_max_state_tokens: int = Field(default=28000, ge=1, le=30000)
    jev_max_request_tokens: int = Field(default=56000, ge=1, le=60000)
    chatgpt_history_tokens: int | None = Field(default=None, ge=1)
    default_task_executor_decisions: int = Field(default=200, ge=1, le=100000)
    default_task_model_calls: int | None = Field(default=1000, ge=1, le=100000)
    default_task_device_actions: int | None = Field(default=None, ge=1, le=10000)
    default_task_seconds: int | None = Field(default=None, ge=1, le=86400)
    learning_default_calls: int = Field(default=24, ge=12, le=64)
    learning_default_actions: int = Field(default=30, ge=1, le=100)
    learning_default_seconds: int = Field(default=900, ge=30, le=1800)
    # An isolated, operator-configured Android emulator for Console Skill regression.
    skill_loop_fixture_json: str = ""

    # Storage and process bindings.
    data_dir: Path = Path("./data")
    api_host: str = "127.0.0.1"
    api_port: int = 8080
    # Explicit opt-in; source deployments do not need the MCP SDK by default.
    mcp_http_enabled: bool = False
    mcp_http_port: int = Field(default=8081, ge=1, le=65535)
    console_run_roots: str = ""
    # Optional TLS for the console. Both must be set to enable HTTPS.
    # LAN access over plain http:// is NOT a secure context, so browser
    # WebCodecs (Live mirror decoding) stays unavailable for remote viewers.
    api_ssl_certfile: str = ""
    api_ssl_keyfile: str = ""

    # Device topology. Empty driver_url(s) means local, in-process ADB.
    driver_url: str = ""
    driver_urls_json: str = ""
    driver_include_local: bool = False
    platform: str = "android"
    ios_enabled: bool = True
    ios_go_ios_path: str = ""
    # Explicit per-UDID endpoints prevent accidentally routing two phones to one WDA.
    ios_wda_urls_json: str = ""
    ios_mjpeg_urls_json: str = ""
    ios_wda_bundle_id: str = ""
    ios_wda_runner_id: str = ""
    ios_wda_xctest: str = ""
    desktop_control_enabled: bool = False
    desktop_device_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,64}$")
    desktop_export_enabled: bool = False
    desktop_cua_path: str = ""
    desktop_cua_app: str = ""
    desktop_cua_title: str = ""
    desktop_scope: Literal["window", "display"] = "window"
    desktop_execution_enabled: bool = True
    desktop_execution_roots: list[Path] = Field(default_factory=list)
    desktop_target_app: str = ""
    desktop_target_title: str = ""
    desktop_focus_wait_s: float = Field(default=8.0, ge=0, le=20)
    desktop_macos_helper_path: str = ""
    use_fixture_driver: bool = False

    # Model routing and credentials.
    default_model: str = "openai/gpt-5.6-sol"
    manager_model: str = ""
    executor_model: str = ""
    skill_learner_model: str = ""
    skill_reviewer_model: str = ""
    skill_learning_mode: Literal["legacy", "task_explore"] = "legacy"
    skill_version_audit_enabled: bool = False
    models_json: str = ""
    gateway_user_agent: str = ""
    # Empty → LiteLLM default (~/.config/litellm/chatgpt). When set, exported
    # to CHATGPT_TOKEN_DIR before ChatGPT OAuth / chatgpt/* completions.
    chatgpt_token_dir: str = ""

    # Optional device provisioning artifacts / operational switches.
    ime_auto_setup: bool = True
    ime_apk_path: str = ""
    accessibility_collector_enabled: bool = True
    accessibility_collector_apk_path: str = ""
    device_stay_awake_while_plugged: bool = False

    # Operational timeout and data locations that vary by deployment.
    task_cancel_hard_timeout_s: float = 5.0
    app_resolver_cache_path: str = ""  # empty -> data_dir/app_aliases_cache.json

    @property
    def db_path(self) -> Path:
        """Return the SQLite database path under the data directory."""
        return self.data_dir / "clickclick.db"

    @property
    def artifacts_dir(self) -> Path:
        """Return the directory for screenshots, trees, and SoM frames."""
        return self.data_dir / "artifacts"

    @property
    def console_run_roots_resolved(self) -> list[Path]:
        """Return extra read-only roots where Console discovers run DBs."""
        raw = (self.console_run_roots or "").strip()
        if not raw:
            return []
        parsed = _parse_json_container(raw, list)
        values = parsed if parsed is not None else raw.split(";")
        roots: list[Path] = []
        seen: set[Path] = set()
        for value in values:
            text = str(value).strip()
            if not text:
                continue
            path = Path(text).expanduser()
            if path in seen:
                continue
            seen.add(path)
            roots.append(path)
        return roots

    @property
    def app_resolver_cache_path_resolved(self) -> Path:
        """Return the learned-cache path, defaulting under the data dir."""
        p = self.app_resolver_cache_path
        return Path(p) if p else (self.data_dir / "app_aliases_cache.json")

    def model_providers(self) -> dict[str, dict]:
        """Parse `models_json` into a {model_id: provider_config} map.

        Empty / unparseable → empty dict (callers fall back to env-driven
        LiteLLM defaults).
        """
        data = _parse_json_container(self.models_json, dict)
        if data is None:
            return {}
        out: dict[str, dict] = {}
        for k, v in data.items():
            if isinstance(v, dict):
                out[str(k)] = v
        return out

    def provider_for(self, model_id: str) -> dict:
        """Return the provider config dict for a model id (empty if absent)."""
        return self.model_providers().get(model_id, {})

    def tool_choice_for(self, model_id: str) -> Literal["required", "auto"]:
        """Resolve the model's Agent tool policy without weakening submit validation."""
        choice = self.provider_for(model_id).get("tool_choice", "required")
        if choice not in ("required", "auto"):
            raise ValueError("Model tool_choice must be 'required' or 'auto'")
        return choice

    def context_policy(self, model_id: str, role: str) -> dict[str, int]:
        """Resolve explicit model/role limits; never infer a model's window."""
        raw = self.provider_for(model_id).get("context", {})
        if not isinstance(raw, dict):
            raise ValueError("Model context configuration must be an object")
        role_policy = raw.get(role, {})
        if not isinstance(role_policy, dict):
            raise ValueError("Role context configuration must be an object")
        values = {key: value for key, value in raw.items() if key in {"history_tokens", "max_input_tokens"}}
        values.update(role_policy)
        if role == "executor":
            fallback = (self.chatgpt_history_tokens if model_id.startswith("chatgpt/")
                        and self.chatgpt_history_tokens is not None else self.executor_context_tokens)
            values.setdefault("history_tokens", fallback)
        for key, value in values.items():
            if key not in {"history_tokens", "max_input_tokens"} or type(value) is not int or value < 1:
                raise ValueError(f"Invalid context setting: {key}")
        return values

    def apply_chatgpt_token_dir(self) -> str | None:
        """Export ``CHATGPT_TOKEN_DIR`` when ``chatgpt_token_dir`` is set.

        Returns the resolved directory string when applied, otherwise ``None``
        (LiteLLM keeps its default token path).
        """
        raw = (self.chatgpt_token_dir or "").strip()
        if not raw:
            return None
        resolved = str(Path(raw).expanduser())
        os.environ[CHATGPT_TOKEN_DIR_ENV] = resolved
        return resolved

    def driver_hubs(self) -> list[dict[str, str]]:
        """Return remote driver hubs as ``[{"id": "...", "url": "..."}, ...]``.

        Sources (merged, URL-deduped, order preserved):

        1. ``CLICKCLICK_DRIVER_URLS_JSON`` — list of objects with ``id`` + ``url``
        2. ``CLICKCLICK_DRIVER_URL`` — appended as ``id="default"`` when its URL
           is not already present

        Empty list → in-process ADB / fixture (no remote transport).
        """
        hubs: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        seen_ids: set[str] = set()

        def _add(hub_id: str, url: str, desktop_id: str = "") -> None:
            hub_id = (hub_id or "").strip()
            url = (url or "").strip().rstrip("/")
            if not hub_id or not url:
                return
            if url in seen_urls or hub_id in seen_ids:
                return
            seen_urls.add(url)
            seen_ids.add(hub_id)
            entry = {"id": hub_id, "url": url}
            if desktop_id:
                entry["desktop_id"] = desktop_id
            hubs.append(entry)

        data = _parse_json_container(self.driver_urls_json, list) or []
        for item in data:
            if not isinstance(item, dict):
                continue
            desktop_id = item.get("desktop_id")
            _add(str(item.get("id", "")), str(item.get("url", "")),
                 desktop_id if isinstance(desktop_id, str) else "")

        if self.driver_url:
            _add("default", self.driver_url)

        return hubs


def get_settings() -> Settings:
    """Load and return singleton-style settings (new instance each call is fine)."""
    return Settings()
