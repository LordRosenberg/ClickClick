"""Shared lifecycle for the plan-driven runtime.

The Harness owns deterministic observation, routing, persistence, counts,
exact evidence bindings, device dispatch, cancellation, and safety limits.
Planner and Reviewer own every semantic planning and adjudication decision.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, TypeVar

from agent.action_observation import ActionObservationTransaction
from agent.executor import Executor
from agent.traces import TraceWriter
from driver.observation_deadline import ObservationStageError
from perception.normalizer import normalize_a11y_tree
from perception.observation import ObservationBuilder, ObservationPackage
from shared.artifacts import ArtifactStore
from shared.cancel_registry import CancelRegistry
from shared.db import Database
from shared.llm_gateway import GatewayError
from shared.protocol import DeviceDriver
from shared.schemas import AgentState, ExecutorStep, LogLevel, ObservationMode, StepReport, TaskStatus

if TYPE_CHECKING:
    from driver.pool import DriverPool

logger = logging.getLogger(__name__)

_current_driver: contextvars.ContextVar[DeviceDriver | None] = contextvars.ContextVar(
    "orch_current_driver", default=None,
)

DEFAULT_MAX_STEPS = 200
DEFAULT_MAX_ROLE_INVOCATIONS = 1000
DEFAULT_ROLE_CALL_RETRY_N = 1
DEFAULT_EXECUTOR_GROUNDING_RETRY_N = 1

PlannerFactory = Callable[[], Any]
ReviewerFactory = Callable[[], Any]
ExecutorFactory = Callable[[], Executor]
RoleResult = TypeVar("RoleResult")


class RoleInvocationLimitExceeded(RuntimeError):
    """The task-wide model-call runaway guard was exhausted."""


def prepare_task_checkpoint(db: Database, artifacts: ArtifactStore, task_id: str, state: AgentState) -> None:
    """Validate saved history without changing the task's outcome."""
    from agent.revisable.store import TaskStore
    from shared.recovery_store import RecoveryStore

    RecoveryStore(db, artifacts).finalize_tools(task_id)
    if state.revisable.dialogue_refs:
        store = TaskStore(db, artifacts, task_id)
        closed_refs = [ref for ref in state.revisable.dialogue_refs
                       if store.get("dialogue", ref)["payload"]["step"] < state.step_number]
        store.read_dialogue(closed_refs)
        state.revisable.dialogue_refs = closed_refs
    state.revisable.delivered_context = {}
    state.revisable.checkpoint_version += 1
    state.revisable.checkpoint_resumable = True


class Orchestrator:
    """Shared device lifecycle, persistence, cancellation and trace transport."""

    def __init__(
        self,
        db: Database,
        traces: TraceWriter,
        planner_factory: PlannerFactory,
        reviewer_factory: ReviewerFactory,
        executor_factory: ExecutorFactory,
        driver: DeviceDriver | None = None,
        *,
        driver_pool: "DriverPool | None" = None,
        max_steps: int | None = DEFAULT_MAX_STEPS,
        max_role_invocations: int | None = DEFAULT_MAX_ROLE_INVOCATIONS,
        role_call_retry_n: int = DEFAULT_ROLE_CALL_RETRY_N,
        executor_grounding_retry_n: int = DEFAULT_EXECUTOR_GROUNDING_RETRY_N,
        artifacts: ArtifactStore | None = None,
        settings: Any = None,
    ) -> None:
        self.db = db
        self.traces = traces
        self.planner_factory = planner_factory
        self.reviewer_factory = reviewer_factory
        self.executor_factory = executor_factory
        self.driver = driver
        self.driver_pool = driver_pool
        self.max_steps = None if max_steps is None else max(1, int(max_steps))
        self.max_role_invocations = None if max_role_invocations is None else max(1, int(max_role_invocations))
        self.role_call_retry_n = max(0, int(role_call_retry_n))
        self.executor_grounding_retry_n = max(
            0, int(executor_grounding_retry_n),
        )
        self.artifacts = artifacts
        self.db.artifacts = artifacts
        self.settings = settings
        if settings is not None:
            self.db.recovery_dependencies={"architecture":settings.agent_architecture,"tool_protocol":1,
                "models":{"planner":settings.manager_model or settings.default_model,
                          "reviewer":settings.manager_model or settings.default_model,
                          "executor":settings.executor_model or settings.default_model}}
        self.observation_builder = ObservationBuilder()
        self.cancel_registry = CancelRegistry()
        self._device_lock = asyncio.Lock()
        self._learning_jobs: set[str] = set()
        self._skill_version_audits: set[asyncio.Task[None]] = set()
        self._pause_requested: set[str] = set()
        self.steering_controls = {}

    def request_pause(self, task_id: str) -> None:
        self._pause_requested.add(task_id)

    def clear_pause(self, task_id: str) -> None:
        self._pause_requested.discard(task_id)

    def is_pause_requested(self, task_id: str) -> bool:
        return task_id in self._pause_requested

    def _prepare_checkpoint(self, task_id: str, state: AgentState) -> None:
        prepare_task_checkpoint(self.db, self.artifacts, task_id, state)

    def _pause(self, task_id: str, state: AgentState) -> TaskStatus:
        """Commit a clean business checkpoint; paused is published after cleanup."""
        try:
            self._prepare_checkpoint(task_id, state)
        except Exception as exc:
            return self._fail(task_id, state, f"pause_checkpoint_invalid:{exc}")
        state.revisable.paused_at = time.time()
        with self.db.transaction():
            self.db.update_task(task_id, status=TaskStatus.PAUSING, state=state)
        return TaskStatus.PAUSED

    def _finish_pause(self, task_id: str, state: AgentState) -> TaskStatus:
        if (cancelled := self._soft_cancel_if_requested(task_id, state)) is not None:
            return cancelled
        task = self.db.get_task(task_id)
        if task and task.status == TaskStatus.PAUSING:
            self.db.update_task(task_id, status=TaskStatus.PAUSED, state=state)
            self.traces.write(task_id, kind="system", message="task_paused",
                              payload={"event": "task_paused"})
        self.clear_pause(task_id)
        return task.status if task and task.status != TaskStatus.PAUSING else TaskStatus.PAUSED

    def request_cancel(self, task_id: str) -> None:
        self.cancel_registry.request(task_id)

    def is_cancel_requested(self, task_id: str) -> bool:
        return self.cancel_registry.is_requested(task_id)

    def _resolve_driver(self, serial: str | None) -> DeviceDriver | None:
        from shared.recovery_context import current_execution
        execution = current_execution.get()
        if execution is not None and hasattr(execution, "driver"):
            return execution.driver
        if self.driver_pool is None:
            return self.driver
        if not serial:
            raise ValueError("task missing device_serial for driver pool routing")
        return self.driver_pool.get(serial)

    async def start_task(
        self,
        instruction: str,
        *,
        device_serial: str | None = None,
    ) -> str:
        state = AgentState(instruction=instruction)
        state.revisable.limits.executor_decisions = getattr(self.settings, "default_task_executor_decisions", self.max_steps)
        state.revisable.limits.model_calls = getattr(self.settings, "default_task_model_calls", self.max_role_invocations)
        state.revisable.limits.device_actions = getattr(self.settings, "default_task_device_actions", None)
        seconds = getattr(self.settings, "default_task_seconds", None)
        state.revisable.limits.deadline_at = time.time() + seconds if seconds else None
        record = self.db.create_task(
            instruction,
            state,
            device_serial=device_serial,
        )
        if self.artifacts is not None and self.settings is not None:
            from shared.recovery_store import RecoveryStore
            RecoveryStore(self.db,self.artifacts).enable(record.id, self.task_recovery_policy(device_serial))
        await self.run_task(record.id)
        return record.id

    def desktop_execution_for(self, serial):
        backend = getattr(getattr(self, "desktop_tools", None), "execution", None)
        return backend if backend is not None and backend.device_id == serial else None

    def task_recovery_policy(self, serial, requested=None):
        from driver.desktop_target import is_desktop_binding

        if is_desktop_binding(serial) and not getattr(self.desktop_execution_for(serial), "supports_task_recovery", False):
            return "disabled"
        return requested or self.settings.task_recovery_policy

    async def run_task(
        self, task_id: str, *, max_device_actions=None, max_action_attempts=None,
    ) -> TaskStatus:
        from shared.recovery_runtime import run_owned_task
        status = await run_owned_task(self, task_id, max_device_actions=max_device_actions,
                                      max_action_attempts=max_action_attempts)
        if status in {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
            await self.finish_native_desktop_task(task_id)
        return status

    async def finish_native_desktop_task(self, task_id):
        from shared.task_budgets import resumable_budget_failure

        configured = getattr(getattr(self, "desktop_tools", None), "execution", None)
        if not getattr(configured, "native_workspace", False):
            return
        task = self.db.get_task(task_id)
        if task and configured.device_id == task.device_serial and not resumable_budget_failure(task):
            try:
                await configured.finish(task_id)
            except (OSError, RuntimeError, ValueError) as exc:
                self.traces.write(task_id, kind="system", level=LogLevel.WARN,
                                  message=f"desktop_workspace_cleanup_pending:{type(exc).__name__}")

    async def _run_owned_task(
        self,
        task_id: str,
        *,
        max_device_actions: int | None = None,
        max_action_attempts: int | None = None,
    ) -> TaskStatus:
        """Run or resume a task.

        ``max_device_actions`` is an integration boundary for evaluators
        whose agent API advances one externally-counted step at a time.  The
        normal ClickClick entrypoints leave it unset and still run to a
        terminal state. A positive value permits any number of cognitive or
        non-action boundary decisions but returns ``RUNNING`` before another
        Executor ``act`` could be dispatched.

        ``max_action_attempts`` instead counts every submitted ``act``, including
        rejected attempts that dispatch zero device actions. MobileWorld uses
        this boundary to implement one external prediction round.
        """
        if max_device_actions is not None:
            max_device_actions = max(1, int(max_device_actions))
        if max_action_attempts is not None:
            max_action_attempts = max(1, int(max_action_attempts))
        task = self.db.get_task(task_id)
        if task is None or task.state is None:
            raise KeyError(task_id)
        state = task.state
        if task.status == TaskStatus.WAITING_FOR_INPUT:
            return task.status
        if task.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED):
            return task.status
        if (cancelled := self._soft_cancel_if_requested(task_id, state)) is not None:
            return cancelled
        serial = task.device_serial
        lock = self._device_lock
        if self.driver_pool is not None and serial:
            owner = self.driver_pool.busy_owner(serial, self.db.busy_serials(), excluding_task=task_id)
            if owner is not None:
                return self._fail(
                    task_id, state, f"device_busy:{serial}:owned_by:{owner}",
                )
            lock = self.driver_pool.lock_for(serial)

        async def body() -> TaskStatus:
            status = await self._run_task_body(
                task_id,
                state,
                serial,
                max_device_actions=max_device_actions,
                max_action_attempts=max_action_attempts,
            )
            return self._finish_pause(task_id, state) if status == TaskStatus.PAUSED else status

        try:
            if lock is None:
                return await body()
            async with lock:
                return await body()
        except asyncio.CancelledError:
            return self._cancel(task_id, state, mode="hard")

    async def _run_task_body(
        self,
        task_id: str,
        state: AgentState,
        serial: str | None,
        *,
        max_device_actions: int | None = None,
        max_action_attempts: int | None = None,
    ) -> TaskStatus:
        from agent.pause import TaskPauseRequested

        replay = self.db.get_agent_record(task_id, "gui_script_run", "binding")
        if replay is not None:
            from evaluation.gui_script_host import resume_replay_task

            return await resume_replay_task(self, task_id, replay["payload"])

        budget_check = getattr(self, "exhausted_budget", None)
        if budget_check is not None and (dimension := budget_check(state)) is not None:
            return self._budget_fail(task_id, state, dimension)
        state.revisable.stop_reason = None
        state.revisable.budget_kind = None
        state.revisable.checkpoint_resumable = False
        if self.is_pause_requested(task_id):
            return self._pause(task_id, state)
        desktop = self.desktop_execution_for(serial)
        if getattr(desktop, "native_workspace", False):
            try:
                await desktop.validate_resume(task_id)
            except (OSError, RuntimeError, ValueError):
                return self._fail(task_id, state, "desktop_workspace_unavailable")
        try:
            # Driver construction may sync-connect ADB; keep it off the loop.
            driver = await asyncio.to_thread(self._resolve_driver, serial)
        except Exception as exc:  # noqa: BLE001
            self.db.update_task(task_id, status=TaskStatus.RUNNING)
            return self._fail(task_id, state, f"device_unavailable:{exc}")

        if self.is_pause_requested(task_id):
            return self._pause(task_id, state)
        self.db.update_task(task_id, status=TaskStatus.RUNNING)
        self.traces.write(
            task_id,
            kind="loop_tick",
            message=f"task started serial={serial or '—'}",
        )
        initializer = getattr(driver, "reconcile_environment", None)
        if callable(initializer) and not state.recovery:
            try:
                environment = await initializer()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                return self._fail(
                    task_id, state, f"device_environment_reconciliation_failed:{exc}"
                )
            environment_status = (
                str(environment.get("status") or "unknown")
                if isinstance(environment, dict) else "invalid_response"
            )
            if (
                self.driver_pool is not None
                and serial
                and isinstance(environment, dict)
            ):
                self.driver_pool.record_environment_result(serial, environment)
            self.traces.write(
                task_id,
                kind="system",
                level=(
                    LogLevel.ERROR
                    if environment_status == "failed" else
                    LogLevel.WARN
                    if environment_status in {"degraded", "operator_action_required"} else
                    LogLevel.INFO
                ),
                message=f"automatic device environment reconciliation: {environment_status}",
            )
            if environment_status == "failed":
                return self._fail(
                    task_id,
                    state,
                    "device_environment_reconciliation_failed:initialization_failed",
                )
        token = _current_driver.set(driver)
        planner = self.planner_factory()
        reviewer = self.reviewer_factory()
        executor = self.executor_factory()
        if state.manager_model:
            planner.set_model(state.manager_model)
            reviewer.set_model(state.manager_model)
        if state.executor_model:
            executor.set_model(state.executor_model)
        for role in (planner, reviewer, executor):
            role.traces = self.traces
            if driver is not None:
                role.driver = driver

        from driver.frame_stream import start_task_frame_stream

        frame_stream = None
        device_date_task: asyncio.Task[str | None] | None = None
        app_build_reads = None
        if getattr(self.settings, "skill_version_audit_enabled", False) and callable(getattr(driver, "read_app_build", None)):
            from agent.skills.policy import preferences
            try:
                if preferences(self.db).local_recording:
                    app_build_reads = {}
            except Exception as exc:
                logger.warning("Could not read Skill learning preference: %s", type(exc).__name__)
        try:
            if self.is_pause_requested(task_id):
                raise TaskPauseRequested
            date_reader = getattr(driver, "current_device_date", None)
            if callable(date_reader) and (
                not state.current_device_date or state.revisable.checkpoint_version or state.recovery
            ):
                device_date_task = asyncio.create_task(
                    self._read_task_device_date(task_id, date_reader), name=f"device-date-{task_id}",
                )
            session_starter = getattr(driver, "begin_task_session", None)
            rebind_on_recovery = getattr(driver, "rebind_task_session_on_recovery", False)
            if callable(session_starter) and (
                not state.recovery or (rebind_on_recovery and not state.revisable.limits.expired())
            ):
                session = await session_starter(task_id)
                session_status = (
                    str(session.get("status") or "")
                    if isinstance(session, dict) else "failed"
                )
                if session_status == "failed":
                    reason = (
                        str(session.get("reason") or "unknown")
                        if isinstance(session, dict) else "invalid response"
                    )
                    return self._fail(
                        task_id, state, f"screen_bright_lease_unavailable:{reason}"
                    )
                self.traces.write(
                    task_id,
                    kind="system",
                    message=f"task device session: {session_status or 'active'}",
                )
                frame_stream = start_task_frame_stream(driver, task_id)
            if (cancelled := self._soft_cancel_if_requested(task_id, state)) is not None:
                return cancelled
            return await self._run_loop(
                task_id,
                state,
                planner,
                reviewer,
                executor,
                device_date_task=device_date_task,
                max_device_actions=max_device_actions,
                max_action_attempts=max_action_attempts,
                app_build_reads=app_build_reads,
            )
        except TaskPauseRequested:
            return self._pause(task_id, state)
        except asyncio.CancelledError:
            return self._cancel(task_id, state, mode="hard")
        finally:
            from shared.recovery_context import current_execution
            from shared.recovery_store import StaleOwner
            durable = current_execution.get()
            cleanup_allowed = True
            if durable is not None:
                try:
                    durable.store.check(durable.owner,allow_stopped=True)
                except StaleOwner:
                    cleanup_allowed = False
            if device_date_task is not None and not device_date_task.done():
                device_date_task.cancel()
                await asyncio.gather(device_date_task, return_exceptions=True)
            if frame_stream is not None:
                await frame_stream.close()
            session_ender = getattr(driver, "end_task_session", None)
            if callable(session_ender) and cleanup_allowed:
                release_task = asyncio.create_task(
                    session_ender(task_id), name=f"device-session-release-{task_id}"
                )
                try:
                    release = await asyncio.wait_for(
                        asyncio.shield(release_task), timeout=5.0,
                    )
                    release_status = (
                        str(release.get("status") or "")
                        if isinstance(release, dict) else "invalid_response"
                    )
                    self.traces.write(
                        task_id,
                        kind="system",
                        level=(
                            LogLevel.WARN
                            if release_status == "release_deferred_to_ttl"
                            else LogLevel.INFO
                        ),
                        message=f"task device session cleanup: {release_status}",
                    )
                except Exception as exc:  # noqa: BLE001
                    self.traces.write(
                        task_id,
                        kind="system",
                        level=LogLevel.WARN,
                        message=(
                            "task device session cleanup deferred: "
                            f"{str(exc)[:160]}"
                        ),
                    )
            closer = getattr(driver, "close_observation_provider", None)
            if callable(closer) and cleanup_allowed:
                try:
                    await closer()
                except Exception as exc:  # noqa: BLE001
                    self.traces.write(
                        task_id,
                        kind="system",
                        level=LogLevel.WARN,
                        message=f"observation provider close warning: {exc}",
                    )
            for role in (planner, reviewer, executor):
                try:
                    await role.aclose()
                except Exception:  # noqa: BLE001
                    pass
            if app_build_reads:
                try:
                    self._finish_app_build_reads(task_id, app_build_reads, cleanup_allowed)
                except Exception as exc:  # Optional evidence cannot change the task result.
                    logger.warning("Could not record Skill App build: %s", type(exc).__name__)
            _current_driver.reset(token)
            if cleanup_allowed:
                self.steering_controls.pop(task_id, None)


    async def _call_role(
        self,
        task_id: str,
        state: AgentState,
        role: str,
        call: Callable[[], Awaitable[RoleResult]],
    ) -> tuple[RoleResult, int]:
        started = time.monotonic()
        for attempt in range(self.role_call_retry_n + 1):
            try:
                result = await call()
                return result, int((time.monotonic() - started) * 1000)
            except GatewayError as exc:
                retry = (
                    exc.category in {"transient", "malformed"}
                    and attempt < self.role_call_retry_n
                )
                self.traces.write(
                    task_id,
                    kind="system",
                    level=LogLevel.WARN if retry else LogLevel.ERROR,
                    step_seq=state.step_number,
                    message=f"{role} gateway error [{exc.category}]: {exc}",
                    payload={"role": role, "retry": attempt + 1, "will_retry": retry},
                )
                if not retry:
                    raise
        raise AssertionError("unreachable role retry state")

    def _model_call_limit(self, state: AgentState) -> int | None:
        task_limit = state.revisable.limits.model_calls
        if self.max_role_invocations != DEFAULT_MAX_ROLE_INVOCATIONS:
            limits = [value for value in (self.max_role_invocations, task_limit) if value is not None]
            return min(limits) if limits else None
        return task_limit if task_limit is not None else self.max_role_invocations

    def _model_call_meter(
        self,
        task_id: str,
        state: AgentState,
        phase: str,
    ) -> Callable[[str, dict[str, Any]], None]:
        """Persist one count immediately before each actual provider request."""
        def record(_kind: str, payload: dict[str, Any]) -> None:
            limit = self._model_call_limit(state)
            if limit is not None and state.role_invocation_count >= limit:
                from shared.task_budgets import TaskBudgetExhausted
                raise TaskBudgetExhausted("model_calls")
            state.role_invocation_count += 1
            self._persist(task_id, state)
            self.traces.write(
                task_id,
                kind="system",
                step_seq=state.step_number,
                message="role_invocation_started",
                payload={
                    "phase": phase,
                    "role": phase,
                    "task_role_invocation_ordinal": state.role_invocation_count,
                    "round": payload.get("round"),
                    "request_kind": payload.get("kind"),
                },
            )

        return record


    async def _read_task_device_date(
        self, task_id: str, read_date: Callable[[], Awaitable[str]],
    ) -> str | None:
        try:
            # The first role can use the device's date, but capture need not wait for it.
            return str(await asyncio.wait_for(read_date(), timeout=3.0))
        except Exception as exc:  # noqa: BLE001 -- optional model context
            self.traces.write(
                task_id,
                kind="system",
                level=LogLevel.WARN,
                message=f"device date unavailable: {type(exc).__name__}: {exc}",
            )
            return None

    async def _wake_and_unlock(self) -> None:
        driver = _current_driver.get() or self.driver
        fn = getattr(driver, "wake_and_unlock", None)
        if callable(fn):
            try:
                await fn()
            except Exception:  # noqa: BLE001
                pass

    async def _observe(self, *, will_send_image: bool = True) -> ObservationPackage:
        driver = _current_driver.get() or self.driver
        if driver is None:
            ui = normalize_a11y_tree({"class": "Root", "children": []})
            return ObservationPackage(
                ui=ui,
                mode=ObservationMode.TREE_ONLY,
                text_for_llm="",
                image_for_llm=None,
                annotated_png=None,
                gap_reasons=[],
            )
        transaction = ActionObservationTransaction(driver, self.observation_builder)
        package = await transaction.observe_current(
            source="orchestrator_current",
            attach_image=will_send_image,
        )
        self._persist_observation(package)
        if not package.accepted:
            capture = package.capture_meta or {}
            raise ObservationStageError(
                str(capture.get("error_stage") or "acceptance"),
                package.acceptance_reason or "observation_not_accepted",
                timed_out=bool(capture.get("timed_out")),
                fallback_edges=list(capture.get("fallback_edges") or []),
                provider_attempts=list(capture.get("provider_attempts") or []),
                cancelled_tasks=list(capture.get("cancelled_capture_tasks") or []),
            )
        return package

    def _persist_observation(self, package: ObservationPackage) -> None:
        try:
            self._persist_observation_files(package)
        except OSError:
            # Current pixels/tree stay in memory and canonical dialogue; a
            # Console preview failure is not execution-state corruption.
            package.capture_meta["diagnostic_artifact_unavailable"] = True

    def _persist_observation_files(self, package: ObservationPackage) -> None:
        if self.artifacts is None:
            return
        if package.annotated_png is not None and package.som_ref is None:
            package.som_ref = self.artifacts.save_bytes(
                "som", package.annotated_png, suffix=".png",
            )
        if package.tree_ref is None:
            package.tree_ref = self.artifacts.save_json("trees", {
                "app_id": package.ui.app_id,
                "activity": package.ui.activity,
                "filter_tier": package.ui.filter_tier,
                "text_for_llm": package.text_for_llm,
                "elements_count": len(package.ui.elements),
                "capture": package.capture_meta,
                "transaction_id": package.transaction_id,
                "accepted": package.accepted,
                "acceptance_reason": package.acceptance_reason,
                "coordinate_actionable": package.actionable,
                "index_actionable": package.index_actionable,
            })


    @staticmethod
    def _trace_refs(refs: dict[str, Any]) -> dict[str, Any]:
        return {
            key: refs.get(key)
            for key in (
                "llm_input_ref",
                "llm_output_ref",
                "tool_calls",
                "agent_rounds",
                "active_skills",
                "delivered_evidence_digest",
                "reviewer_packet_digest",
                "role_elapsed_ms",
            )
            if refs.get(key) not in (None, "", [])
        }

    def _trace_executor_step(
        self,
        task_id: str,
        state: AgentState,
        step: ExecutorStep,
        result: Any,
        ui: Any,
        mode: ObservationMode,
        refs: dict[str, Any],
        package: ObservationPackage,
    ) -> None:
        self.traces.write(
            task_id,
            kind="executor_tick",
            step_seq=state.step_number,
            message=f"{step.decision.value} -> {result.message}",
            payload={
                "schema_version": 3,
                "role": "executor",
                "decision": step.decision.value,
                "action": (
                    step.action.model_dump(mode="json") if step.action else None
                ),
                "action_pipeline": (
                    step.action_pipeline.model_dump(mode="json")
                    if step.action_pipeline else None
                ),
                "action_result": {
                    "success": bool(result.success),
                    "message": result.message,
                    "detail": result.detail,
                    "receipt": (
                        result.receipt.model_dump(mode="json")
                        if getattr(result, "receipt", None) is not None
                        else None
                    ),
                },
                "summary": step.summary,
                "subgoal_at_tick": step.subgoal_at_tick,
                "basis_observation_id": step.basis_observation_id,
                "evidence_refs": list(step.evidence_refs),
                "observation_id": package.observation_id,
                "observation_accepted": package.accepted,
                "observation_mode": mode.value,
                "app_id": getattr(ui, "app_id", ""),
                "som_ref": package.som_ref,
                "tree_ref": package.tree_ref,
                "gap_reasons": list(package.gap_reasons),
                "runtime_budget": self._remaining_budget(state),
                **self._trace_refs(refs),
            },
        )

    @staticmethod
    def _build_step_report(
        ui: Any,
        mode: ObservationMode,
        step: ExecutorStep,
        result: Any,
        refs: dict[str, Any],
        package: ObservationPackage,
    ) -> StepReport:
        return StepReport(
            action=step.action,
            executor_decision=step.decision,
            action_pipeline=step.action_pipeline,
            action_receipt=step.action_receipt,
            summary=step.summary,
            observation_digest=ui.page_summary or ui.app_id,
            observation_mode=mode,
            subgoal_at_tick=step.subgoal_at_tick,
            success=bool(result.success),
            reason=result.message,
            tree_ref=package.tree_ref,
            annotated_ref=package.som_ref,
            llm_input_ref=refs.get("llm_input_ref"),
            llm_output_ref=refs.get("llm_output_ref"),
            estimated_tokens=ui.estimated_tokens,
            observation_id=package.observation_id,
            post_observation_id=str(refs.get("post_observation_id") or ""),
            post_tree_ref=refs.get("post_tree_ref"),
            post_annotated_ref=refs.get("post_annotated_ref"),
            basis_observation_id=step.basis_observation_id,
            evidence_refs=list(step.evidence_refs),
        )

    def _persist(self, task_id: str, state: AgentState) -> None:
        self.db.update_task(
            task_id,
            state=state,
            current_node_id=state.current_subgoal or None,
        )
        from shared.recovery_context import current_execution
        execution = current_execution.get()
        if execution is not None:
            with self.db.transaction():
                execution.store.publish_manifest(task_id, state=state)

    def _succeed(self, task_id: str, state: AgentState, reason: str,
                 *, terminal_role: str = "reviewer") -> TaskStatus:
        from shared.recovery_store import RecoveryStore
        RecoveryStore(self.db,self.artifacts).finalize_tools(task_id)
        state.revisable.checkpoint_resumable = False
        self.db.update_task(
            task_id,
            status=TaskStatus.SUCCEEDED,
            failure_reason=None,
            clear_failure_reason=True,
            state=state,
            current_node_id=state.current_subgoal or None,
        )
        self.traces.write(
            task_id,
            kind="loop_tick",
            message=f"task succeeded: {reason}",
            payload={"terminal_role": terminal_role},
        )
        self.cancel_registry.clear(task_id)
        from shared.task_budgets import record_execution_attempt
        record_execution_attempt(self.db, task_id)
        self._schedule_skill_learner(task_id)
        return TaskStatus.SUCCEEDED

    def _fail(self, task_id: str, state: AgentState, reason: str, *, resumable=False) -> TaskStatus:
        from shared.task_budgets import record_execution_attempt
        state.revisable.checkpoint_resumable = resumable
        with self.db.transaction():
            self.db.update_task(
                task_id, status=TaskStatus.FAILED, failure_reason=reason,
                state=state, current_node_id=state.current_subgoal or None,
            )
            record_execution_attempt(self.db, task_id)
        self.traces.write(
            task_id,
            kind="loop_tick",
            level=LogLevel.ERROR,
            message=f"task failed: {reason}",
        )
        self.cancel_registry.clear(task_id)
        self._schedule_skill_learner(task_id)
        return TaskStatus.FAILED

    def _schedule_skill_learner(self, task_id: str) -> None:
        """Compatibility name: terminal recording only, never schedule research."""
        from agent.revisable.store import TaskStore
        from agent.skills.policy import record_local_clue
        task = self.db.get_task(task_id)
        if task is None:
            return
        try:
            record_local_clue(task, TaskStore(self.db, self.artifacts, task_id))
        except Exception as exc:  # Recording must not change the task outcome.
            self.traces.write(task_id, kind="skill", level=LogLevel.WARN,
                message=f"local_learning_clue_error: {type(exc).__name__}")

    def _finish_app_build_reads(self, task_id, reads, cleanup_allowed):
        app_builds = {}
        for package, read in reads.items():
            if not read.done():
                read.cancel()
            elif cleanup_allowed and not read.cancelled():
                snapshot = read.result()
                self.db.append_agent_record(task_id, "skill_app_build", package, snapshot)
                if snapshot.get("version_code") is not None:
                    app_builds[package] = snapshot
        if not app_builds:
            return
        task = self.db.get_task(task_id)
        if task is None or task.status not in {TaskStatus.SUCCEEDED, TaskStatus.FAILED}:
            return
        audit = asyncio.create_task(self._audit_app_builds(task, app_builds),
                                    name=f"skill-version-audit-{task_id}", context=contextvars.Context())
        self._skill_version_audits.add(audit)
        audit.add_done_callback(self._skill_version_audits.discard)

    async def _audit_app_builds(self, task, app_builds):
        from agent.revisable.store import TaskStore
        from agent.skills.policy import preferences
        from agent.skills.version_audit import audit_task_versions

        if task.id in self._learning_jobs:
            return
        self._learning_jobs.add(task.id)
        try:
            if not preferences(self.db).local_recording:
                return
            await audit_task_versions(task, TaskStore(self.db, self.artifacts, task.id),
                                      self.settings, app_builds)
        except Exception as exc:  # Detached audit failure leaves the task terminal.
            logger.warning("Skill version audit failed for %s: %s", task.id, type(exc).__name__)
        finally:
            self._learning_jobs.discard(task.id)

    async def stop_skill_version_audits(self) -> None:
        audits = tuple(self._skill_version_audits)
        for audit in audits:
            audit.cancel()
        if audits:
            await asyncio.gather(*audits, return_exceptions=True)

    async def learn_from_task(self, task_id: str, *, force: bool = False, request=None) -> dict:
        """Explicit personal optimization owns the device after source completion."""
        task = self.db.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        from agent.skills.policy import PersonalLearningRequest
        # Old flags and force cannot spend the user's channel or operate a device.
        if request is None:
            return {"ok": False, "reason": "explicit_personal_request_required"}
        request = PersonalLearningRequest.model_validate(request)
        if not request.authorized:
            return {"ok": False, "reason": "personal_cost_and_device_consent_required"}
        if task_id in self._learning_jobs:
            return {"ok": False, "reason": "learning_already_running"}
        if task.status not in {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
            return {"ok": False, "reason": "source_task_not_terminal"}
        from agent.skills.exploration import ExplorationBackend
        from agent.skills.learning import LearningBudget, run_task_learning
        from agent.skills.library import SkillLibrary, default_skills_root
        driver = self._resolve_driver(task.device_serial)
        lock = self.driver_pool.lock_for(task.device_serial) if self.driver_pool else self._device_lock
        if lock.locked():
            return {"ok": False, "reason": "device_busy"}
        self._learning_jobs.add(task_id)
        try:
            async with lock:
                busy = self.db.busy_serials()
                owner = (
                    self.driver_pool.busy_owner(task.device_serial, busy)
                    if self.driver_pool and task.device_serial else busy.get(task.device_serial)
                )
                if owner is not None:
                    return {"ok": False, "reason": "device_busy"}
                cancelled = lambda: self.is_cancel_requested(task_id)
                backend = ExplorationBackend(task, db=self.db, artifacts=self.artifacts,
                    driver=driver, settings=self.settings, library=SkillLibrary(default_skills_root()),
                    cancelled=cancelled)
                try:
                    budget = LearningBudget(cancelled=cancelled, max_calls=request.max_calls,
                        max_actions=request.max_actions, max_seconds=request.max_seconds,
                        max_job_seconds=request.max_seconds, reserve_calls=min(8, request.max_calls // 3))
                    backend.source_store.put("learning_request", "personal", {
                        **request.model_dump(), "billing_scope": "personal", "publication_scope": "local_pending"})
                    result = await run_task_learning(task, settings=self.settings, library=backend.library,
                        store=backend.source_store, backend=backend, manual=True, budget=budget)
                except asyncio.CancelledError:
                    if not self.is_cancel_requested(task_id):
                        raise
                    result = {"ok": False, "reason": "learning_cancelled", "cost": budget.snapshot()}
                finally:
                    try:
                        await backend.release_device()
                    finally:
                        backend.close()
                return {**result, "billing_scope": "personal", "publication_scope": "local_pending"}
        finally:
            self._learning_jobs.discard(task_id)
            self.cancel_registry.clear(task_id)

    def _soft_cancel_if_requested(
        self,
        task_id: str,
        state: AgentState,
    ) -> TaskStatus | None:
        if not self.cancel_registry.is_requested(task_id):
            return None
        return self._cancel(task_id, state, mode="soft")

    def _cancel(
        self,
        task_id: str,
        state: AgentState,
        *,
        mode: str,
        reason: str = "cancelled_by_operator",
    ) -> TaskStatus:
        task = self.db.get_task(task_id)
        if task is not None and task.status in {
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }:
            self.cancel_registry.clear(task_id)
            return task.status
        if mode == "hard" and task is not None and task.state is not None:
            # Reviewer reconciliation replaces the loop's state with a copy.
            # Outer cancellation handlers may still hold the pre-review object;
            # only the latest committed checkpoint can preserve completed work.
            state = task.state
        state.revisable.checkpoint_resumable = False
        self.db.update_task(
            task_id,
            status=TaskStatus.CANCELLED,
            failure_reason=reason,
            state=state,
            current_node_id=state.current_subgoal or None,
        )
        self.traces.write(
            task_id,
            kind="loop_tick",
            level=LogLevel.WARN,
            message=f"task_cancelled mode={mode}",
            payload={"mode": mode, "reason": reason},
        )
        from shared.hitl import HumanInputBroker
        HumanInputBroker(self.db).reconcile(task_id)
        self.cancel_registry.clear(task_id)
        from shared.task_budgets import record_execution_attempt
        record_execution_attempt(self.db, task_id)
        self._schedule_skill_learner(task_id)
        return TaskStatus.CANCELLED
