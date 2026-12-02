"""HTTP JSON-RPC surface for the Driver process (consumed by Agent).

Supports either a single ``DeviceDriver`` (tests / legacy) or a local
``DriverPool`` hub so one driver URL can serve many ADB serials.

Task observations and actions are served through /rpc.
"""

from __future__ import annotations

import asyncio
import base64
import math
import time
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from driver.observation_deadline import (
    CURRENT_DEADLINE_MS,
    ObservationDeadline,
    ObservationStageError,
)
from driver.desktop_target import is_desktop_binding
from driver.pool import parse_device_key
from driver.scrcpy_stream import REGISTRY as OBSERVATION_STREAMS
from shared.protocol import RPC_METHODS, UnsupportedPlatformError
from shared.schemas import Action

class RpcBody(BaseModel):
    method: str
    params: dict[str, Any] = Field(default_factory=dict)
    id: str | int | None = None


def create_driver_app(
    driver: Any = None,
    *,
    pool: Any | None = None,
) -> FastAPI:
    """Build a FastAPI app exposing /health and /rpc.

    Pass either ``driver`` (single session) or ``pool`` (per-serial hub).
    """
    if driver is None and pool is None:
        raise ValueError("create_driver_app requires driver= or pool=")

    app = FastAPI(title="ClickClick Driver", version="0.1.0")
    execution_journal = None

    def journal():
        nonlocal execution_journal
        if execution_journal is None:
            from driver.execution_journal import ExecutionJournal
            from shared.config import get_settings
            settings = getattr(pool, "_settings", None) or get_settings()
            execution_journal = ExecutionJournal(settings.data_dir / "driver-execution")
        return execution_journal

    def assert_unscoped_ios_session(physical_key: str) -> None:
        guard = journal().conn.execute(
            "SELECT closed FROM guards WHERE device_key=?", (physical_key,),
        ).fetchone()
        if guard is not None and not guard["closed"]:
            raise ValueError("iOS task session requires its durable owner")

    async def call_ios_session(method, params: dict[str, Any], physical_key: str, task_id: str):
        if "owner" not in params:
            return await method(task_id, assert_owner=lambda: assert_unscoped_ios_session(physical_key))

        owner = params["owner"]
        if not isinstance(owner, dict):
            raise ValueError("invalid iOS session owner")
        device_key = owner.get("device_key")
        epoch = owner.get("epoch")
        fence = owner.get("device_fence")
        if (
            params.get("serial") != physical_key
            or not isinstance(device_key, str)
            or parse_device_key(device_key)[1] != physical_key
            or not task_id
            or owner.get("task_id") != task_id
            or type(epoch) is not int or epoch <= 0
            or type(fence) is not int or fence <= 0
        ):
            raise ValueError("iOS session owner does not match the routed task and device")
        envelope = {"device_key": physical_key, "task_id": task_id, "epoch": epoch, "device_fence": fence}
        return await method(task_id, assert_owner=lambda: journal().check(envelope))

    async def _inventory() -> list[dict[str, Any]]:
        if pool is not None:
            return await pool.inventory()
        # Single-driver compat: synthesize one inventory row from health.
        try:
            h = await driver.health()
        except Exception as exc:  # noqa: BLE001
            return []
        serial = h.get("serial") if isinstance(h, dict) else None
        if not isinstance(serial, str) or not serial:
            serial = "default"
        return [
            {
                "serial": serial,
                "state": "device",
                "model": str(h.get("model", "")) if isinstance(h, dict) else "",
                "market_name": str(h.get("market_name", "")) if isinstance(h, dict) else "",
            }
        ]

    async def _resolve(params: dict[str, Any]) -> Any:
        if pool is None:
            return driver
        serial = params.get("serial")
        if isinstance(serial, str):
            serial = serial.strip() or None
        else:
            serial = None
        if not serial:
            inv = await pool.inventory()
            if len(inv) == 1:
                serial = inv[0]["serial"]
            else:
                raise ValueError(
                    "params.serial is required when multiple devices are online"
                )
        if is_desktop_binding(serial):
            settings = pool._settings
            if not settings.desktop_export_enabled or not settings.desktop_device_id or (
                params.get("desktop_id") != settings.desktop_device_id
            ):
                raise ValueError("Desktop target does not match this enrolled driver host")
        return pool.get(serial)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        devices = await _inventory()
        return {
            "ok": bool(devices),
            "device_count": len(devices),
            "devices": devices,
            "mode": getattr(pool, "mode", "single") if pool is not None else "single",
        }

    @app.post("/rpc")
    async def rpc(body: RpcBody) -> dict[str, Any]:
        if body.method not in RPC_METHODS:
            return {"id": body.id, "error": f"unknown method {body.method}"}
        try:
            if body.method == "list_devices":
                result = {"devices": await _inventory()}
                return {"id": body.id, "result": result}

            if body.method == "health":
                # Aggregate when no serial; per-device when serial provided.
                serial = body.params.get("serial")
                if pool is not None and not serial:
                    devices = await _inventory()
                    result = {
                        "ok": bool(devices),
                        "device_count": len(devices),
                        "devices": devices,
                        "mode": pool.mode,
                    }
                else:
                    drv = await _resolve(body.params)
                    result = await drv.health()
                return {"id": body.id, "result": result}

            drv = await _resolve(body.params)
            routed_serial = getattr(drv, "serial", None)
            ios_binding = isinstance(routed_serial, str) and routed_serial.startswith("ios:")
            physical_key = str(body.params.get("serial") or getattr(drv, "serial", "default"))
            if ios_binding:
                if body.params.get("serial") not in (None, "", routed_serial):
                    raise ValueError("RPC serial does not match the routed iPhone")
                physical_key = routed_serial
            if pool is not None and is_desktop_binding(routed_serial):
                if body.method in {"fence_device", "close_execution", "get_operation", "act_durable"}:
                    raise ValueError("Remote desktop durable recovery is unavailable")
                if body.method in {
                    "get_ui_state", "screenshot", "get_frame", "capture_deadline_frame", "act",
                    "current_activity", "current_foreground_identity", "end_task_session",
                } and not drv.owns_task_session(str(body.params.get("task_id") or "")):
                    raise ValueError("Desktop RPC requires the current task session")
            if body.method == "recovery_capabilities":
                result = {"protocol_version":1,"deduplication":True,"fencing":True,"result_query":True}
                if ios_binding:
                    result["ios_session_fencing"] = True
                if pool is not None and is_desktop_binding(routed_serial):
                    result.update(deduplication=False, fencing=False, result_query=False)
            elif body.method == "fence_device":
                result = await journal().fence(physical_key,int(body.params["device_fence"]),
                    body.params["task_id"],int(body.params["epoch"]),timeout=min(5,float(body.params.get("timeout",5))))
            elif body.method == "get_operation":
                result = journal().get(body.params["operation_id"])
            elif body.method == "close_execution":
                journal().close_task(physical_key,body.params["task_id"],int(body.params["epoch"]))
                result = {"closed":True}
            elif body.method == "act_durable":
                envelope = {**body.params,"device_key":physical_key}
                action = Action.model_validate(envelope["action"])
                response = await journal().act(envelope,lambda:drv.act(action))
                response.detail["driver_generation"]=journal().get(envelope["operation_id"])["generation"]
                result = response.model_dump(mode="json")
            elif body.method == "get_ui_state":
                ui = await drv.get_ui_state()
                result = ui.model_dump()
            elif body.method == "screenshot":
                data = await drv.screenshot()
                result = {"png_base64": base64.b64encode(data).decode("ascii")}
            elif body.method == "get_frame":
                tree, shot = await drv.get_frame()
                result = {
                    "tree": tree,
                    "png_base64": base64.b64encode(shot).decode("ascii"),
                }
            elif body.method == "capture_deadline_frame":
                requested_budget_ms = float(body.params.get("budget_ms") or 1.0)
                if not math.isfinite(requested_budget_ms):
                    requested_budget_ms = 1.0
                server_budget_ms = min(
                    float(CURRENT_DEADLINE_MS),
                    max(1.0, requested_budget_ms),
                )
                deadline = ObservationDeadline(
                    str(body.params.get("mode") or "current"),
                    server_budget_ms,
                )
                native_detail = body.params.get("native_detail") is True
                capture = getattr(
                    drv, "capture_native_frame" if native_detail else "capture_deadline_frame", None,
                )
                try:
                    async def run_capture():
                        if native_detail and not callable(capture):
                            raise ObservationStageError("remote_capture", "native_detail_unavailable")
                        if callable(capture):
                            tree, shot, metadata = await capture(deadline)
                            return tree, shot, {**metadata, "native_detail": True} if native_detail else metadata
                        tree, shot = await drv.get_frame()
                        return tree, shot, {
                            "provider": "remote_get_frame",
                            "provider_attempts": [],
                            "fallback_edges": [],
                        }

                    started_ms = time.monotonic() * 1000 if is_desktop_binding(routed_serial) else None
                    tree, shot, metadata = await asyncio.wait_for(
                        run_capture(),
                        timeout=max(0.001, deadline.remaining_ms / 1000.0),
                    )
                    if started_ms is not None:
                        pixel_ms = metadata.get("pixel_monotonic_ms")
                        metadata = {
                            **metadata,
                            "host_capture_in_request": type(pixel_ms) in (int, float)
                            and started_ms <= pixel_ms <= time.monotonic() * 1000,
                        }
                    result = {
                        "tree": tree,
                        "png_base64": base64.b64encode(shot).decode("ascii"),
                        "metadata": metadata,
                    }
                except asyncio.TimeoutError:
                    result = {"failure": {
                        "stage": "remote_capture",
                        "reason": "server_deadline_exhausted",
                        "elapsed_ms": deadline.elapsed_ms,
                        "budget_ms": deadline.budget_ms,
                        "timed_out": True,
                        "fallback_edges": list(deadline.fallback_edges),
                        "provider_attempts": list(deadline.provider_attempts),
                        "cancelled_tasks": list(deadline.cancelled_tasks),
                    }}
                except ObservationStageError as exc:
                    result = {"failure": {
                        "stage": exc.stage,
                        "reason": exc.reason,
                        "elapsed_ms": exc.elapsed_ms,
                        "budget_ms": exc.budget_ms,
                        "timed_out": exc.timed_out,
                        "fallback_edges": list(exc.fallback_edges),
                        "provider_attempts": list(exc.provider_attempts),
                        "cancelled_tasks": list(exc.cancelled_tasks),
                    }}
            elif body.method == "act":
                if execution_journal is not None:
                    guard=execution_journal.conn.execute("SELECT closed FROM guards WHERE device_key=?",(physical_key,)).fetchone()
                    if guard is not None and not guard[0]:
                        raise ValueError("durable operation envelope required for this owned device")
                action = Action.model_validate(body.params.get("action") or body.params)
                result = (await drv.act(action)).model_dump()
            elif body.method == "wake_and_unlock":
                await drv.wake_and_unlock()
                result = {"ok": True}
            elif body.method in {"begin_task_session", "end_task_session"}:
                fn = getattr(drv, body.method, None)
                task_id = str(body.params.get("task_id") or "")
                if not ios_binding and "owner" in body.params:
                    raise ValueError("a fenced iOS session requires a routed iPhone")
                if ios_binding and callable(fn):
                    result = await call_ios_session(fn, body.params, physical_key, task_id)
                elif callable(fn):
                    result = await fn(task_id)
                elif body.method == "begin_task_session":
                    result = {"status": "disabled", "reason": "driver_does_not_require_session"}
                else:
                    result = {"status": "not_active"}
            elif body.method == "current_activity":
                result = {"activity": await drv.current_activity()}
            elif body.method == "current_foreground_identity":
                timeout_value = body.params.get("timeout_s")
                timeout_s = None
                if timeout_value is not None:
                    requested_timeout_s = float(timeout_value)
                    if math.isfinite(requested_timeout_s):
                        timeout_s = min(
                            CURRENT_DEADLINE_MS / 1000.0,
                            max(0.05, requested_timeout_s),
                        )
                result = await drv.current_foreground_identity(
                    timeout_s=timeout_s
                )
            elif body.method == "get_input_diagnostics":
                timeout_s = float(body.params.get("timeout_s", 0.35))
                fn = getattr(drv, "get_input_diagnostics", None)
                result = await fn(timeout_s=timeout_s) if callable(fn) else {}
            elif body.method == "search_installed_apps":
                fn = getattr(drv, "search_installed_apps", None)
                candidates = await fn(
                    str(body.params.get("query") or ""),
                    limit=int(body.params.get("limit", 12)),
                ) if callable(fn) else []
                result = {"candidates": candidates}
            elif body.method == "skill_profile_ids":
                fn = getattr(drv, "skill_profile_ids", None)
                result = {"profiles": await fn() if callable(fn) else []}
            elif body.method == "resolve_installed_app":
                fn = getattr(drv, "resolve_installed_app", None)
                result = await fn(str(body.params.get("app") or "")) if callable(fn) else {}
            elif body.method == "validate_installed_app":
                fn = getattr(drv, "validate_installed_app", None)
                installed = await fn(str(body.params.get("package") or "")) if callable(fn) else False
                result = {"installed": bool(installed)}
            elif body.method == "read_app_build":
                read_build = getattr(drv, "read_app_build", None)
                package = body.params.get("package")
                result = await read_build(package) if callable(read_build) and isinstance(package, str) else None
            elif body.method == "record_installed_app_selection":
                fn = getattr(drv, "record_installed_app_selection", None)
                recorded = await fn(
                    str(body.params.get("display_name") or ""),
                    str(body.params.get("package") or ""),
                ) if callable(fn) else False
                result = {"recorded": bool(recorded)}
            elif body.method == "initialize_environment":
                fn = getattr(drv, "initialize_environment", None)
                result = await fn() if callable(fn) else {
                    "status": "failed", "reason": "driver does not support initialization"
                }
            elif body.method == "reconcile_environment":
                fn = getattr(drv, "reconcile_environment", None)
                result = await fn() if callable(fn) else {
                    "status": "disabled", "reason": "automatic reconciliation unsupported"
                }
            elif body.method == "readiness":
                fn = getattr(drv, "readiness", None)
                result = await fn() if callable(fn) else {"status": "degraded"}
            else:  # pragma: no cover
                result = {}
            return {"id": body.id, "result": result}
        except UnsupportedPlatformError as exc:
            return {"id": body.id, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            return {"id": body.id, "error": str(exc)}

    @app.on_event("shutdown")
    async def _shutdown_observation_resources() -> None:
        from driver.accessibility import CHANNEL_REGISTRY

        stop_inventory = getattr(pool, "stop_inventory", None)
        if callable(stop_inventory):
            await stop_inventory()
        await CHANNEL_REGISTRY.shutdown()
        await OBSERVATION_STREAMS.shutdown()

    return app
