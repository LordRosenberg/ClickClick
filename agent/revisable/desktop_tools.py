"""Shared model-facing desktop tools and the pre-dispatch policy boundary."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import re
from typing import Annotated, Literal, Protocol
from uuid import uuid4

from pydantic import Field, ValidationError

from agent.revisable.tools import Arguments, tool_schema
from agent.revisable.store import TaskStore
from agent.tool_registry import (
    AgentRole,
    AgentToolRegistry,
    AgentToolResult,
    AgentToolSpec,
    ToolCategory,
    ToolStatus,
)
from shared.recovery_context import check_owner


class DesktopPath(Arguments):
    path: str = Field(description="Path on the target desktop. Relative paths are based in the task workspace.")


class SearchFiles(DesktopPath):
    text: str = Field(min_length=1, description="Literal text to look for.")


class ReadFile(DesktopPath):
    offset: int = Field(default=0, ge=0, description="Start at this byte.")


class WriteFile(DesktopPath):
    text: str


class EditFile(WriteFile):
    original: str = Field(min_length=1, description="Exact existing text that must occur exactly once.")


class StartProcess(Arguments):
    command: str | list[Annotated[str, Field(max_length=32000)]] = Field(
        min_length=1, max_length=32000,
        description="A command string for the target's shell, or an argument array for direct execution.",
    )
    cwd: str = Field(default=".", description="Working directory on the target desktop.")
    terminal: Literal["none", "interactive", "visible"] = "none"


class ProcessRef(Arguments):
    process_id: str = Field(min_length=1, max_length=100, description="Copy the process handle, such as p1.")


class ProcessOutput(ProcessRef):
    stdout_offset: int = Field(default=0, ge=0)
    stderr_offset: int = Field(default=0, ge=0)


class TerminalInput(ProcessRef):
    text: str = Field(max_length=32000)


class OperationRef(Arguments):
    operation_id: str = Field(pattern=r"^(?:[0-9a-f]{32}|op[1-9][0-9]{0,8})$",
                             description="Copy the operation handle, such as op1.")


@dataclass(frozen=True)
class DesktopOperation:
    task_id: str
    instance_id: str
    operation_id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class DesktopPermission:
    decision: Literal["allow", "deny", "confirm"]
    reason: str = ""


class DesktopExecution(Protocol):
    """The backend supplies target identity, path semantics and actual execution."""

    instance_id: str
    device_id: str
    platform: Literal["linux", "windows", "macos"]
    shell: str

    async def prepare(self, operation: DesktopOperation) -> DesktopOperation: ...
    async def execute(self, operation: DesktopOperation) -> AgentToolResult: ...


DesktopPolicy = Callable[[DesktopOperation], Awaitable[DesktopPermission]]
_HANDLE_PREFIXES = {"process_id": "p", "operation_id": "op"}


async def allow_pre_authorized_desktop_operation(_operation: DesktopOperation) -> DesktopPermission:
    """Use only when the task owner granted execution in the bound desktop scope."""
    return DesktopPermission("allow", "The task already grants execution within this desktop scope.")


@dataclass(frozen=True)
class DesktopTools:
    execution: DesktopExecution
    policy: DesktopPolicy
    policy_version: str = "desktop-scope-v1"

    @property
    def model_context(self) -> str:
        scope = getattr(self.execution, "model_scope", "")
        visible_terminal = (
            "Use visible terminal mode when the task needs to see or capture the actual terminal output. "
            if getattr(self.execution, "visible_terminal_observable", True) else ""
        )
        return (
            f"Desktop file and process tools target this same {self.execution.platform} desktop. "
            f"String commands use {self.execution.shell}. Relative paths start in the task workspace. "
            "Use an interactive terminal for requests that explicitly require a terminal. "
            f"{visible_terminal}"
            "Use returned process and operation handles (p1, op1) in desktop tools. "
            "To cite a tool result in a note, copy its source label (t1) into source_refs. "
            "After a file change or process action, call observe_screen in snapshot mode before GUI input."
            + (" " + scope if scope else "")
        )

    def project_result(self, store: TaskStore, tool: str, result: dict) -> dict:
        """Project a scrubbed result for the model; keep raw receipts in the journal."""
        raw = result.get("data") or {}
        if not raw and not result.get("summary"):
            return result
        with store.db.transaction():
            data = self._project_handles(store, raw)
            if tool == "desktop_operation_result" and isinstance(data.get("operation"), dict):
                operation = {**data["operation"]}
                prior = operation.get("result")
                if isinstance(prior, dict) and isinstance(prior.get("data"), dict):
                    operation["result"] = {**prior, "data": self._project_handles(store, prior["data"])}
                operation.pop("digest", None)
                data["operation"] = operation
            projected = {**result, **({"data": data} if data else {})}
            for field in ("summary", "error"):
                if not isinstance(projected.get(field), str):
                    continue
                for handle in ("operation_id", "process_id"):
                    if data.get(handle) != raw.get(handle):
                        projected[field] = projected[field].replace(raw[handle], data[handle])
            if result.get("status") == "succeeded":
                row = store.put("tool_result", "desktop", {"tool": tool, "result": projected})
                projected = {**projected, "source": f"t{row['version']}"}
            return projected

    def _project_handles(self, store: TaskStore, data: dict) -> dict:
        projected = {**data}
        for field, prefix in _HANDLE_PREFIXES.items():
            identity = data.get(field)
            if not isinstance(identity, str) or not identity or identity == "[REDACTED]":
                continue
            key = f"{self.execution.instance_id}:{field}:{identity}"
            index = store.db.get_agent_record(store.task_id, "desktop_handle_index", key)
            if index is None:
                handle = store.put("desktop_handle", field, {
                    "identity": identity, "instance": self.execution.instance_id,
                })
                index = store.put("desktop_handle_index", key, {"label": f"{prefix}{handle['version']}"})
            projected[field] = index["payload"]["label"]
        return projected

    def _resolve_handles(self, store: TaskStore | None, arguments: dict) -> None:
        for field, prefix in _HANDLE_PREFIXES.items():
            value = arguments.get(field)
            label = re.fullmatch(r"(op|p|t)([1-9][0-9]{0,8})", value) if isinstance(value, str) else None
            if not label:
                continue
            row = (store.db.get_agent_record(store.task_id, "desktop_handle", field, int(label[2]))
                   if store and label[1] == prefix else None)
            if row is None or row["payload"]["instance"] != self.execution.instance_id:
                raise ValueError(f"Unknown {field} for this desktop. Use a handle returned for this task.")
            arguments[field] = row["payload"]["identity"]

    def register(self, registry: AgentToolRegistry, *, store: TaskStore | None = None) -> None:
        for name, schema, description, writes in (
            ("desktop_list_files", DesktopPath, "List entries in a desktop directory.", False),
            ("desktop_search_files", SearchFiles, "Search desktop text files for literal text.", False),
            ("desktop_read_file", ReadFile, "Read text from a desktop file.", False),
            ("desktop_write_file", WriteFile, "Create or replace a desktop text file.", True),
            ("desktop_edit_file", EditFile, "Replace one exact text occurrence in a desktop file.", True),
            ("desktop_start_process", StartProcess, "Start a command or terminal on the desktop.", True),
            ("desktop_process_output", ProcessOutput, "Read process output and exit status from saved byte offsets.", False),
            ("desktop_terminal_input", TerminalInput, "Send input to an interactive desktop process.", True),
            ("desktop_cancel_process", ProcessRef, "Stop a desktop process.", True),
            ("desktop_operation_result", OperationRef, "Check the result for a previous operation ID.", False),
        ):
            async def invoke(args, context, tool=name, model=schema, mutating=writes):
                try:
                    arguments = model.model_validate(args).model_dump()
                except ValidationError as error:
                    return AgentToolResult(
                        status=ToolStatus.INVALID_ARGUMENTS, error="desktop_invalid_arguments",
                        summary="; ".join(item["msg"] for item in error.errors(include_input=False)),
                    )
                task_id = context.state.get("task_id")
                if not task_id:
                    return AgentToolResult(status=ToolStatus.UNAVAILABLE, error="desktop_task_missing")
                if context.state.get("device_id") != self.execution.device_id:
                    return AgentToolResult(
                        status=ToolStatus.PRECONDITION_NOT_MET, error="desktop_target_mismatch",
                    )
                try:
                    self._resolve_handles(store if store and store.task_id == task_id else None, arguments)
                except ValueError as error:
                    return AgentToolResult(status=ToolStatus.INVALID_ARGUMENTS,
                                           error="desktop_unknown_handle", summary=str(error))
                bound_operation = DesktopOperation(
                    task_id=task_id, instance_id=self.execution.instance_id,
                    operation_id=context.operation_id or uuid4().hex,
                    name=tool, arguments=arguments,
                )
                try:
                    operation = await self.execution.prepare(bound_operation)
                    if (
                        operation.task_id != bound_operation.task_id
                        or operation.instance_id != bound_operation.instance_id
                        or operation.operation_id != bound_operation.operation_id
                        or operation.name != bound_operation.name
                    ):
                        raise ValueError("The desktop target or operation identity changed.")
                except ValueError as error:
                    return AgentToolResult(
                        status=ToolStatus.PRECONDITION_NOT_MET, summary=str(error),
                        error="desktop_scope_denied",
                    )
                try:
                    permission = await self.policy(operation)
                    if permission.decision not in {"allow", "deny", "confirm"}:
                        raise ValueError("invalid desktop policy decision")
                except Exception:
                    return AgentToolResult(
                        status=ToolStatus.UNAVAILABLE, error="desktop_policy_failed",
                        summary="The permission check did not complete. The operation was not dispatched.",
                    )
                if permission.decision == "deny":
                    return AgentToolResult(
                        status=ToolStatus.PRECONDITION_NOT_MET,
                        summary=permission.reason or "The desktop policy denied this operation.",
                        error="desktop_permission_denied",
                        diagnostics={
                            "desktop_policy_decision": permission.decision,
                            "desktop_policy_version": self.policy_version,
                        },
                    )
                check_owner()
                if permission.decision == "confirm":
                    from agent.desktop_approval import approve_desktop_operation

                    approval = approve_desktop_operation(operation, context, self.policy_version, permission.reason)
                    if isinstance(approval, AgentToolResult):
                        return approval
                    operation = approval
                elif mutating and context.before_dispatch is not None:
                    context.before_dispatch(operation.operation_id, operation.arguments)
                if mutating:
                    context.state["desktop_mutation_observation"] = context.state.get("active_observation_id")
                    context.state["observe_screen_succeeded"] = False
                result = await self.execution.execute(operation)
                if mutating:
                    result = result.model_copy(update={"data": {**result.data, "operation_id": operation.operation_id}})
                return result.model_copy(update={"diagnostics": {
                    **result.diagnostics, "desktop_policy_decision": permission.decision,
                    "desktop_policy_version": self.policy_version,
                }})

            registry.register(
                AgentToolSpec(
                    name=name,
                    description=description,
                    category=ToolCategory.KNOWLEDGE,
                    roles=(AgentRole.EXECUTOR,),
                    parameters=tool_schema(schema),
                    timeout_ms=16_000,
                    recovery_effect="external_write" if writes else "read",
                    recovery_idempotency_key="operation_id" if writes else None,
                    recovery_result_query="desktop_operation_result" if writes else None,
                ),
                invoke,
            )
