"""Control API + static Console (unified task management & debug)."""

from __future__ import annotations

import asyncio
import json
import hashlib
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4
from zipfile import BadZipFile

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agent.skills.policy import LearningPreferences, PersonalLearningRequest
from agent.executor import Executor
from agent.runtime import create_orchestrator
from agent.traces import TraceWriter
from control_api.data_sources import ConsoleDataSources
from control_api.services import ObservabilityQueries, task_execution_elapsed_ms
from control_api.sse import EventBus, TooManySubscribers
from control_api.workbench import workbench_event, workbench_task, workbench_tool_details, workbench_updates
from driver.desktop_target import is_desktop_binding
from driver.pool import DriverPool, parse_device_key
from driver.scrcpy_stream import REGISTRY as OBSERVATION_STREAMS
from shared.artifacts import ArtifactStore
from shared.chatgpt_auth import PendingDeviceLogin, chatgpt_status, poll_device_login, start_device_login
from shared.config import get_settings
from shared.db import Database
from shared.model_catalog import build_model_catalog, catalog_model_ids
from shared.schemas import AgentState, LogLevel, TaskStatus
from shared.task_budgets import ResumeRequest, extend_budget, resumable_budget_failure, record_execution_attempt

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
DIST_DIR = WEB_DIR / "dist"


class CreateTaskBody(BaseModel):
    instruction: str = Field(min_length=1)
    device_serials: list[str] = Field(min_length=1)
    skill_learn: bool = Field(default=False, description="Deprecated: never authorizes post-task model/device research")
    generate_test_script: bool = Field(default=False, strict=True, description="Retain clean screenshots for script recording")
    manager_model: str | None = Field(
        default=None,
        description=(
            "Shared decision-model override for Planner and Reviewer."
        ),
    )
    executor_model: str | None = None
    request_key: str | None = Field(default=None, min_length=1, max_length=160)
    hitl_enabled: bool | None = None
    recovery_policy: Literal["safe_auto", "manual", "disabled"] | None = None


class RecoverTaskBody(BaseModel):
    model_config={"extra":"forbid"}
    request_key: str = Field(min_length=1,max_length=160)


class ReplayScriptDraftBody(BaseModel):
    model_config = {"extra": "forbid"}
    device_key: str = Field(min_length=1, max_length=256)
    request_key: str = Field(min_length=1, max_length=64)
    script_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    parameters: dict[str, str] = Field(max_length=32)
    confirmed: bool = Field(strict=True)


class SkillUpsertBody(BaseModel):
    id: str = Field(min_length=1)  # alias of name
    name: str = ""
    description: str = ""
    version: str = "0.1.0"
    app: str | None = None
    kind: Literal["generic", "app_core", "workflow", "candidate"] = "generic"
    capability: str = ""
    tags: list[str] = Field(default_factory=list)
    triggers: list[str] = Field(default_factory=list)
    body: str = ""
    interface_scope: Literal["generic", "app", "system"] | None = None
    device_profiles: list[str] | None = None


class SkillUpdateBody(BaseModel):
    app: str | None = None
    kind: Literal["generic", "app_core", "workflow", "candidate"] | None = None
    capability: str | None = None
    tags: list[str] | None = None
    triggers: list[str] | None = None
    description: str | None = None
    version: str | None = None
    body: str | None = None
    interface_scope: Literal["generic", "app", "system"] | None = None
    device_profiles: list[str] | None = None


class DraftRejectBody(BaseModel):
    reason: str = ""


def _sse_format(event: dict[str, Any]) -> str:
    """Serialize a trace event dict as a single SSE message block."""
    data = json.dumps(event, ensure_ascii=False, default=str)
    # SSE data lines may not contain raw newlines; split on them.
    lines = data.split("\n")
    body = "".join(f"data: {ln}\n" for ln in lines)
    return f"{body}\n"


_DEVICE_ENVIRONMENT_RECONCILE_INTERVAL_S = 30.0


logger = logging.getLogger("control_api")


def create_app(
    *,
    planner_factory: Callable[[], Any] | None = None,
    reviewer_factory: Callable[[], Any] | None = None,
    executor_factory: Callable[[], Executor] | None = None,
    include_temp_runs: bool | None = None,
    temp_runs_root: Path = Path("/private/tmp"),
) -> FastAPI:
    """Build the Control API application.

    Optional focused-role factories let tests inject agents; production
    callers omit them and get the llm-gateway-backed Reviewer, Planner, and
    Executor. Reviewer and Planner share the configured decision model.
    """
    from desktop.configuration import apply_saved_settings
    settings = apply_saved_settings(get_settings())
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.db_path)
    artifacts = ArtifactStore(settings.artifacts_dir)
    if include_temp_runs is None:
        default_data_dir = Path(__file__).resolve().parent.parent / "data"
        include_temp_runs = settings.data_dir.resolve() == default_data_dir.resolve()
    data_sources = ConsoleDataSources(
        db,
        artifacts,
        temp_root=temp_runs_root if include_temp_runs else None,
        extra_roots=settings.console_run_roots_resolved,
    )
    bus = EventBus()
    traces = TraceWriter(db, artifacts, bus=bus)
    queries = ObservabilityQueries(db, artifacts)
    pool = DriverPool(settings)

    app = FastAPI(title="ClickClick Console API", version="0.1.0")
    app.state.db = db
    app.state.artifacts = artifacts
    app.state.queries = queries
    app.state.data_sources = data_sources
    app.state.settings = settings
    app.state.bus = bus
    app.state.driver_pool = pool
    app.state.task_preview = None

    orch = create_orchestrator(
        db,
        traces,
        planner_factory=planner_factory,
        reviewer_factory=reviewer_factory,
        executor_factory=executor_factory,
        driver=None,
        driver_pool=pool,
        artifacts=artifacts,
        settings=settings,
    )
    app.state.orchestrator = orch
    from control_api.skill_loop_jobs import SkillLoopJobs, fixture_config
    from control_api.manual_script_replay import MANUAL_REPLAY_RECORD, prepare_draft
    from control_api.script_fixture_verification import ScriptFixtureVerification, replay_activity
    from agent.skills.script_generation_jobs import ScriptGenerationJobs, can_regenerate_draft
    from shared.recovery_store import RECOVERING, RecoveryStore, RecoveryConflict
    from shared.recovery_runtime import RecoveryCoordinator
    recovery_store = RecoveryStore(db,artifacts)
    recovery = RecoveryCoordinator(orch,settings)
    skill_loop_jobs = SkillLoopJobs(db, settings, pool)
    script_verification = ScriptFixtureVerification(settings, pool, skill_loop_jobs.fixture_slot)
    script_jobs = ScriptGenerationJobs(db, artifacts, settings,
                                      verification=script_verification if fixture_config(settings) else None)
    app.state.recovery = recovery
    app.state.script_generation_jobs = script_jobs
    app.state.skill_loop_jobs = skill_loop_jobs
    _recovery_scan_task = None
    _backend_lock = None

    # ChatGPT device-code login (single pending session for local Console).
    _chatgpt_pending: dict[str, PendingDeviceLogin | None] = {"login": None}

    # Retained handles so operator cancel can hard-stop a stuck run.
    _running: dict[str, asyncio.Task] = {}
    _recovery_jobs: dict[str,asyncio.Task] = {}
    _retiring: set[asyncio.Task] = set()
    _submission_lock = asyncio.Lock()
    app.state.running_tasks = _running
    _environment_reconcile_task: asyncio.Task[None] | None = None
    _TERMINAL = (
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    )

    async def _run(task_id: str, *, generate_test_script: bool = False) -> None:
        try:
            result = await orch.run_task(task_id)
            if generate_test_script and result == TaskStatus.SUCCEEDED:
                try:
                    script_jobs.enqueue(task_id)
                except Exception as exc:
                    logger.warning("Script generation enqueue failed for %s: %s", task_id, type(exc).__name__)
        except asyncio.CancelledError:
            latest = db.get_task(task_id)
            if asyncio.current_task() not in _retiring and _running.get(task_id) is asyncio.current_task() and latest is not None and latest.status not in _TERMINAL:
                state = latest.state or AgentState(instruction=latest.instruction)
                orch._cancel(task_id, state, mode="hard")
        finally:
            _retiring.discard(asyncio.current_task())
            # Delayed cleanup from a retired worker cannot remove its successor.
            if _running.get(task_id) is not asyncio.current_task():
                return
            try:
                if app.state.task_preview is not None:
                    app.state.task_preview.budget.finished(task_id)
            except Exception:
                logger.warning("Task preview cleanup unavailable")
            _running.pop(task_id, None)
            orch.cancel_registry.clear(task_id)
            orch.clear_pause(task_id)

    async def _schedule_run(task_id: str) -> None:
        """Start the agent after the create HTTP response has been sent.

        Kicking ``_run`` with ``asyncio.create_task`` inside the create handler
        lets sync ADB connect during driver construction steal the event loop
        and delay the response — the Console then waits on submit before
        navigating to the detail page.
        """
        task = db.get_task(task_id)
        if task is None or task.status != TaskStatus.QUEUED:
            return
        existing = _running.get(task_id)
        if existing is not None and not existing.done():
            return
        handle = asyncio.create_task(_run(task_id, generate_test_script=task.generate_test_script))
        _running[task_id] = handle

    app.state.schedule_task = _schedule_run

    async def _recover_scheduled(task_id,keys,explicit):
        try:
            result=await recovery.recover(task_id,explicit=explicit)
            recovery_store.finish_requests(task_id,keys)
            if result.get("status")=="queued":
                await _schedule_run(task_id)
        except Exception:
            logger.exception("task recovery failed: %s",task_id)
        finally:
            _recovery_jobs.pop(task_id,None)

    async def _scan_recovery():
        while True:
            try:
                await recovery.safety_cleanup(set(_running)|set(_recovery_jobs))
                for header in db.task_headers():
                    task_id = header["id"]
                    handle = _running.get(task_id)
                    if handle is not None and not handle.done():
                        continue
                    if task_id in _recovery_jobs:
                        continue
                    meta = recovery_store.metadata(task_id)
                    explicit_requests = recovery_store.pending_requests(task_id)
                    if meta["status"] == "queued" and not meta["worker_token"] and not recovery_store.operations(task_id,pending=True):
                        await _schedule_run(task_id)
                    elif meta["status"] in {"running","pausing",*RECOVERING} or meta["worker_token"]:
                        if meta["status"] in {"succeeded","failed","cancelled","paused","waiting_for_input"}:
                            continue
                        if meta["recovery_protocol_version"] == 1:
                            if meta["status"] in {"running","pausing"}:
                                db.update_task(task_id,status=TaskStatus.RECOVERING)
                            if meta["recovery_policy"]!="safe_auto" and meta["desired_state"]!="pause" and not explicit_requests:
                                if meta["status"]!="recovery_blocked":
                                    db.update_task(task_id,status=TaskStatus.RECOVERY_BLOCKED)
                                    recovery_store.event(task_id,"blocked",reason="explicit_recovery_required" if meta["recovery_policy"]=="manual" else "crash_recovery_disabled")
                                continue
                            _recovery_jobs[task_id]=asyncio.create_task(_recover_scheduled(
                                task_id,explicit_requests,bool(explicit_requests) or meta["desired_state"]=="pause"))
                        elif meta["status"] in {"running","pausing"}:
                            db.update_task(task_id,status=TaskStatus.RECOVERY_BLOCKED,failure_reason="legacy_recovery_unsupported")
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("recovery scan failed")
            await asyncio.sleep(settings.task_recovery_scan_interval_s)

    @app.on_event("startup")
    async def _start_recovery():
        nonlocal _backend_lock,_recovery_scan_task
        from shared.file_lock import FileLock
        _backend_lock = FileLock(settings.data_dir / ".backend-runtime.lock").acquire()
        from shared.recovery_runtime import instance_id
        instance_id(orch)
        artifacts.reconcile_pins()
        try:
            script_jobs.resume_pending()
        except Exception as exc:
            logger.warning("Script generation resume failed: %s", type(exc).__name__)
        _recovery_scan_task = asyncio.create_task(_scan_recovery(),name="task-recovery-scanner")

    async def _hard_cancel_after(task_id: str) -> None:
        await asyncio.sleep(float(settings.task_cancel_hard_timeout_s))
        latest = db.get_task(task_id)
        if latest is None or latest.status in _TERMINAL:
            return
        handle = _running.get(task_id)
        if handle is not None and not handle.done():
            handle.cancel()
            return
        # Grace elapsed, still non-terminal, but no live runner (orphan /
        # race where the coroutine died without writing a terminal status).
        state = latest.state or AgentState(instruction=latest.instruction)
        orch._cancel(task_id, state, mode="orphan")
        await orch.finish_native_desktop_task(task_id)

    def _force_cancel_orphan(task_id: str, t) -> dict[str, Any]:
        """Mark a non-terminal task cancelled when no asyncio runner exists."""
        state = t.state or AgentState(instruction=t.instruction)
        orch._cancel(task_id, state, mode="orphan")
        latest = db.get_task(task_id)
        return {
            "task_id": task_id,
            "status": latest.status.value if latest else TaskStatus.CANCELLED.value,
            "cancel_requested": True,
            "already_terminal": True,
        }

    def _resolve_device_keys(
        requested: list[str], inv: list[dict[str, Any]]
    ) -> tuple[list[str], list[str]]:
        """Map create payload entries to inventory ``key`` values.

        Accepts full keys (``lab-a/SERIAL``) or bare ADB serials when that
        serial uniquely identifies one online device.
        """
        by_key = {d["key"]: d for d in inv if d.get("key")}
        by_serial: dict[str, list[dict[str, Any]]] = {}
        for d in inv:
            by_serial.setdefault(d["serial"], []).append(d)

        resolved: list[str] = []
        unknown: list[str] = []
        for raw in requested:
            if raw in by_key:
                resolved.append(raw)
                continue
            matches = by_serial.get(raw) or []
            if len(matches) == 1:
                resolved.append(matches[0]["key"])
                continue
            unknown.append(raw)
        return list(dict.fromkeys(resolved)), unknown

    async def _devices_payload() -> list[dict[str, Any]]:
        inv = await pool.inventory()
        busy = db.busy_serials()
        out: list[dict[str, Any]] = []
        for d in inv:
            key = d.get("key") or d["serial"]
            task_id = pool.busy_owner(key, busy)
            out.append(
                {
                    **d,
                    "key": key,
                    "busy": task_id is not None,
                    "busy_task_id": task_id,
                    "environment": pool.environment_status(key),
                }
            )
        return out

    async def _reconcile_device_environments() -> None:
        while True:
            try:
                live_busy_keys = {
                    record.device_serial
                    for task_id, handle in tuple(_running.items())
                    if not handle.done()
                    and (record := db.get_task(task_id)) is not None
                    and record.device_serial
                }
                await pool.reconcile_environments(
                    skip_keys=live_busy_keys | set(db.busy_serials()),
                )
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("automatic device environment reconciliation failed: %s", exc)
            await asyncio.sleep(_DEVICE_ENVIRONMENT_RECONCILE_INTERVAL_S)

    @app.on_event("startup")
    async def _start_device_environment_reconciler() -> None:
        nonlocal _environment_reconcile_task
        if _environment_reconcile_task is None or _environment_reconcile_task.done():
            _environment_reconcile_task = asyncio.create_task(
                _reconcile_device_environments(),
                name="device-environment-reconciler",
            )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        devices = await _devices_payload()
        any_ok = bool(devices)
        hubs = pool.hubs()
        return {
            "ok": True,
            "skill_miner_enabled": False,
            "driver": {
                "ok": any_ok,
                "mode": pool.mode,
                "device_count": len(devices),
                "hub_count": len(hubs),
                "hubs": [{"id": h["id"], "url": h["url"]} for h in hubs],
            },
            "devices": devices,
            "runtime": settings.agent_architecture,
        }

    @app.get("/api/models")
    async def list_models() -> dict[str, Any]:
        """Desensitized model catalog + resolved role defaults."""
        return build_model_catalog(settings)

    @app.get("/api/chatgpt/status")
    async def get_chatgpt_status() -> dict[str, Any]:
        return chatgpt_status(settings)

    @app.post("/api/chatgpt/login/start")
    async def chatgpt_login_start() -> dict[str, Any]:
        try:
            payload, pending = await asyncio.to_thread(start_device_login, settings)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"chatgpt login start failed: {exc}") from exc
        _chatgpt_pending["login"] = pending
        return payload

    @app.post("/api/chatgpt/login/poll")
    async def chatgpt_login_poll() -> dict[str, Any]:
        pending = _chatgpt_pending.get("login")
        if pending is None:
            raise HTTPException(
                409,
                "no pending chatgpt login; call /api/chatgpt/login/start first",
            )
        _status, body, next_pending = await asyncio.to_thread(
            poll_device_login, settings, pending,
        )
        _chatgpt_pending["login"] = next_pending
        return body

    @app.get("/api/devices")
    async def list_devices() -> list[dict[str, Any]]:
        return await _devices_payload()

    @app.post("/api/devices/{device_key:path}/initialize")
    async def initialize_device(device_key: str) -> dict[str, Any]:
        if device_key.rsplit("/", 1)[-1].startswith("ios:"):
            await pool.ios_inventory(wait=True)
        inventory = await pool.inventory()
        resolved, unknown = _resolve_device_keys([device_key], inventory)
        if unknown or not resolved:
            raise HTTPException(404, f"unknown or offline device: {device_key}")
        key = resolved[0]
        if pool.busy_owner(key, db.busy_serials()) is not None:
            raise HTTPException(409, f"device busy: {key}")
        if parse_device_key(key)[1].startswith("ios:") or is_desktop_binding(key):
            return await pool.ensure_environment(key, force=True)
        async with pool.lock_for(key):
            driver = pool.get(key)
            initialize = getattr(driver, "initialize_environment", None)
            if not callable(initialize):
                raise HTTPException(501, "driver does not support environment initialization")
            return await initialize()

    async def _create_task(
        body: CreateTaskBody, background_tasks: BackgroundTasks, *, origin="console", binding=None
    ) -> dict[str, Any]:
        # Deduplicate while preserving order. Entries are device keys
        # (``driver_id/serial`` for remote hubs) or bare serials when unique.
        seen: set[str] = set()
        requested: list[str] = []
        for s in body.device_serials:
            s = (s or "").strip()
            if not s or s in seen:
                continue
            seen.add(s)
            requested.append(s)
        if not requested:
            raise HTTPException(400, "device_serials must be non-empty")

        excluded = {"request_key", "device_serials"}
        if body.hitl_enabled is None:
            excluded.add("hitl_enabled")
        if not body.generate_test_script:
            # Omitted and false preserve existing submission fingerprints.
            excluded.add("generate_test_script")
        fingerprint = hashlib.sha256(json.dumps({
            **body.model_dump(exclude=excluded),
            "device_serials": sorted(requested),
        }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if body.request_key and (submission := db.get_submission(body.request_key)):
            if submission["request_hash"] != fingerprint:
                raise HTTPException(409, "request_key already used with a different payload")
            return {"tasks": [db.get_task(tid).model_dump() for tid in submission["task_ids"]],
                    "replayed": True}

        known = catalog_model_ids(settings)
        manager_model = (body.manager_model or "").strip() or None
        executor_model = (body.executor_model or "").strip() or None
        for label, mid in (
            ("manager_model", manager_model),
            ("executor_model", executor_model),
        ):
            if mid is None:
                continue
            if not known:
                raise HTTPException(
                    400,
                    f"{label}={mid!r} rejected: CLICKCLICK_MODELS_JSON is empty",
                )
            if mid not in known:
                raise HTTPException(400, f"{label}={mid!r} not in model catalog")

        inv = await pool.inventory()
        serials, unknown = _resolve_device_keys(requested, inv)
        if unknown:
            raise HTTPException(400, f"unknown or offline device_serials: {unknown}")

        busy = db.busy_serials()
        conflicted = {s: owner for s in serials if (owner := pool.busy_owner(s, busy))}
        if len({pool.resource_key(s) for s in serials}) != len(serials):
            raise HTTPException(409, "several selected targets share one input resource")
        if conflicted:
            raise HTTPException(
                409,
                f"device busy: {conflicted}",
            )

        created = []
        from desktop.updates import require_admission
        require_admission(settings.data_dir)
        with db.transaction():
            for serial in serials:
                record = db.create_task(
                    body.instruction,
                    AgentState(
                        instruction=body.instruction,
                        skill_learn=bool(body.skill_learn),
                        generate_test_script=body.generate_test_script,
                        manager_model=manager_model,
                        executor_model=executor_model,
                        revisable={"limits": {
                            "executor_decisions": settings.default_task_executor_decisions,
                            "model_calls": settings.default_task_model_calls,
                            "device_actions": settings.default_task_device_actions,
                            "deadline_at": (time.time() + settings.default_task_seconds
                                            if settings.default_task_seconds is not None else None),
                        }},
                    ),
                    device_serial=serial,
                )
                from shared.hitl import HitlConfig, HumanInputBroker
                HumanInputBroker(db).configure(record.id, HitlConfig(
                    enabled=settings.hitl_enabled if body.hitl_enabled is None else body.hitl_enabled,
                    max_queries=settings.hitl_max_queries, timeout_seconds=settings.hitl_timeout_seconds),
                    origin=origin, binding=binding)
                recovery_policy = orch.task_recovery_policy(serial, body.recovery_policy)
                recovery_store.enable(record.id, recovery_policy)
                if body.generate_test_script:
                    script_jobs.request(record.id)
                created.append(record.model_dump())
            if body.request_key:
                db.save_submission(body.request_key, fingerprint, [t["id"] for t in created])
        for record in created:
            # Defer agent start until after this response is flushed.
            background_tasks.add_task(_schedule_run, record["id"])

        return {"tasks": created}

    @app.post("/api/tasks")
    async def create_task(body: CreateTaskBody, background_tasks: BackgroundTasks):
        if any(serial.strip().rsplit("/", 1)[-1].startswith("ios:") for serial in body.device_serials):
            if not body.request_key or not db.get_submission(body.request_key):
                await pool.ios_inventory(wait=True)
        async with _submission_lock:
            return await _create_task(body, background_tasks)

    @app.get("/api/tasks")
    async def list_tasks(status: str | None = None, summary: bool = False) -> list[dict[str, Any]]:
        st = TaskStatus(status) if status else None
        return [
            data_sources.decorate(
                {
                    **task.model_dump(exclude={"state", "plan"} if summary else set()),
                    "execution_elapsed_ms": task_execution_elapsed_ms(task),
                },
                source,
            )
            for task, source in data_sources.list_tasks(st, include_state=not summary)
        ]

    @app.get("/api/tasks/page")
    async def task_page(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=10, ge=10, le=20),
        status: TaskStatus | None = None,
    ) -> dict[str, Any]:
        if page_size not in (10, 20):
            raise HTTPException(status_code=422, detail="page_size must be 10 or 20")
        tasks, total, actual_page = data_sources.task_page(
            page=page, page_size=page_size, status=status, background=True,
        )
        return {
            "items": [data_sources.decorate({
                **task.model_dump(exclude={"state", "plan"}),
                "execution_elapsed_ms": task_execution_elapsed_ms(task),
            }, source) for task, source in tasks],
            "total": total, "page": actual_page, "page_size": page_size,
            "indexing": data_sources.indexing and not data_sources.index_ready,
            "index_error": data_sources.index_failed,
        }

    @app.get("/api/tasks/failed/list")
    async def failed_list() -> list[dict[str, Any]]:
        return [
            data_sources.decorate(
                {
                    "id": task.id,
                    "instruction": task.instruction,
                    "failure_reason": task.failure_reason,
                    "created_at": task.created_at,
                    "updated_at": task.updated_at,
                    "execution_elapsed_ms": task_execution_elapsed_ms(task),
                    "current_node_id": task.current_node_id,
                    "current_subgoal": task.current_subgoal,
                    "step_number": task.step_number,
                    "device_serial": task.device_serial,
                },
                source,
            )
            for task, source in data_sources.list_tasks(TaskStatus.FAILED, include_state=False)
        ]

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str) -> dict[str, Any]:
        """Operator force-cancel: soft request now, hard cancel after grace.

        If the DB says queued/running but there is no live asyncio runner
        (typical after Control API restart), finalize as ``cancelled``
        immediately so the Console and busy_serials cannot stick forever.
        """
        t = db.get_task(task_id)
        if not t:
            raise HTTPException(404, "task not found")
        if t.status in _TERMINAL:
            if task_id in orch._learning_jobs:
                orch.request_cancel(task_id)
                return {"task_id": task_id, "status": t.status.value, "cancel_requested": True, "learning": True}
            return {
                "task_id": task_id,
                "status": t.status.value,
                "cancel_requested": False,
                "already_terminal": True,
            }
        recovery_store.control(task_id,"cancel")
        if t.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.PAUSING, TaskStatus.PAUSED, TaskStatus.WAITING_FOR_INPUT,TaskStatus.RECOVERING,TaskStatus.WAITING_FOR_DEVICE,TaskStatus.RECOVERY_BLOCKED):
            raise HTTPException(409, f"cannot cancel status={t.status.value}")

        handle = _running.get(task_id)
        live = handle is not None and not handle.done()

        orch.request_cancel(task_id)
        traces.write(
            task_id,
            kind="system",
            level=LogLevel.WARN,
            message="operator_cancel_requested",
        )

        if not live or t.status == TaskStatus.WAITING_FOR_INPUT:
            result = _force_cancel_orphan(task_id, t)
            await orch.finish_native_desktop_task(task_id)
            return result

        asyncio.create_task(_hard_cancel_after(task_id))
        # Re-read in case the soft path already finished between request and now.
        latest = db.get_task(task_id)
        status = latest.status.value if latest else t.status.value
        return {
            "task_id": task_id,
            "status": status,
            "cancel_requested": True,
            "already_terminal": bool(latest and latest.status in _TERMINAL),
        }

    @app.post("/api/tasks/{task_id}/pause")
    async def pause_task(task_id: str):
        task = db.get_task(task_id)
        if task is None:
            raise HTTPException(404, "task not found")
        if task.status in _TERMINAL or task.status in (TaskStatus.PAUSING, TaskStatus.PAUSED):
            return {"task_id": task_id, "status": task.status.value,
                    "pause_requested": task.status in (TaskStatus.PAUSING, TaskStatus.PAUSED)}
        if task.status == TaskStatus.WAITING_FOR_INPUT:
            if not app.state.human_input.pause_pending(task_id):
                raise HTTPException(409, "task has no pending question to pause")
            traces.write(task_id, kind="system", message="task_paused", payload={"event": "task_paused"})
            return {"task_id": task_id, "status": "paused", "pause_requested": True}
        recovery_store.control(task_id,"pause")
        if task.status.value in RECOVERING:
            return {"task_id":task_id,"status":task.status.value,"pause_requested":True}
        handle = _running.get(task_id)
        live = handle is not None and not handle.done()
        if not live and task.status != TaskStatus.QUEUED:
            raise HTTPException(409, "orphan running task has no safe pause checkpoint; inspect or cancel it")
        orch.request_pause(task_id)
        if not live:
            state = task.state or AgentState(instruction=task.instruction)
            status = orch._pause(task_id, state)
            if status == TaskStatus.PAUSED:
                status = orch._finish_pause(task_id, state)
            return {"task_id": task_id, "status": status.value, "pause_requested": True}
        db.update_task(task_id, status=TaskStatus.PAUSING)
        traces.write(task_id, kind="system", message="operator_pause_requested",
                     payload={"event": "operator_pause_requested"})
        return {"task_id": task_id, "status": "pausing", "pause_requested": True}

    @app.post("/api/tasks/{task_id}/resume")
    async def resume_task(task_id: str, background_tasks: BackgroundTasks, body: ResumeRequest | None = None):
        async with _submission_lock:
            return await _resume_checkpoint(task_id, background_tasks, body)

    async def _resume_checkpoint(task_id, background_tasks, body):
        record = db.get_task(task_id)
        if record is not None and record.status.value in RECOVERING:
            if body is not None and body.budget is not None:
                raise HTTPException(409,"crash recovery does not extend budgets; use the existing budget checkpoint flow")
            handle = _running.get(task_id)
            if handle is not None and not handle.done():
                return {"task_id":task_id,"status":record.status.value,"resumed":False,"accepted":True}
            result = await recovery.recover(task_id,explicit=True)
            if result.get("status") == "queued":
                background_tasks.add_task(_schedule_run,task_id)
            return {**result,"resumed":False}
        task = db.get_task(task_id)
        if task is None:
            raise HTTPException(404, "task not found")
        if body is not None and body.budget is not None:
            previous = db.get_agent_record(task_id, "budget_extension", body.request_key)
            if previous and previous["payload"]["increments"] != body.budget.model_dump(exclude_none=True):
                raise HTTPException(409, "request_key_conflict")
            if previous and previous["payload"].get("resumed_attempt"):
                return {"task_id": task_id, "status": task.status.value, "resumed": False,
                        "replayed": True, "execution_attempt": previous["payload"]["resumed_attempt"]}
        budget_failure = resumable_budget_failure(task)
        if task.status in _TERMINAL and not budget_failure:
            return {"task_id": task_id, "status": task.status.value, "resumed": False}
        if task.status in (TaskStatus.RUNNING, TaskStatus.QUEUED):
            handle = _running.get(task_id)
            if task.status == TaskStatus.RUNNING and (handle is None or handle.done()):
                raise HTTPException(409, "orphan running task cannot resume; inspect or cancel it")
            return {"task_id": task_id, "status": task.status.value, "resumed": False}
        if task.status != TaskStatus.PAUSED and not budget_failure:
            raise HTTPException(409, "pause has not reached a safe checkpoint yet")
        if (body is None or body.budget is None) and app.state.human_input.resume_paused(task_id):
            traces.write(task_id, kind="system", message="operator_resume_requested",
                         payload={"event": "operator_resume_requested"})
            return {"task_id": task_id, "status": "waiting_for_input", "resumed": True}
        if task.state is None or not task.state.revisable.checkpoint_version:
            raise HTTPException(409, "task has no clean checkpoint")
        state = task.state
        continuing_failure = budget_failure or state.revisable.stop_reason == "budget_exhausted"
        handle = _running.get(task_id)
        if handle is not None and not handle.done():
            raise HTTPException(409, "previous execution is still cleaning up")
        serial = task.device_serial
        if serial:
            owner = pool.busy_owner(serial, db.busy_serials(), excluding_task=task_id)
            if owner is not None or pool.lock_for(serial).locked():
                raise HTTPException(409, "device is busy; checkpoint retained")
        from desktop.updates import require_admission
        require_admission(settings.data_dir)
        if continuing_failure:
            record_execution_attempt(db, task_id)
        try:
            extend_budget(db, task, body or ResumeRequest(), default_decisions=orch.max_steps,
                          default_calls=orch.max_role_invocations)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        dimension = orch.exhausted_budget(state)
        if dimension is not None and task.status == TaskStatus.PAUSED:
            from agent.skills.script_checkpoint import pending_script_operation

            if pending_script_operation(recovery_store, task_id) is not None:
                dimension = None  # Read-only submission verification does not need dispatch budget.
        if dimension is not None:
            if task.status == TaskStatus.PAUSED:
                orch._budget_fail(task_id, state, dimension)
            else:
                state.revisable.budget_kind = dimension
                db.update_task(task_id, state=state)
            return {"task_id": task_id, "status": "failed", "resumed": False,
                    "stop_reason": "budget_exhausted", "budget_kind": dimension}
        orch.clear_pause(task_id)
        orch.cancel_registry.clear(task_id)
        state.revisable.paused_at = None
        state.revisable.stop_reason = None
        state.revisable.budget_kind = None
        state.revisable.checkpoint_resumable = False
        # Failed attempts remain immutable; normal operator pause stays in its attempt.
        if continuing_failure:
            state.revisable.execution_attempt += 1
            state.revisable.attempt_started_at = time.time()
        with db.transaction():
            recovery_store.control(task_id,"run")
            db.update_task(task_id, status=TaskStatus.QUEUED, state=state, clear_failure_reason=True)
            if body is not None and body.budget is not None:
                renewal = db.get_agent_record(task_id, "budget_extension", body.request_key)
                db.append_agent_record(task_id, "budget_extension", body.request_key, {
                    **renewal["payload"], "resumed_attempt": state.revisable.execution_attempt,
                })
        traces.write(task_id, kind="system", message="operator_resume_requested",
                     payload={"event": "operator_resume_requested"})
        if (db.get_agent_record(task_id, "gui_script_run", "binding") is not None
                and recovery_store.operations(task_id, pending=True)):
            result = await recovery.recover(task_id, explicit=True)
            if result.get("status") == TaskStatus.QUEUED.value:
                background_tasks.add_task(_schedule_run, task_id)
            return {**result, "resumed": result.get("status") == TaskStatus.QUEUED.value}
        background_tasks.add_task(_schedule_run, task_id)
        return {"task_id": task_id, "status": "queued", "resumed": True,
                "execution_attempt": state.revisable.execution_attempt}

    @app.post("/api/tasks/{task_id}/recover")
    async def recover_task(task_id: str,body: RecoverTaskBody,background_tasks: BackgroundTasks):
        async with _submission_lock:
            if db.get_task(task_id) is None:
                raise HTTPException(404,"task not found")
            prior=db._conn.execute("SELECT response_json FROM recovery_requests WHERE task_id=? AND request_key=?",(task_id,body.request_key)).fetchone()
            if prior:
                try:
                    return recovery_store.request(task_id,body.request_key,body.model_dump(),{})
                except RecoveryConflict as exc:
                    raise HTTPException(409,str(exc)) from exc
            meta = recovery_store.metadata(task_id)
            if meta["status"] in {"succeeded","failed","cancelled"}:
                return {"task_id":task_id,"accepted":False,"status":meta["status"]}
            if not meta["recovery_protocol_version"] or meta["recovery_policy"]=="disabled":
                raise HTTPException(409,"legacy recovery unsupported" if not meta["recovery_protocol_version"] else "crash recovery disabled")
            previous = db._conn.execute("SELECT payload_digest,response_json FROM recovery_requests WHERE task_id=? AND request_key=?",
                                        (task_id,body.request_key)).fetchone()
            response = {"task_id":task_id,"accepted":True,"status":db.get_task(task_id).status.value}
            try:
                response = recovery_store.request(task_id,body.request_key,body.model_dump(),response)
            except RecoveryConflict as exc:
                raise HTTPException(409,str(exc)) from exc
            if previous:
                return response
            async def request_recovery():
                live = _running.get(task_id)
                if live is not None and not live.done():
                    return
                result = await recovery.recover(task_id,explicit=True)
                recovery_store.finish_requests(task_id,[body.request_key])
                if result.get("status") == "queued":
                    await _schedule_run(task_id)
            background_tasks.add_task(request_recovery)
            return response

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> dict[str, Any]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        task, source = located
        return data_sources.decorate(source.queries.task_detail(task), source)

    @app.get("/api/tasks/{task_id}/replay")
    async def replay(task_id: str) -> dict[str, Any]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        _task, source = located
        try:
            return data_sources.decorate(source.queries.replay(task_id), source)
        except KeyError:
            raise HTTPException(404, "task not found") from None

    @app.get("/api/tasks/{task_id}/timeline")
    async def timeline(task_id: str) -> dict[str, Any]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        _task, source = located
        try:
            return data_sources.decorate(source.queries.timeline(task_id), source)
        except KeyError:
            raise HTTPException(404, "task not found") from None

    @app.get("/api/workbench/tasks")
    async def workbench_tasks():
        active = [
            task
            for status in (
                TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.PAUSING,
                TaskStatus.PAUSED, TaskStatus.WAITING_FOR_INPUT,
                TaskStatus.RECOVERING, TaskStatus.WAITING_FOR_DEVICE, TaskStatus.RECOVERY_BLOCKED,
            )
            for task in db.list_tasks(status, include_state=False)
        ]
        active.sort(key=lambda task: task.updated_at, reverse=True)
        return [{"id": task.id, "instruction": task.instruction,
                 "status": task.status.value} for task in active[:24]]

    @app.get("/api/tasks/{task_id}/workbench")
    async def task_workbench(
        task_id: str, response: Response, after_event_id: int | None = Query(default=None, ge=0),
    ):
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        task, source = located
        preview_supported = False
        if not source.read_only and app.state.task_preview is not None:
            from control_api.preview import safe_preview_projection
            preview_supported = safe_preview_projection(
                task, settings=settings, pool=pool, enabled=True, base_url="",
            )["preview_support"]["status"] == "supported"
        response.headers["Cache-Control"] = "no-store"
        snapshot = workbench_task(task, source.db, read_only=source.read_only,
                                  preview_supported=preview_supported)
        if after_event_id is not None:
            snapshot["updates"] = workbench_updates(source.db, task_id, after_event_id)
        return snapshot

    @app.get("/api/tasks/{task_id}/workbench/tool")
    async def task_workbench_tool(
        task_id: str, response: Response,
        invocation_id: str = Query(min_length=1, max_length=256),
        call_id: str = Query(min_length=1, max_length=256),
    ):
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        _, source = located
        details = workbench_tool_details(source.db, task_id, invocation_id, call_id)
        if details is None:
            raise HTTPException(404, "tool call not found")
        response.headers["Cache-Control"] = "no-store"
        return details

    @app.get("/api/tasks/{task_id}/workbench/step-frames")
    def workbench_step_frames(
        task_id: str, response: Response, step: int = Query(ge=0),
        observation_id: str = Query(min_length=1, max_length=256),
    ):
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        _, source = located
        response.headers["Cache-Control"] = "no-store"
        # Native execution saves the zero-based StepReport before publishing its
        # one-based Timeline tick. The observation identity disambiguates the report.
        report = next((row for row in source.db.list_steps(task_id)
                       if row["seq"] == step - 1 and row.get("observation_id") == observation_id
                       and "executor_decision" in row), None)
        if report is None:
            return {"before": None, "after": None}

        def frame(ref, obs_id):
            if ref:
                return ref
            record = source.db.get_agent_record(task_id, "observation", obs_id) if obs_id else None
            return record["payload"].get("image_ref") if record else None

        return {"before": frame(report.get("annotated_ref"), observation_id),
                "after": frame(report.get("post_annotated_ref"), report.get("post_observation_id"))}

    @app.get("/api/tasks/{task_id}/jev-checks")
    async def jev_checks(task_id: str) -> dict[str, Any]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        _task, source = located
        return data_sources.decorate(source.queries.jev_checks(task_id), source)

    @app.get("/api/tasks/{task_id}/steps/{node_id}/{seq}/debug")
    async def step_debug(task_id: str, node_id: str, seq: int) -> dict[str, Any]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "step not found")
        _task, source = located
        try:
            return data_sources.decorate(
                source.queries.step_debug(task_id, node_id, seq), source,
            )
        except KeyError:
            raise HTTPException(404, "step not found") from None

    @app.get("/api/tasks/{task_id}/traces")
    async def task_traces(
        task_id: str, level: str | None = Query(default=None)
    ) -> list[dict[str, Any]]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        _task, source = located
        return source.queries.traces(task_id, level)

    @app.get("/api/tasks/{task_id}/stream")
    async def task_stream(task_id: str, view: Literal["trace", "workbench"] = "trace"):
        """SSE stream of trace events for a task.

        Replays already-persisted ticks from the DB first, then switches to
        live events from the in-process pub/sub. For a terminal task the
        stream closes after the replay; for a running task it tails live
        events until the task becomes terminal, then drains and closes.
        The subscriber queue is cleaned up on disconnect via ``try/finally``.
        """
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        task, source = located
        source_db = source.db

        def event_frame(event):
            if view == "workbench":
                event = workbench_event(event)
            return _sse_format(event) if event is not None else None

        def replay_frames():
            for ev in source_db.list_traces(task_id):
                if frame := event_frame(ev.model_dump()):
                    yield frame

        if source.read_only:
            async def external_event_gen():
                for frame in replay_frames():
                    yield frame

            return StreamingResponse(
                external_event_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
            )
        try:
            queue, unsubscribe = bus.subscribe(task_id)
        except TooManySubscribers:
            raise HTTPException(429, "too many SSE subscribers for this task") from None

        async def event_gen():
            try:
                # 1) Replay already-persisted ticks.
                for frame in replay_frames():
                    yield frame
                # 2) A terminal task won't produce more events; close so the
                #    client can finalize without waiting on a keepalive.
                if task.status in _TERMINAL:
                    return
                # 3) Live tail until the task becomes terminal.
                while True:
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                        if frame := event_frame(ev):
                            yield frame
                    except asyncio.TimeoutError:
                        # Keepalive comment frame keeps idle connections open.
                        yield ": keepalive\n\n"
                        continue
                    # After delivering an event, check terminality. A terminal
                    # task won't produce more events, so drain the queue and
                    # close so the client can finalize.
                    latest = source_db.get_task(task_id)
                    if latest and latest.status in _TERMINAL:
                        while not queue.empty():
                            if frame := event_frame(queue.get_nowait()):
                                yield frame
                        return
            finally:
                unsubscribe()

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.get("/api/artifacts/{ref:path}")
    async def get_artifact(ref: str) -> FileResponse:
        try:
            path = data_sources.resolve_artifact(ref)
        except ValueError as exc:
            raise HTTPException(403, "artifact ref not authorized") from exc
        if path is None:
            raise HTTPException(404, "artifact not found")
        return FileResponse(path)

    @app.get("/api/tasks/{task_id}/artifacts/{ref:path}")
    async def get_task_artifact(task_id: str, ref: str) -> FileResponse:
        """Serve an artifact directly from its task's data source."""
        try:
            path = data_sources.resolve_artifact(ref, task_id=task_id)
        except ValueError as exc:
            raise HTTPException(403, "artifact ref not authorized") from exc
        if path is None:
            raise HTTPException(404, "artifact not found")
        return FileResponse(path)

    @app.get("/api/tasks/{task_id}/script-generation")
    async def get_script_generation(task_id: str) -> dict[str, Any] | None:
        if db.get_task(task_id) is None:
            raise HTTPException(404, "task not found")
        return script_jobs.status(task_id)

    @app.get("/api/tasks/{task_id}/script-activity")
    def get_script_activity(task_id: str, response: Response) -> dict[str, Any]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        task, source = located
        response.headers["Cache-Control"] = "no-store"
        if source.read_only:
            return {"generation": None, "steps": [], "runs": []}
        generation = script_jobs.status(task_id)
        if not generation and task.generate_test_script:
            generation = {"status": "waiting"}
        activity = script_verification.activity(task_id, generation, manual_replay=task.status == TaskStatus.SUCCEEDED)
        if (task.status == TaskStatus.SUCCEEDED and task.generate_test_script and generation
                and can_regenerate_draft(generation)):
            activity["can_regenerate"] = True
        for attempt, record in enumerate(db.list_agent_records(task_id, MANUAL_REPLAY_RECORD), 1):
            replay = db.get_task(record["key"])
            if replay is None:
                continue
            final = db.get_agent_record(replay.id, "gui_script_run", "final")
            activity["runs"].append({
                **replay_activity(db, replay, attempt, final["payload"] if final else {}),
                "kind": "manual", "script_hash": record["payload"]["script_hash"],
            })
        return {"generation": generation, **activity}

    @app.post("/api/tasks/{task_id}/script-generation/regenerate")
    async def regenerate_script_draft(task_id: str) -> dict[str, Any]:
        from desktop.updates import require_admission

        require_admission(settings.data_dir)
        if not script_jobs.regenerate_draft(task_id):
            raise HTTPException(409, "script_draft_regeneration_unavailable")
        return script_jobs.status(task_id)

    @app.post("/api/tasks/{task_id}/script-generation/replay")
    async def replay_script_draft(task_id: str, body: ReplayScriptDraftBody,
                                  background_tasks: BackgroundTasks) -> dict[str, str]:
        from desktop.updates import require_admission
        from shared.hitl import HitlConfig, HumanInputBroker
        from shared.recovery_store import digest

        if not body.confirmed:
            raise HTTPException(400, "script_replay_confirmation_required")
        key = f"script-replay:{task_id}:{body.request_key}"
        fingerprint = digest(body.model_dump())
        async with _submission_lock:
            if existing := db.get_submission(key):
                if existing["request_hash"] != fingerprint:
                    raise HTTPException(409, "script_replay_request_conflict")
                replay_id = existing["task_ids"][0]
            else:
                source = db.get_task(task_id)
                if source is None:
                    raise HTTPException(404, "task not found")
                draft = script_jobs.status(task_id) or {}
                if (source.status != TaskStatus.SUCCEEDED or draft.get("status") != "draft"
                        or not draft.get("bundle_ref") or draft.get("script_hash") != body.script_hash):
                    raise HTTPException(409, "script_replay_draft_unavailable")
                device = next((item for item in await pool.inventory() if item.get("key") == body.device_key), None)
                if (not device or device.get("driver_id") != "local" or device.get("state") != "device"
                        or device.get("platform", "android") != "android"):
                    raise HTTPException(409, "script_replay_device_unavailable")
                if body.device_key in db.busy_serials():
                    raise HTTPException(409, "script_replay_device_busy")
                require_admission(settings.data_dir)
                try:
                    script, asset_root = await asyncio.to_thread(
                        prepare_draft, artifacts.resolve(draft["bundle_ref"]),
                        settings.data_dir.resolve() / "manual-script-replay" / uuid4().hex,
                        body.script_hash, body.parameters,
                    )
                except (BadZipFile, KeyError, OSError, ValueError) as exc:
                    raise HTTPException(422, "script_replay_invalid_draft_or_parameters") from exc

                goal = f"Script test · {script.app_id}"
                state = AgentState(instruction=goal)
                state.revisable.limits.deadline_at = time.time() + (settings.default_task_seconds or 900)
                state.revisable.limits.device_actions = settings.default_task_device_actions
                with db.transaction():
                    if body.device_key in db.busy_serials():
                        raise HTTPException(409, "script_replay_device_busy")
                    replay_id = db.create_task(goal, state, device_serial=body.device_key).id
                    db.append_agent_record(replay_id, "gui_script_run", "binding", {
                        "script": script.model_dump(mode="json"), "script_hash": body.script_hash,
                        "serial": body.device_key, "parameters": body.parameters, "fixture": None,
                        "formal_recovery": False, "takeover_seconds": 30, "asset_root": asset_root,
                        "replay_options": {"allow_launch_from_current_app": True},
                    })
                    db.append_agent_record(task_id, MANUAL_REPLAY_RECORD, replay_id, {"script_hash": body.script_hash})
                    HumanInputBroker(db).configure(replay_id, HitlConfig(enabled=True))
                    recovery_store.enable(replay_id, "manual")
                    db.save_submission(key, fingerprint, [replay_id])
            background_tasks.add_task(_schedule_run, replay_id)
        return {"task_id": replay_id}

    @app.get("/api/tasks/{task_id}/script-generation/download")
    async def download_generated_script(task_id: str) -> FileResponse:
        result = script_jobs.status(task_id)
        ref = result.get("bundle_ref") if result and result.get("status") in {"draft", "verifying"} else None
        if not ref:
            raise HTTPException(404, "script draft not available")
        path = artifacts.resolve(ref)
        if not path.is_file():
            raise HTTPException(404, "script draft unavailable")
        return FileResponse(path, media_type="application/zip", filename=f"clickclick-{task_id}-script.zip")

    @app.post("/api/tasks/{task_id}/script-generation/approve")
    async def approve_generated_script(task_id: str) -> dict[str, Any]:
        if db.get_task(task_id) is None:
            raise HTTPException(404, "task not found")
        try:
            return script_jobs.approve(task_id)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, "script publication not available") from exc

    # ------------------------------------------------------------------
    # Skills filesystem API (canonical CRUD + pending-patch review)
    # ------------------------------------------------------------------
    def _skills_lib():
        from agent.skills.library import SkillLibrary

        return SkillLibrary()

    def _skill_summary(p: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": p.id,
            "name": getattr(p, "name", None) or p.id,
            "description": getattr(p, "description", None) or "",
            "version": getattr(p, "version", None) or "0.1.0",
            "app_name": p.app or "",
            "app": p.app or "",
            "kind": p.kind,
            "interface_scope": p.interface_scope,
            "device_profiles": p.device_profiles,
            "capability": getattr(p, "capability", ""),
            "intent_tags": list(p.tags),
            "tags": list(p.tags),
            "triggers": list(p.triggers),
            "source": getattr(p, "source", None) or "filesystem",
            "path": str(p.path),
        }
        return row

    def _skill_detail(p: Any) -> dict[str, Any]:
        row = _skill_summary(p)
        body = getattr(p, "body", "") or ""
        row["body"] = body
        row["frontmatter"] = dict(p.frontmatter or {})
        return row

    @app.get("/api/skills")
    async def list_skills(
        app: str | None = None,
        app_name: str | None = None,
        q: str = "",
    ) -> list[dict[str, Any]]:
        """List filesystem skills under ``skills/`` (runtime SoT)."""
        lib = _skills_lib()
        packs = lib.list_for_api(
            app=app or app_name,
            q=q,
        )
        return [_skill_summary(p) for p in packs]

    @app.post("/api/skills")
    async def create_skill(body: SkillUpsertBody) -> dict[str, Any]:
        from agent.skills.library import SkillConflictError, SkillPathJailError

        lib = _skills_lib()
        try:
            pack = lib.create_canonical(
                skill_id=body.id,
                name=body.name or body.id,
                description=body.description,
                version=body.version,
                app=body.app,
                kind=body.kind,
                capability=body.capability,
                tags=body.tags,
                triggers=body.triggers,
                body=body.body,
                interface_scope=body.interface_scope,
                device_profiles=body.device_profiles,
            )
        except SkillConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (SkillPathJailError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return _skill_detail(pack)

    @app.get("/api/skills/pending")
    async def list_pending_skills() -> list[dict[str, Any]]:
        from agent.skills.pending import list_pending

        return [
            {
                "id": p.id,
                "gist": p.gist,
                "target": p.target_rel,
                "status": p.status,
                "operation": p.operation,
                "source_task_id": p.meta.get("source_task_id") or "",
                "outcome": p.meta.get("outcome") or "",
                "app": p.meta.get("app") or "",
            }
            for p in list_pending(root=_skills_lib().root)
        ]

    @app.get("/api/skills/pending/{pending_id}")
    async def get_pending_skill(pending_id: str) -> dict[str, Any]:
        from agent.skills.library import SkillNotFoundError
        from agent.skills.pending import pending_diff

        try:
            return pending_diff(pending_id, root=_skills_lib().root)
        except SkillNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/skills/pending/{pending_id}/approve")
    async def approve_pending_skill(pending_id: str) -> dict[str, Any]:
        from agent.skills.library import SkillNotFoundError, SkillPathJailError
        from agent.skills.pending import approve_pending, get_pending
        from shared.file_lock import FileLockBusy

        root = _skills_lib().root
        try:
            dest = approve_pending(pending_id, root=root)
        except SkillNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FileLockBusy as exc:
            raise HTTPException(409, "another Skill publication is in progress") from exc
        except (SkillPathJailError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        item = get_pending(pending_id, root=root)
        return {"ok": True, "path": str(dest), "id": pending_id,
                **({"operation": item.operation} if item else {})}

    @app.post("/api/skills/pending/{pending_id}/reject")
    async def reject_pending_skill(
        pending_id: str, body: DraftRejectBody | None = None,
    ) -> dict[str, Any]:
        from agent.skills.library import SkillNotFoundError
        from agent.skills.pending import reject_pending

        body = body or DraftRejectBody()
        try:
            reject_pending(pending_id, reason=body.reason, root=_skills_lib().root)
        except SkillNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, "id": pending_id, "status": "rejected"}

    @app.post("/api/tasks/{task_id}/learn")
    async def learn_from_task(task_id: str, body: PersonalLearningRequest) -> dict[str, Any]:
        defaults = {"max_calls": settings.learning_default_calls, "max_actions": settings.learning_default_actions,
                    "max_seconds": settings.learning_default_seconds}
        body = body.model_copy(update={key: value for key, value in defaults.items() if key not in body.model_fields_set})
        task = db.get_task(task_id)
        if task is None:
            raise HTTPException(404, "task not found")
        if not body.authorized:
            raise HTTPException(400, "personal_cost_and_device_consent_required")
        if body.run_regression:
            closure = skill_loop_jobs.start(task, body)
            return {"ok": closure["status"] not in {"blocked", "error"}, "closure": closure}
        result = await orch.learn_from_task(task_id, request=body)
        # Keep skipped and rejected runs observable even when no pending skill exists.
        from agent.skills.telemetry import safe_payload
        try:
            artifacts.save_json("skill-learning/results/" + task_id, {
                "source_task_id": task_id, "created_at": time.time(),
                "status": "completed" if result.get("ok") else "stopped",
                "result": {**safe_payload(result), "cost": result.get("cost")}})
        except (OSError, ValueError):
            logging.getLogger(__name__).exception("Could not persist learning Console outcome")
        return result

    @app.get("/api/tasks/{task_id}/skill-loop")
    async def get_skill_loop(task_id: str) -> dict[str, Any]:
        if db.get_task(task_id) is None:
            raise HTTPException(404, "task not found")
        return {"closure": skill_loop_jobs.status(task_id)}

    @app.post("/api/tasks/{task_id}/skill-loop/cancel")
    async def cancel_skill_loop(task_id: str) -> dict[str, Any]:
        if db.get_task(task_id) is None:
            raise HTTPException(404, "task not found")
        return {"closure": skill_loop_jobs.cancel(task_id)}

    @app.get("/api/learning/preferences")
    async def learning_preferences() -> dict[str, Any]:
        from agent.skills.policy import preferences
        return preferences(db).model_dump()

    @app.get("/api/learning/defaults")
    async def learning_defaults() -> dict[str, Any]:
        return {"max_calls": settings.learning_default_calls, "max_actions": settings.learning_default_actions,
                "max_seconds": settings.learning_default_seconds}

    @app.put("/api/learning/preferences")
    async def update_learning_preferences(body: LearningPreferences) -> dict[str, Any]:
        from agent.skills.policy import save_preferences
        return save_preferences(db, body)

    @app.get("/api/tasks/{task_id}/learning-contribution")
    async def learning_contribution(task_id: str) -> dict[str, Any]:
        from agent.skills.policy import export_contribution
        if db.get_task(task_id) is None:
            raise HTTPException(404, "task not found")
        try:
            return export_contribution(task_id, db)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/skills/{skill_id}")
    async def get_skill(skill_id: str) -> dict[str, Any]:
        lib = _skills_lib()
        pack = lib.get(skill_id, include_candidates=True)
        if pack is None:
            raise HTTPException(404, "skill not found")
        return _skill_detail(pack)

    @app.put("/api/skills/{skill_id}")
    async def update_skill(skill_id: str, body: SkillUpdateBody) -> dict[str, Any]:
        from agent.skills.library import SkillConflictError, SkillNotFoundError, SkillPathJailError

        lib = _skills_lib()
        try:
            pack = lib.update_skill(
                skill_id,
                app=body.app,
                kind=body.kind,
                capability=body.capability,
                tags=body.tags,
                triggers=body.triggers,
                description=body.description,
                version=body.version,
                body=body.body,
                extra_frontmatter={
                    key: value for key, value in {
                        "interface_scope": body.interface_scope,
                        "device_profiles": body.device_profiles,
                    }.items() if value is not None
                },
            )
        except SkillNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SkillConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (SkillPathJailError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return _skill_detail(pack)

    @app.delete("/api/skills/{skill_id}")
    async def delete_skill(skill_id: str) -> dict[str, Any]:
        from agent.skills.library import SkillNotFoundError, SkillPathJailError

        lib = _skills_lib()
        try:
            lib.delete_canonical(skill_id)
        except SkillNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SkillPathJailError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "id": skill_id}

    @app.get("/api/tasks/{task_id}/learning-traces")
    async def learning_traces(task_id: str,
        session_offset: int = Query(0, ge=0), session_limit: int = Query(20, ge=1, le=20),
        entry_limit: int = Query(60, ge=1, le=100), entry_before: int | None = Query(None, ge=1),
        job_id: str | None = Query(None, max_length=128),
        result_offset: int = Query(0, ge=0), result_limit: int = Query(20, ge=1, le=20),
    ) -> dict[str, Any]:
        from control_api.learning_traces import task_learning_traces
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        _task, source = located
        result = task_learning_traces(task_id, source, data_sources, _skills_lib().root,
            session_offset=session_offset, session_limit=session_limit, entry_limit=entry_limit,
            entry_before=entry_before, job_id=job_id, result_offset=result_offset, result_limit=result_limit)
        closure = skill_loop_jobs.status(task_id) if not source.read_only else None
        result["running"] = task_id in orch._learning_jobs or bool(
            closure and closure["status"] in {"queued", "running"}
        )
        return data_sources.decorate(result, source)

    @app.get("/api/tasks/{task_id}/skill-links")
    async def task_skill_links(task_id: str) -> dict[str, Any]:
        located = data_sources.locate(task_id)
        if located is None:
            raise HTTPException(404, "task not found")
        task, source = located
        used: list[str] = []
        seen: set[str] = set()
        for ev in source.db.list_traces(task_id):
            if ev.kind not in (
                "planner_decision",
                "reviewer_decision",
                "executor_tick",
            ):
                continue
            payload = ev.payload or {}
            for sid in payload.get("skill_ids") or []:
                s = str(sid).strip()
                if s and s not in seen:
                    seen.add(s)
                    used.append(s)
            for call in payload.get("tool_calls") or []:
                if not isinstance(call, dict) or call.get("name") != "load_skill":
                    continue
                arguments = call.get("arguments") or {}
                s = str(arguments.get("skill_id") or "").strip() if isinstance(arguments, dict) else ""
                if s and s not in seen and call.get("status") == "succeeded":
                    seen.add(s)
                    used.append(s)
        from agent.skills.pending import list_pending

        pending = [
            {
                "id": item.id,
                "gist": item.gist,
                "target": item.target_rel,
                "status": item.status,
                "operation": item.operation,
                "source_task_id": item.meta.get("source_task_id") or "",
                "outcome": item.meta.get("outcome") or "",
                "app": item.meta.get("app") or "",
            }
            for item in list_pending(root=_skills_lib().root, status="")
            if str(item.meta.get("source_task_id") or "") == task_id
        ]
        response = {"task_id": task_id, "skill_ids": used, "pending": pending}
        audits = source.db.list_agent_records(task_id, "skill_version_audit")
        if audits:
            response["version_audits"] = [row["payload"] for row in audits]
        audit_run = source.db.get_agent_record(task_id, "skill_version_audit_run", "task")
        if audit_run:
            response["version_audit_run"] = audit_run["payload"]
        return data_sources.decorate(response, source)

    # Release process-owned task observation resources on normal shutdown.
    @app.on_event("shutdown")
    async def _shutdown_observation_streams() -> None:
        nonlocal _recovery_scan_task,_backend_lock
        if _recovery_scan_task is not None:
            _recovery_scan_task.cancel()
            await asyncio.gather(_recovery_scan_task,return_exceptions=True)
            _recovery_scan_task = None
        jobs=tuple(_recovery_jobs.values())
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs,return_exceptions=True)
        from shared.recovery_runtime import journal_for
        for task_id,handle in tuple(_running.items()):
            if handle.done():
                continue
            _retiring.add(handle)
            meta=recovery_store.metadata(task_id)
            if meta["recovery_protocol_version"]==1 and meta["desired_state"]!="cancel" and meta["status"] not in {"succeeded","failed","cancelled"}:
                # Shutdown retires ownership; it is not user cancellation.
                with db.transaction():
                    db._conn.execute("UPDATE tasks SET execution_epoch=execution_epoch+1,worker_token=NULL,status='recovering' WHERE id=?",(task_id,))
                try:
                    driver=await asyncio.to_thread(orch._resolve_driver,meta["device_serial"])
                    close=getattr(driver,"close_execution",None)
                    if close:
                        await close(meta["device_serial"] or "default",task_id,meta["execution_epoch"])
                    else:
                        journal_for(orch).close_task(meta["device_serial"] or "default",task_id,meta["execution_epoch"])
                except Exception:
                    pass  # Persisted device quarantine survives shutdown.
            handle.cancel()
        if _running:
            await asyncio.wait(tuple(_running.values()),timeout=5)
        await skill_loop_jobs.close()
        await script_jobs.close()
        await orch.stop_skill_version_audits()
        nonlocal _environment_reconcile_task
        reconcile_task, _environment_reconcile_task = _environment_reconcile_task, None
        if reconcile_task is not None:
            reconcile_task.cancel()
            await asyncio.gather(reconcile_task, return_exceptions=True)
        await pool.stop_inventory()
        data_sources.close()
        try:
            if app.state.task_preview is not None:
                app.state.task_preview.budget.clear()
        except Exception:
            logger.warning("Task preview shutdown unavailable")
        await OBSERVATION_STREAMS.shutdown()
        if _backend_lock is not None:
            _backend_lock.close()
            _backend_lock = None

    from control_api.assistant import mount_assistant_api
    from control_api.hitl import mount_human_input
    mount_human_input(app, db=db, traces=traces, schedule_run=_schedule_run)

    mount_assistant_api(app, db=db, artifacts=artifacts, pool=pool, settings=settings,
                        create_task=_create_task, task_body=CreateTaskBody,
                        submission_lock=_submission_lock)

    if settings.mcp_http_enabled:
        from control_api.mcp_http import http_base_url
        from starlette.responses import JSONResponse

        @app.api_route("/mcp", methods=["GET", "POST", "DELETE"])
        @app.api_route("/mcp/{path:path}", methods=["GET", "POST", "DELETE"])
        async def moved_mcp(path: str = ""):
            return JSONResponse({"detail": "HTTP MCP now runs as a separate local service; re-export the connection.",
                                 "mcp_url": http_base_url(settings) + "/mcp/"}, status_code=410)
    from control_api.setup import mount_setup_api
    mount_setup_api(app, settings=settings, submission_lock=_submission_lock, scan_ios=pool.ios_inventory)

    # Mount last so the preview's stricter boundary also covers rejections by
    # existing middleware. It bypasses every original business route unchanged.
    preview_routes, preview_middleware = list(app.router.routes), list(app.user_middleware)
    try:
        from control_api.preview import mount_preview_api
        app.state.task_preview = mount_preview_api(app, db=db, pool=pool, settings=settings)
    except Exception as exc:
        app.router.routes[:] = preview_routes
        app.user_middleware[:] = preview_middleware
        app.state.task_preview = None
        logger.warning("Task preview initialization unavailable (%s)", type(exc).__name__)

    # Serve the built Console as an SPA. StaticFiles(html=True) only falls back
    # to index.html for directory paths, so React Router deep links like
    # /tasks/<id> would otherwise 404 with {"detail":"Not Found"}.
    if DIST_DIR.exists():
        dist_root = DIST_DIR.resolve()
        assets_dir = dist_root / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/")
        async def console_index() -> FileResponse:
            return FileResponse(dist_root / "index.html")

        @app.get("/{full_path:path}")
        async def console_spa(full_path: str) -> FileResponse:
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = (dist_root / full_path).resolve()
            try:
                candidate.relative_to(dist_root)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail="Not Found") from exc
            if candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(dist_root / "index.html")

    return app


def main() -> None:
    settings = get_settings()
    from desktop.configuration import model_environment
    import os
    saved_model = model_environment(settings.data_dir)
    if saved_model:
        os.environ.update(saved_model)
        settings = get_settings()
    app = create_app()
    gateway_warmup: asyncio.Task | None = None

    async def warm_gateway() -> None:
        from shared.llm_gateway import warm_up_gateway

        try:
            await warm_up_gateway()
        except Exception as exc:
            logger.warning("LLM gateway warm-up failed: %s", type(exc).__name__)

    @app.on_event("startup")
    async def _start_gateway_warmup() -> None:
        nonlocal gateway_warmup
        gateway_warmup = asyncio.create_task(warm_gateway(), name="llm-gateway-warmup")

    @app.on_event("shutdown")
    async def _stop_gateway_warmup() -> None:
        if gateway_warmup is not None:
            gateway_warmup.cancel()
            await asyncio.gather(gateway_warmup, return_exceptions=True)

    ssl_certfile = settings.api_ssl_certfile or None
    ssl_keyfile = settings.api_ssl_keyfile or None
    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise SystemExit(
            "CLICKCLICK_API_SSL_CERTFILE and CLICKCLICK_API_SSL_KEYFILE "
            "must be set together (or both left empty)."
        )
    if ssl_certfile and ssl_keyfile:
        from control_api.devcert import ensure_dev_cert
        from control_api.tls_mux import serve_tls_with_http_redirect

        try:
            ensure_dev_cert(ssl_certfile, ssl_keyfile)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"failed to prepare console TLS cert: {exc}") from exc
        # Single public port: TLS is served, plain http:// gets a 308 to
        # https:// so typed URLs like `192.168.x.x:8080` just work.
        serve_tls_with_http_redirect(
            app,
            host=settings.api_host,
            port=settings.api_port,
            ssl_certfile=ssl_certfile,
            ssl_keyfile=ssl_keyfile,
            log_level="info",
        )
        return
    uvicorn.run(app, host=settings.api_host, port=settings.api_port, log_level="info")


if __name__ == "__main__":
    main()
