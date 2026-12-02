"""`DeviceDriver` remote HTTP RPC adapter.

This module implements the `DeviceDriver` Protocol over an HTTP JSON-RPC
boundary. It is the transport-specific adapter used when a remote driver URL
is configured (e.g. a lab in another city controlling phones/PCs). In-process
deployments do not use this client — they hold an `AndroidDriver` (or
`FixtureDriver`) directly. See `driver/factory.get_driver()` for selection.

Multi-device: construct one ``DriverClient`` per ADB serial (``serial=...``);
every RPC includes that serial so the remote hub routes to the right phone.
"""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

import httpx

from driver.observation_deadline import ObservationDeadline, ObservationStageError
from shared.protocol import AppBuild
from shared.schemas import Action, ActionResult, CanonicalUI


class DriverClient:
    """Remote HTTP adapter implementing the `DeviceDriver` Protocol.

    Speaks only to a Driver `/rpc` endpoint; never touches ADB directly.
    """

    def __init__(
        self,
        base_url: str,
        timeout: float = 60.0,
        *,
        serial: str | None = None,
        desktop_id: str | None = None,
        transport: "httpx.AsyncBaseTransport | None" = None,
    ) -> None:
        if not base_url:
            raise ValueError("DriverClient requires a non-empty base_url")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.serial = serial
        self._desktop_id = desktop_id
        self._desktop_task_id: str | None = None
        self._transport = transport

    @property
    def rebind_task_session_on_recovery(self) -> bool:
        # Existing hubs identify session-based iPhone bindings by their serial.
        return (self.serial or "").startswith("ios:")

    @property
    def screen_detail_available(self) -> bool:
        from driver.desktop_target import is_cua_binding, is_desktop_binding

        return bool(self.serial and is_desktop_binding(self.serial) and not is_cua_binding(self.serial))

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        payload = dict(params or {})
        if self.serial:
            payload.setdefault("serial", self.serial)
        if self._desktop_id:
            payload["desktop_id"] = self._desktop_id
            if self._desktop_task_id is not None:
                payload.setdefault("task_id", self._desktop_task_id)
        # The Driver URL names the device-control plane explicitly. Inheriting
        # unrelated HTTP(S)/SOCKS proxy variables can prevent even localhost
        # RPCs from being constructed and must not change device routing.
        async with httpx.AsyncClient(
            timeout=self.timeout,
            transport=self._transport,
            trust_env=False,
        ) as client:
            r = await client.post(
                f"{self.base_url}/rpc",
                json={"method": method, "params": payload, "id": "1"},
            )
            r.raise_for_status()
            body = r.json()
        if body.get("error"):
            raise RuntimeError(str(body["error"]))
        return body.get("result")

    async def list_devices(self) -> list[dict[str, Any]]:
        """Return online devices from the remote driver hub."""
        # Unbound client (no serial) for inventory.
        result = await self._rpc("list_devices")
        if isinstance(result, dict):
            devices = result.get("devices")
            if isinstance(devices, list):
                return devices
        return []

    async def get_ui_state(self) -> CanonicalUI:
        """Fetch CanonicalUI via Driver RPC."""
        result = await self._rpc("get_ui_state")
        return CanonicalUI.model_validate(result)

    async def screenshot(self) -> bytes:
        """Fetch screenshot PNG bytes via Driver RPC."""
        result = await self._rpc("screenshot")
        return base64.b64decode(result["png_base64"])

    async def get_frame(self) -> tuple[dict[str, Any], bytes]:
        """Fetch aligned raw tree dict + screenshot PNG bytes in one RPC."""
        result = await self._rpc("get_frame")
        shot = base64.b64decode(result["png_base64"])
        tree = result["tree"]
        if not isinstance(tree, dict):
            raise RuntimeError("get_frame returned non-dict tree")
        return tree, shot

    async def capture_deadline_frame(
        self, deadline: ObservationDeadline
    ) -> tuple[dict[str, Any], bytes, dict[str, Any]]:
        return await self._capture_frame_rpc(deadline)

    async def capture_native_frame(
        self, deadline: ObservationDeadline
    ) -> tuple[dict[str, Any], bytes, dict[str, Any]]:
        return await self._capture_frame_rpc(deadline, native_detail=True)

    async def _capture_frame_rpc(
        self, deadline: ObservationDeadline, *, native_detail: bool = False
    ) -> tuple[dict[str, Any], bytes, dict[str, Any]]:
        """Run one remote capture under the caller's remaining budget."""
        request_started_ms = time.monotonic() * 1000 if self._desktop_id else None
        result = await self._rpc("capture_deadline_frame", {
            "mode": deadline.mode,
            "budget_ms": deadline.remaining_ms,
            **({"native_detail": True} if native_detail else {}),
        })
        if not isinstance(result, dict):
            raise RuntimeError("capture_deadline_frame returned invalid result")
        failure = result.get("failure")
        if isinstance(failure, dict):
            attempts = [
                row for row in failure.get("provider_attempts") or []
                if isinstance(row, dict)
            ]
            for row in attempts:
                deadline.record_attempt(row)
            for edge in failure.get("fallback_edges") or []:
                if isinstance(edge, dict):
                    deadline.fallback_edges.append(dict(edge))
            deadline.cancelled_tasks.extend(
                str(name) for name in failure.get("cancelled_tasks") or []
            )
            raise ObservationStageError(
                str(failure.get("stage") or "remote_capture"),
                str(failure.get("reason") or "remote_capture_failed"),
                elapsed_ms=float(failure.get("elapsed_ms") or 0.0),
                budget_ms=float(failure.get("budget_ms") or 0.0),
                timed_out=bool(failure.get("timed_out")),
                fallback_edges=list(deadline.fallback_edges),
                provider_attempts=list(deadline.provider_attempts),
                cancelled_tasks=list(deadline.cancelled_tasks),
            )
        tree = result.get("tree")
        metadata = result.get("metadata")
        encoded = result.get("png_base64")
        if not isinstance(tree, dict) or not isinstance(metadata, dict):
            raise RuntimeError("capture_deadline_frame returned malformed package")
        if native_detail and metadata.get("native_detail") is not True:
            raise ObservationStageError("remote_capture", "native_detail_unavailable")
        if not isinstance(encoded, str):
            raise RuntimeError("capture_deadline_frame returned missing pixels")
        if request_started_ms is not None:
            if metadata.get("host_capture_in_request") is not True:
                raise ObservationStageError("remote_capture", "desktop_host_capture_freshness_unverified")
            # Remote monotonic clocks are incomparable. The server proved capture
            # happened inside its request. The client start is a conservative bound.
            metadata = {**metadata, "pixel_monotonic_ms": request_started_ms}
        for row in metadata.get("provider_attempts") or []:
            if isinstance(row, dict):
                deadline.record_attempt(row)
        for edge in metadata.get("fallback_edges") or []:
            if isinstance(edge, dict):
                deadline.fallback_edges.append(dict(edge))
        deadline.cancelled_tasks.extend(
            str(name) for name in metadata.get("cancelled_capture_tasks") or []
        )
        return tree, base64.b64decode(encoded), metadata

    async def act(self, action: Action) -> ActionResult:
        """Execute an action via Driver RPC."""
        try:
            result = await self._rpc("act", {"action": action.model_dump()})
        except (httpx.TransportError, TimeoutError):
            if not self._desktop_id:
                raise
            return ActionResult(
                success=False, message="desktop_remote_delivery_unknown",
                detail={"dispatch_unknown": True, "execution_result": "unknown"},
            )
        return ActionResult.model_validate(result)

    async def recovery_capabilities(self):
        return await self._rpc("recovery_capabilities")

    async def act_durable(self, envelope):
        return ActionResult.model_validate(await self._rpc("act_durable", envelope))

    async def get_operation(self, operation_id):
        return await self._rpc("get_operation", {"operation_id":operation_id})

    async def fence_device(self, device_key, device_fence, task_id, epoch, *, timeout=5):
        return await self._rpc("fence_device", {"device_key":device_key,"device_fence":device_fence,
                                               "task_id":task_id,"epoch":epoch,"timeout":timeout})

    async def close_execution(self, device_key, task_id, epoch):
        return await self._rpc("close_execution", {"device_key":device_key,"task_id":task_id,"epoch":epoch})

    async def wake_and_unlock(self) -> None:
        """Wake + unlock the device via Driver RPC (best-effort, never raises)."""
        try:
            await self._rpc("wake_and_unlock")
        except Exception:  # noqa: BLE001
            # Best-effort: a remote wake failure must not abort the task.
            return

    async def begin_task_session(
        self, task_id: str, *, owner: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"task_id": task_id}
        if owner is not None:
            params["owner"] = owner
        result = await self._rpc("begin_task_session", params)
        if self._desktop_id and isinstance(result, dict) and result.get("status") == "ready":
            self._desktop_task_id = task_id
        return result if isinstance(result, dict) else {
            "status": "failed", "reason": "invalid driver response",
        }

    async def end_task_session(
        self, task_id: str = "", *, owner: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"task_id": task_id}
        if owner is not None:
            params["owner"] = owner
        try:
            result = await self._rpc("end_task_session", params)
            if self._desktop_id and self._desktop_task_id == task_id:
                self._desktop_task_id = None
            return result if isinstance(result, dict) else {"status": "invalid_response"}
        except Exception as exc:  # noqa: BLE001
            return {"status": "release_deferred_to_ttl", "reason": str(exc)[:200]}

    async def current_activity(self) -> str:
        """Return the foreground activity component via Driver RPC."""
        try:
            result = await self._rpc("current_activity")
            return str(result.get("activity", "")) if isinstance(result, dict) else ""
        except Exception:  # noqa: BLE001
            return ""

    async def current_foreground_identity(
        self, *, timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Return exact resumed-App facts via Driver RPC."""
        try:
            params = ({"timeout_s": max(0.05, timeout_s)}
                      if timeout_s is not None else None)
            result = await self._rpc("current_foreground_identity", params)
            return result if isinstance(result, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    async def get_input_diagnostics(self, *, timeout_s: float = 0.35) -> dict[str, Any]:
        result = await self._rpc("get_input_diagnostics", {"timeout_s": timeout_s})
        return result if isinstance(result, dict) else {}

    async def search_installed_apps(self, query: str, *, limit: int = 12) -> list[dict[str, str]]:
        result = await self._rpc("search_installed_apps", {"query": query, "limit": limit})
        candidates = result.get("candidates") if isinstance(result, dict) else None
        return candidates if isinstance(candidates, list) else []

    async def resolve_installed_app(self, app: str) -> dict[str, Any]:
        result = await self._rpc("resolve_installed_app", {"app": app})
        return result if isinstance(result, dict) else {}

    async def skill_profile_ids(self) -> list[str]:
        result = await self._rpc("skill_profile_ids", {})
        return result.get("profiles", []) if isinstance(result, dict) else []

    async def validate_installed_app(self, package: str) -> bool:
        result = await self._rpc("validate_installed_app", {"package": package})
        return bool(result.get("installed")) if isinstance(result, dict) else False

    async def read_app_build(self, package: str) -> AppBuild | None:
        """Read a build over the optional Driver RPC supported by newer Android drivers."""
        try:
            async with asyncio.timeout(3.0):
                result = await self._rpc("read_app_build", {"package": package})
        except (RuntimeError, ValueError, TimeoutError, httpx.HTTPError):
            return None
        if not isinstance(result, dict) or result.get("package") != package:
            return None
        code = result.get("version_code")
        name = result.get("version_name")
        if not isinstance(code, str) or not code.isascii() or not code.isdecimal():
            return None
        return {
            "package": package,
            "version_code": code.lstrip("0") or "0",
            "version_name": name if isinstance(name, str) and name else None,
        }

    async def record_installed_app_selection(self, display_name: str, package: str) -> bool:
        result = await self._rpc("record_installed_app_selection", {
            "display_name": display_name, "package": package,
        })
        return bool(result.get("recorded")) if isinstance(result, dict) else False

    async def health(self) -> dict[str, Any]:
        """Proxy driver health (per-serial when ``self.serial`` is set)."""
        return await self._rpc("health")

    async def initialize_environment(self) -> dict[str, Any]:
        result = await self._rpc("initialize_environment")
        return result if isinstance(result, dict) else {"status": "failed"}

    async def reconcile_environment(self) -> dict[str, Any]:
        result = await self._rpc("reconcile_environment")
        return result if isinstance(result, dict) else {"status": "failed"}

    async def readiness(self) -> dict[str, Any]:
        result = await self._rpc("readiness")
        return result if isinstance(result, dict) else {"status": "degraded"}
