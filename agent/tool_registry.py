"""Stable role-scoped Agent tool registry and generic invocation records."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentRole(str, Enum):
    PLANNER = "planner"
    REVIEWER = "reviewer"
    EXECUTOR = "executor"


class ToolCategory(str, Enum):
    KNOWLEDGE = "knowledge"
    OBSERVATION = "observation"
    DEVICE_DISCOVERY = "device_discovery"
    TERMINAL = "terminal"


class ToolStatus(str, Enum):
    STARTED = "started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    INVALID_ARGUMENTS = "invalid_arguments"
    PRECONDITION_NOT_MET = "precondition_not_met"


_SECRET_KEY = re.compile(
    r"(?:password|passwd|passphrase|secret|token|resolution[_-]?ticket|api[_-]?key|authorization|cookie)",
    re.IGNORECASE,
)
_DATA_URL = re.compile(r"^data:image/[^;]+;base64,", re.IGNORECASE)


def redact_value(
    value: Any,
    *,
    key: str = "",
    max_string: int | None = 1000,
    max_items: int | None = 100,
) -> Any:
    """Return a JSON-safe copy without credentials or image bytes.

    ``None`` disables presentation truncation for exact persisted protocol
    evidence. Bounded diagnostic callers retain the explicit defaults.
    """
    if _SECRET_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {
            str(k): redact_value(
                v,
                key=str(k),
                max_string=max_string,
                max_items=max_items,
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        values = value if max_items is None else value[:max_items]
        return [
            redact_value(
                v,
                key=key,
                max_string=max_string,
                max_items=max_items,
            )
            for v in values
        ]
    if isinstance(value, bytes):
        return f"[binary:{len(value)} bytes]"
    if isinstance(value, BaseModel):
        return redact_value(
            value.model_dump(),
            key=key,
            max_string=max_string,
            max_items=max_items,
        )
    if isinstance(value, str):
        if _DATA_URL.match(value):
            return "[image attachment omitted]"
        return (
            value
            if max_string is None or len(value) <= max_string
            else value[:max_string] + "…"
        )
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_value(
        str(value),
        key=key,
        max_string=max_string,
        max_items=max_items,
    )


def redact_exact_values(value: Any, exact_values: list[str] | tuple[str, ...]) -> Any:
    """Replace exact ephemeral secret values without guessing semantic fields."""
    secrets = [item for item in exact_values if isinstance(item, str) and item]
    if not secrets:
        return value
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, Mapping):
        return {
            key: redact_exact_values(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_exact_values(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_exact_values(item, secrets) for item in value)
    return value


def stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_hash(value: Any) -> str:
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


class AgentToolSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    description: str
    category: ToolCategory
    roles: tuple[AgentRole, ...]
    parameters: dict[str, Any]
    timeout_ms: int = Field(default=10_000, ge=1, le=120_000)
    updates_action_context: bool = False
    recovery_effect: Literal["read","local_write","external_write","unknown"] = "unknown"
    recovery_idempotency_key: str | None = None
    recovery_result_query: str | None = None

    def chat_completion_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolAttachment(BaseModel):
    """Multimodal evidence; binary content is intentionally excluded from dumps."""

    label: str
    kind: str = "image"
    mime_type: str = "image/png"
    artifact_ref: str | None = None
    timestamp_ms: float | None = None
    actionable_coordinate_reference: bool = False
    indexed_targets_available: bool = True
    observation_id: str = ""
    coordinate_space_id: str = ""
    image_size: tuple[int, int] | None = None
    frame_geometry: tuple[int, int] | None = None
    rotation_degrees: int = 0
    crop_box: tuple[float, float, float, float] | None = None
    transform_id: str = ""
    element_set_id: str = ""
    content: bytes | str | None = Field(default=None, exclude=True, repr=False)


class EvidenceRecord(BaseModel):
    evidence_ref: str
    observation_id: str | None = None
    status: str = "complete"
    provider: str = ""
    artifact_refs: list[str] = Field(default_factory=list)


class AgentToolResult(BaseModel):
    status: ToolStatus = ToolStatus.SUCCEEDED
    summary: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    # Persisted in local traces only; never sent to the model or saved as evidence data.
    diagnostics: dict[str, Any] = Field(default_factory=dict, exclude=True, repr=False)
    attachments: list[ToolAttachment] = Field(default_factory=list)
    # Internal replacement for AgentSession's dynamic observation bucket.
    # It may be text-only when multimodal attachments are feature-disabled.
    replacement_attachments: list[ToolAttachment] | None = Field(
        default=None, exclude=True, repr=False,
    )
    evidence: EvidenceRecord | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    artifact_refs: list[str] = Field(default_factory=list)
    provider_status: str | None = None
    error: str | None = None
    actionable_observation_id: str | None = None
    terminal_value: Any = Field(default=None, exclude=True, repr=False)
    def metadata(self) -> dict[str, Any]:
        payload = self.model_dump(exclude={"attachments"})
        if self.diagnostics:
            payload["diagnostics"] = self.diagnostics
        payload["attachments"] = [a.model_dump() for a in self.attachments]
        return redact_value(payload)

    def model_metadata(self, tool_name: str = "") -> dict[str, Any]:
        """Return the compact, decision-relevant payload sent to the model.

        ``metadata()`` remains the full observability projection. Provider
        diagnostics, artifact bookkeeping, attachment descriptors, timings,
        and empty/default fields are intentionally kept off the provider wire.
        Observation evidence is described by the following attachment message,
        so its tool result carries only the state needed to choose the next
        action. A resolver ticket is the one exception: it is capability data
        the model must echo once and is restored only on the provider wire.
        """
        summary = self.summary
        protocol_rejection = self.status in {
            ToolStatus.INVALID_ARGUMENTS, ToolStatus.PRECONDITION_NOT_MET,
        }
        if (
            tool_name == "observe_screen"
            and self.status != ToolStatus.SUCCEEDED
            and not protocol_rejection
        ):
            mode = str(self.data.get("mode") or "screen")
            failed_stage = str(self.data.get("failed_stage") or "")
            summary = f"{mode} observation {self.status.value}"
            if failed_stage:
                summary += f" at {failed_stage}"
        payload: dict[str, Any] = {
            "status": self.status.value,
            "summary": summary,
        }
        if tool_name == "observe_screen":
            keep = {"mode", "status", "failed_stage", "frame_count"}
            if protocol_rejection:
                # These are actionable Harness errors, not private capture
                # diagnostics. Hiding them makes a rejected retry look like a
                # transient provider failure and prevents model correction.
                keep.update({"reason", "recoverable"})
            if self.status == ToolStatus.SUCCEEDED:
                keep.update({
                    "observation_id", "coordinate_reference", "actionable",
                    "index_actionable",
                })
            compact_data = {
                key: value for key, value in self.data.items()
                if key in keep
                and (
                    key in {"index_actionable", "recoverable"}
                    or value not in (None, "", [], {}, False)
                )
            }
        else:
            compact_data = {
                key: value for key, value in self.data.items()
                if value not in (None, "", [], {})
            }
        if compact_data:
            payload["data"] = compact_data
        if self.actionable_observation_id and not (
            tool_name == "observe_screen" and self.status != ToolStatus.SUCCEEDED
        ):
            payload["actionable_observation_id"] = self.actionable_observation_id
        if self.evidence_refs and not (
            tool_name == "observe_screen" and self.status != ToolStatus.SUCCEEDED
        ):
            payload["evidence_refs"] = list(self.evidence_refs)
        if self.error and not (
            tool_name == "observe_screen"
            and self.status != ToolStatus.SUCCEEDED
            and not protocol_rejection
        ):
            payload["error"] = self.error

        raw = payload
        safe = redact_value(raw, max_string=None if tool_name == "ask_user" else 1000)
        if tool_name == "load_skill" and self.status == ToolStatus.SUCCEEDED:
            # A loaded authored body is evidence for this very next decision,
            # before the following invocation adds it to the knowledge prefix.
            # Generic metadata truncation must not silently discard its last sections.
            safe["summary"] = redact_value(summary, max_string=None)

        def restore(source: Any, target: Any) -> None:
            if isinstance(source, dict) and isinstance(target, dict):
                for key, value in source.items():
                    if key == "resolution_ticket" and isinstance(value, str):
                        target[key] = value
                    elif key in target:
                        restore(value, target[key])
            elif isinstance(source, list) and isinstance(target, list):
                for left, right in zip(source, target):
                    restore(left, right)

        restore(raw, safe)
        return safe


class NormalizedUsage(BaseModel):
    input_tokens: int | None = None
    cached_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    cache_hit: bool | None = None


class LLMRoundRecord(BaseModel):
    round_id: str
    order: int
    role: AgentRole
    invocation_id: str
    request_ref: str | None = None
    response_ref: str | None = None
    stop_reason: str = "unknown"
    latency_ms: float = 0.0
    usage: NormalizedUsage = Field(default_factory=NormalizedUsage)
    message_count: int = 0
    image_count: int = 0
    stable_prefix_hash: str = ""
    tool_catalog_hash: str = ""
    model: str = ""
    response_content_count: int = 0
    attachment_count: int = 0
    input_observation_id: str = ""
    input_model_image_ref: str | None = None
    input_visual_kind: str | None = None
    input_captured_monotonic_ms: float | None = None
    prompt_measurements: dict[str, Any] = Field(default_factory=dict)
    reasoning_status: str = "not_requested"
    reasoning_effort: str | None = None
    reasoning_summary_preference: str | None = None
    reasoning_summary: str | None = None
    progress_text: str | None = None


class ToolCallRecord(BaseModel):
    call_id: str
    order: int
    role: AgentRole
    invocation_id: str
    llm_round_order: int = 0
    name: str
    category: ToolCategory
    status: ToolStatus
    arguments: dict[str, Any] = Field(default_factory=dict)
    result_summary: str = ""
    result: dict[str, Any] = Field(default_factory=dict)
    # Full redacted AgentToolResult observability payload returned locally.
    local_result: dict[str, Any] = Field(default_factory=dict)
    # Exact compact payload serialized into the provider-wire tool message.
    model_result: dict[str, Any] = Field(default_factory=dict)
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    started_at_ms: float = 0.0
    elapsed_ms: float = 0.0
    evidence_refs: list[str] = Field(default_factory=list)
    artifact_refs: list[str] = Field(default_factory=list)
    provider_status: str | None = None
    error: str | None = None
    observation_transition: dict[str, Any] | None = None


@dataclass
class ToolExecutionContext:
    role: AgentRole
    invocation_id: str
    state: dict[str, Any] = field(default_factory=dict)
    operation_id: str | None = None
    before_dispatch: Callable[[str, dict[str, Any]], None] | None = None


ToolHandler = Callable[[dict[str, Any], ToolExecutionContext], AgentToolResult | Awaitable[AgentToolResult]]


@dataclass(frozen=True)
class _Registration:
    spec: AgentToolSpec
    handler: ToolHandler


def _argument_contract(schema: Any) -> Any:
    """Compare schemas without prose annotations or changing literal values."""
    if not isinstance(schema, dict):
        return schema
    contract = {key: value for key, value in schema.items() if key != "description"}
    for key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        if isinstance(contract.get(key), dict):
            contract[key] = {name: _argument_contract(value) for name, value in contract[key].items()}
    for key in ("items", "additionalProperties", "not", "if", "then", "else", "contains", "propertyNames"):
        if key in contract:
            contract[key] = _argument_contract(contract[key])
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        if isinstance(contract.get(key), list):
            contract[key] = [_argument_contract(item) for item in contract[key]]
    return contract


class AgentToolRegistry:
    """Immutable-by-use registry with stable role filtering and hashing."""

    def __init__(self) -> None:
        self._registrations: dict[str, _Registration] = {}

    def register(self, spec: AgentToolSpec, handler: ToolHandler) -> None:
        if spec.name in self._registrations:
            raise ValueError(f"duplicate agent tool: {spec.name}")
        self._registrations[spec.name] = _Registration(spec=spec, handler=handler)

    def specs_for_role(self, role: AgentRole | str) -> tuple[AgentToolSpec, ...]:
        resolved = AgentRole(role)
        return tuple(
            reg.spec
            for name, reg in sorted(self._registrations.items())
            if resolved in reg.spec.roles
        )

    def catalog_for_role(self, role: AgentRole | str) -> list[dict[str, Any]]:
        return [spec.chat_completion_schema() for spec in self.specs_for_role(role)]

    def catalog_hash(self, role: AgentRole | str) -> str:
        return stable_hash(self.catalog_for_role(role))

    def restore_catalog(
        self, role: AgentRole | str, catalog: list[dict], *, allow_description_changes: bool = False,
    ) -> AgentToolRegistry:
        """Freeze the resumed invocation's admitted names while binding fresh handlers."""
        restored = AgentToolRegistry()
        for tool in catalog:
            previous = tool["function"]
            name = previous["name"]
            spec = self.spec(name, role)
            if spec.chat_completion_schema() != tool:
                # A description-only upgrade preserves the admitted arguments,
                # while the resumed model call must receive its original wire.
                if (not allow_description_changes
                        or _argument_contract(spec.parameters) != _argument_contract(previous.get("parameters"))):
                    raise ValueError(f"continuation tool definition changed: {name}")
                spec = spec.model_copy(update={"parameters": previous.get("parameters")})
                if spec.chat_completion_schema() != tool:
                    raise ValueError(f"continuation tool definition changed: {name}")
            restored.register(spec, self._registrations[name].handler)
        return restored

    def spec(self, name: str, role: AgentRole | str) -> AgentToolSpec:
        reg = self._registrations.get(name)
        resolved = AgentRole(role)
        if reg is None or resolved not in reg.spec.roles:
            raise KeyError(f"unknown tool for {resolved.value}: {name}")
        return reg.spec

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> AgentToolResult:
        try:
            reg = self._registrations[name]
        except KeyError:
            return AgentToolResult(
                status=ToolStatus.INVALID_ARGUMENTS,
                summary=f"unknown tool: {name}",
                error="unknown_tool",
            )
        if context.role not in reg.spec.roles:
            return AgentToolResult(
                status=ToolStatus.INVALID_ARGUMENTS,
                summary=f"tool {name} is not available to {context.role.value}",
                error="role_not_allowed",
            )
        from shared.recovery_context import current_execution, check_owner
        durable = current_execution.get()
        operation_id = None
        bound_dispatch = reg.spec.recovery_idempotency_key == "operation_id"

        def prepare(identity, normalized_arguments):
            nonlocal operation_id
            if durable is not None:
                check_owner()
                messages_ref = durable.store.artifacts.save_json("recovery_dialogue", durable.messages)
                durable.store.prepare(
                    durable.owner, durable.state, operation_id=identity, kind="external_tool",
                    args={"tool": name, "arguments": redact_value(normalized_arguments, max_string=None, max_items=None)},
                    invocation_id=durable.invocation_id, call_id=durable.call_id, basis=durable.basis,
                    intent={"messages_ref": messages_ref, "role": durable.role, "round_seq": durable.round_seq},
                )
                durable.operation_ids.append(identity)
            operation_id = identity

        def unknown():
            if durable is not None and operation_id:
                durable.store.record_unknown(operation_id)
            if not operation_id:
                return {}
            return {
                "execution_result": "unknown",
                **({"operation_id": operation_id} if bound_dispatch else {}),
            }

        if durable is not None:
            check_owner()
            if not bound_dispatch and reg.spec.recovery_effect in {"external_write","unknown"}:
                import uuid
                prepare(uuid.uuid4().hex, arguments)
        try:
            handler_context = replace(context, before_dispatch=prepare) if bound_dispatch else context
            produced = reg.handler(arguments, handler_context)
            if inspect.isawaitable(produced):
                produced = await asyncio.wait_for(produced, reg.spec.timeout_ms / 1000)
            if not isinstance(produced, AgentToolResult):
                raise TypeError(f"handler returned {type(produced).__name__}")
            if durable is not None and operation_id:
                durable.store.receipt(operation_id,redact_value(produced.model_dump(mode="json",exclude={"terminal_value"}),max_string=None,max_items=None),source="tool")
            return produced
        except asyncio.TimeoutError:
            return AgentToolResult(
                status=ToolStatus.TIMEOUT,
                summary=f"{name} timed out after {reg.spec.timeout_ms}ms",
                error="timeout",
                data=unknown(),
            )
        except Exception as exc:  # noqa: BLE001
            if bound_dispatch:
                from shared.recovery_store import StaleOwner
                from shared.task_budgets import TaskBudgetExhausted
                from shared.task_control import TaskSteered
                if isinstance(exc, (StaleOwner, TaskBudgetExhausted, TaskSteered)):
                    raise
            return AgentToolResult(
                status=ToolStatus.FAILED,
                summary=f"{name} failed",
                error=str(exc)[:500],
                data=unknown(),
            )


def count_message_images(messages: list[dict[str, Any]]) -> int:
    count = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") in {"image", "image_url"}:
                count += 1
    return count


def monotonic_ms() -> float:
    return time.monotonic() * 1000
