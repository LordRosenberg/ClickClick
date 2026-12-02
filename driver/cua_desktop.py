"""Opt-in Cua window route using ClickClick's desktop lease and action contract."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass
from io import BytesIO
import json
import math
import os
import re
from pathlib import Path
import time
from typing import TYPE_CHECKING
from uuid import uuid4

from PIL import Image
import psutil

from driver.desktop_target import desktop_host_platform, desktop_input_lock_path
from driver.native_desktop import DesktopDispatchError, DesktopDriver, DesktopWindow
from driver.observation_deadline import ObservationStageError

if TYPE_CHECKING:
    from driver.windows_background_edit import EditSelection, WindowsBackgroundEdit


@dataclass(frozen=True)
class ToolReply:
    data: dict | list
    screenshot: bytes | None = None
    error: bool = False


class CuaTools:
    """Keep a single MCP transport owner, and never replay an interrupted call."""

    def __init__(self, executable: Path):
        self.executable = executable
        self._worker: asyncio.Task | None = None
        self._requests: asyncio.Queue | None = None

    @property
    def generation(self):
        return self._worker if self._worker is not None and not self._worker.done() else None

    async def call(self, name: str, arguments: dict) -> ToolReply:
        if self._worker is None or self._worker.done():
            self._requests = asyncio.Queue()
            self._worker = asyncio.create_task(self._run(self._requests), name="clickclick-cua-mcp")
        result = asyncio.get_running_loop().create_future()
        self._requests.put_nowait((name, arguments, result))
        try:
            async with asyncio.timeout(4.0):
                return await result
        except (TimeoutError, asyncio.CancelledError):
            await self.close()
            raise

    async def _run(self, requests: asyncio.Queue) -> None:
        current = None
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            # The SDK forwards a small environment allowlist. Preserve the
            # launching desktop's display and D-Bus identity on Linux.
            desktop_variables = (
                "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
                "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "DBUS_SESSION_BUS_ADDRESS",
            )
            env = {name: os.environ[name] for name in desktop_variables if name in os.environ}
            params = StdioServerParameters(command=str(self.executable), args=["mcp"], env=env)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    while True:
                        name, arguments, current = await requests.get()
                        if current.cancelled():
                            continue
                        response = await session.call_tool(name, arguments)
                        payload = response.structuredContent
                        image = None
                        for part in response.content:
                            if part.type == "image" and part.mimeType == "image/png":
                                image = base64.b64decode(part.data, validate=True)
                            if part.type == "text" and payload is None:
                                with suppress(ValueError):
                                    payload = json.loads(part.text)
                        if not current.done():
                            current.set_result(ToolReply(
                                payload if isinstance(payload, (dict, list)) else {},
                                image, response.isError,
                            ))
        except asyncio.CancelledError:
            raise
        except Exception:
            # A connection failure does not say whether a mutating call ran.
            pass
        finally:
            if current is not None and not current.done():
                current.set_exception(RuntimeError("cua_transport_closed"))
            while not requests.empty():
                _, _, pending = requests.get_nowait()
                if not pending.done():
                    pending.set_exception(RuntimeError("cua_transport_closed"))

    async def close(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


@dataclass(frozen=True)
class _Snapshot:
    window: DesktopWindow
    capture_id: str
    snapshot_id: str
    revision: int | None
    geometry: tuple[int, int]
    generation: object
    edit_regions: tuple[dict, ...] = ()


@dataclass(frozen=True)
class _WindowsEditTarget:
    window: DesktopWindow
    generation: object
    selection: EditSelection


def _application_identity(platform: str, name: str) -> str:
    identity = name.strip().casefold()
    return identity.removesuffix(".exe") if platform == "windows" else identity


def _window_id(value) -> int | None:
    if type(value) is int and 0 < value <= 2**64 - 1:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return _window_id(int(value))
    return None


def _window_arg(value: str) -> int | str:
    return value if int(value) > 2**53 - 1 else int(value)


def _window_bounds(bounds) -> tuple[float, float, float, float] | None:
    if not isinstance(bounds, dict):
        return None
    values = [
        bounds.get("x"), bounds.get("y"),
        bounds.get("width", bounds.get("w")), bounds.get("height", bounds.get("h")),
    ]
    if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
        return None
    x, y, width, height = values
    return (x, y, x + width, y + height) if width > 0 and height > 0 else None


class CuaDesktopBackend:
    input_keys = ()
    input_text = {
        "mode": "window_focused_field", "unicode": True, "multiline": False,
        "tabs": False, "max_length": 4000, "length_unit": "unicode_code_points",
    }

    def __init__(self, platform: str, tools: CuaTools, app: str, title: str):
        self.platform, self.tools = platform, tools
        self.app, self.title = app, title
        self.session = "clickclick-" + uuid4().hex
        self.snapshot: _Snapshot | None = None
        self.bound_target = None
        self._edit_driver: WindowsBackgroundEdit | None = None
        self.edit_target: _WindowsEditTarget | None = None
        self._edit_target_required = False

    async def readiness(self) -> dict:
        return {"status": "ready"} if await self.foreground() else {
            "status": "degraded", "reason": "cua_window_unavailable",
        }

    async def foreground(self) -> DesktopWindow | None:
        # The desktop base calls this for its selected surface. A Cua window may be occluded.
        result = await self.tools.call("list_windows", {"app": self.app, "session": self.session})
        if result.error:
            return None
        windows = result.data.get("windows") if isinstance(result.data, dict) else result.data
        if not isinstance(windows, list):
            return None
        matches = []
        for entry in windows:
            if not isinstance(entry, dict) or entry.get("kind") == "window_sharing_indicator":
                continue
            name, title = entry.get("app_name"), entry.get("title")
            if not isinstance(name, str) or not isinstance(title, str):
                continue
            app_id = _application_identity(self.platform, name)
            if app_id != _application_identity(self.platform, self.app):
                continue
            if self.bound_target is None and title != self.title:
                continue
            pid, window_id = entry.get("pid"), _window_id(entry.get("window_id"))
            bounds = _window_bounds(entry.get("bounds"))
            if type(pid) is not int or pid <= 0 or type(window_id) is not int or window_id <= 0 or not bounds:
                continue
            try:
                instance = str(psutil.Process(pid).create_time())
            except psutil.Error:
                continue
            candidate = DesktopWindow(app_id, pid, str(window_id), bounds, title, instance)
            if self.bound_target is None or candidate.target == self.bound_target:
                matches.append(candidate)
        return matches[0] if len(matches) == 1 else None

    async def screenshot(self, window: DesktopWindow) -> bytes:
        reply = await self.tools.call("get_window_state", {
            "pid": window.pid, "window_id": _window_arg(window.window_id), "session": self.session,
            "include_screenshot": True, "include_accessibility_tree": False, "display_only": True,
        })
        data = reply.data
        if (
            reply.error or not reply.screenshot or not isinstance(data, dict)
            or data.get("pid") != window.pid or _window_id(data.get("window_id")) != int(window.window_id)
            or data.get("screenshot_frame_valid") is False
        ):
            raise ValueError("cua_preview_unavailable")
        return reply.screenshot

    async def snapshot_window(self, window: DesktopWindow) -> tuple[dict, bytes, float]:
        self.snapshot = None
        started = time.monotonic()
        response = await self.tools.call("get_window_state", {
            "pid": window.pid, "window_id": _window_arg(window.window_id), "session": self.session,
            "tree_format": "elements", "include_screenshot": True, "include_accessibility_tree": True,
            "display_only": False, "timeout_ms": 1000,
        })
        data = response.data
        if response.error or not isinstance(data, dict) or not response.screenshot:
            raise ValueError("cua_window_capture_unavailable")
        snapshot_id, capture_id = data.get("snapshot_id"), data.get("capture_id")
        snapshot_id = snapshot_id if isinstance(snapshot_id, str) else ""
        capture_id = capture_id if isinstance(capture_id, str) else ""
        if (
            data.get("pid") != window.pid
            or _window_id(data.get("window_id")) != int(window.window_id)
            or data.get("coordinate_frame", "window") != "window"
            or (data.get("coordinate_frame") is None and data.get("screenshot_frame_valid") is not True)
            or data.get("screenshot_frame_valid") is False
        ):
            raise ValueError("cua_window_capture_mismatch")
        with Image.open(BytesIO(response.screenshot), formats=("PNG",)) as image:
            size = image.size
            image.verify()
        if size != (data.get("screenshot_width"), data.get("screenshot_height")):
            raise ValueError("cua_screenshot_geometry_mismatch")
        revision = data.get("ui_tree_revision")
        if self.tools.generation is None:
            raise ValueError("cua_capture_session_closed")
        rows = data.get("elements")
        edit_regions = ()
        if self.platform == "windows" and isinstance(rows, list):
            edit_regions = tuple(
                row for row in rows if isinstance(row, dict) and (
                    str(row.get("role", "")).casefold() == "edit" or row.get("is_password") is True
                )
            )
        self.snapshot = _Snapshot(
            window, capture_id, snapshot_id, revision if type(revision) is int else None, size, self.tools.generation,
            edit_regions,
        )
        # The request start bounds a freshly requested capture, without claiming the reply arrival as its time.
        return data, response.screenshot, started

    def clear_edit_target(self) -> None:
        self.edit_target = None
        self._edit_target_required = False

    def _background_edit(self) -> WindowsBackgroundEdit:
        if self._edit_driver is None:
            from driver.windows_background_edit import WindowsBackgroundEdit

            self._edit_driver = WindowsBackgroundEdit()
        return self._edit_driver

    async def _select_windows_edit(self, snapshot: _Snapshot, x: float, y: float) -> bool:
        self.clear_edit_target()
        hits = []
        for row in snapshot.edit_regions:
            frame = _window_bounds(row.get("screenshot_frame"))
            if frame is not None and frame[0] <= x < frame[2] and frame[1] <= y < frame[3]:
                hits.append((row, frame))
        if not hits:
            return False
        self._edit_target_required = True
        row, (left, top, right, bottom) = hits[0]
        screen = _window_bounds(row.get("frame"))
        if len(hits) != 1 or screen is None or row.get("is_password") is True:
            raise DesktopDispatchError("windows_background_editable_focus_unavailable")
        sx, sy, sr, sb = screen
        point = (int(sx + (x - left) * (sr - sx) / (right - left)),
                 int(sy + (y - top) * (sb - sy) / (bottom - top)))
        selection = await asyncio.to_thread(self._background_edit().select, snapshot.window, *point)
        self.edit_target = _WindowsEditTarget(snapshot.window, snapshot.generation, selection)
        return True

    async def perform(self, window: DesktopWindow, action) -> None:
        snapshot, self.snapshot = self.snapshot, None
        if (
            snapshot is None or not snapshot.capture_id
            or window != snapshot.window or snapshot.generation is not self.tools.generation
        ):
            raise DesktopDispatchError("cua_current_capture_required")
        args = {
            "target": {"kind": "window", "pid": window.pid, "window_id": _window_arg(window.window_id)},
            "delivery_mode": "background", "session": self.session,
        }
        if snapshot.revision is not None:
            args["ui_tree_revision"] = snapshot.revision
        if action.type == "tap_xy":
            if self.platform == "windows" and await self._select_windows_edit(snapshot, action.x, action.y):
                return
            name = "click"
            args.update(x=action.x, y=action.y, capture_id=snapshot.capture_id)
        elif action.type == "type":
            if self._edit_target_required:
                edit, self.edit_target = self.edit_target, None
                if edit is None or window != edit.window or edit.generation is not snapshot.generation:
                    raise DesktopDispatchError("windows_background_input_context_changed")
                selection = await asyncio.to_thread(self._background_edit().insert, window, edit.selection, action.text)
                self.edit_target = _WindowsEditTarget(window, snapshot.generation, selection)
                return
            name = "type_text"
            args["text"] = action.text
        else:
            raise DesktopDispatchError("cua_action_unsupported")
        try:
            response = await self.tools.call(name, args)
        except (OSError, RuntimeError, TimeoutError) as exc:
            raise DesktopDispatchError("cua_delivery_unknown", uncertain=True) from exc
        effect = response.data.get("effect") if isinstance(response.data, dict) else None
        if effect == "refused" or (
            isinstance(response.data, dict) and response.data.get("execution_state") == "not_dispatched"
        ):
            code = response.data.get("code")
            if code in {"stale_revision", "stale_capture", "stale_element_token"}:
                raise DesktopDispatchError("desktop_input_context_changed")
            safe_code = code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,80}", code) else "unspecified"
            raise DesktopDispatchError(f"cua_background_action_refused:{safe_code}")
        if response.error or effect not in {"confirmed", "unverifiable", "partial", "suspected_noop"}:
            raise DesktopDispatchError("cua_delivery_unknown", uncertain=True)
        if effect != "confirmed":
            raise DesktopDispatchError(f"cua_effect_{effect}", uncertain=True, input_settled=True)


def _elements(data: dict, size: tuple[int, int]) -> list[dict]:
    # The provider's screenshot_frame accounts for DPI, window offsets and downscaling.
    # Nodes without coordinates in the delivered image cannot ground clicks.
    elements = data.get("elements")
    if not isinstance(elements, list):
        return []
    width, height = size
    roots, by_index, private_indices = [], {}, set()
    for element in elements[:2000]:
        if not isinstance(element, dict):
            continue
        index = element.get("element_index")
        if type(index) is not int or index in by_index:
            continue
        role = str(element.get("role") or "element")
        parent_index = element.get("parent_index")
        parent_index = parent_index if type(parent_index) is int else None
        private = parent_index in private_indices or element.get("is_password") is True or any(
            word in role.casefold() for word in ("password", "secure")
        )
        if private:
            private_indices.add(index)
        frame = _window_bounds(element.get("screenshot_frame"))
        if not frame:
            continue
        bounds = [round(max(0, min(limit, value))) for value, limit in zip(frame, (width, height, width, height))]
        if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            continue
        parent = by_index.get(parent_index)
        node = {
            "class": role, "text": "" if private else str(element.get("label") or "")[:1024],
            "bounds": bounds, "clickable": bool(element.get("actions")), "password": private,
            "children": [],
        }
        (parent["children"] if parent else roots).append(node)
        by_index[index] = node
    return roots


class CuaDesktopDriver(DesktopDriver):
    @property
    def capabilities(self) -> dict:
        return {
            **super().capabilities, "actions": ["tap", "tap_xy", "type", "sleep"],
            "desktop_scope": "window", "foreground_window_only": False, "foreground_app_verified": False,
        }

    @property
    def screen_detail_available(self) -> bool:
        return False

    async def _observed_application(self, surface):
        return None

    async def current_foreground_identity(self, *, timeout_s=None) -> dict:
        async with asyncio.timeout(timeout_s):
            window = await self._require_foreground()
        return {
            "package": window.app_id, "activity": window.title,
            "component": f"{window.pid}:{window.window_id}:{window.process_instance}",
            "sources": ["cua_bound_window"], "conflict": False,
        }

    async def _capture(self, deadline, *, native_resolution=False):
        from driver.native_desktop import _Frame

        window = await self._require_foreground()
        data, image, started = await self.backend.snapshot_window(window)
        snapshot = self.backend.snapshot
        if window != await self._require_foreground() or snapshot.generation is not self.backend.tools.generation:
            self.backend.snapshot = None
            raise ObservationStageError("pixel_capture", "cua_window_changed_during_capture")
        size = snapshot.geometry
        nodes = _elements(data, size)
        self._frame = _Frame(window, size, started)
        self._last_ui = None
        facts = {
            "platform": self.backend.platform, "provider": "cua_window",
            "pixel_provider": "driver_get_frame", "pixel_monotonic_ms": started * 1000,
            "frame_geometry": list(size), "generation": self._generation,
            "sequence_source": self._stream_identity(window), "pixels_capture_complete": True,
            "complete": bool(nodes) and not data.get("truncated") and data.get("elements_complete") is not False,
            "coordinate_compatible": True, "coordinate_input_compatible": bool(snapshot.capture_id),
            "reasons": [] if nodes else ["desktop_accessibility_unavailable"], "capabilities": self.capabilities,
            "cua_snapshot_id": snapshot.snapshot_id,
        }
        tree = {"class": "desktop_window", "package": window.app_id, "bounds": [0, 0, *size],
                "children": nodes, "_capture": facts}
        return tree, image, facts

    def _prepare_input(self, action, frame):
        from driver.mobile import resolve_xy

        if action.type in {"tap", "tap_xy"}:
            x, y = resolve_xy(action, self._last_ui)
            if x is None or y is None or not (0 <= x < frame.size[0] and 0 <= y < frame.size[1]):
                raise ValueError("desktop_coordinate_action_unsupported")
            return action.model_copy(update={"type": "tap_xy", "x": x, "y": y})
        return action

    async def begin_task_session(self, task_id, *, assert_owner=None):
        result = await super().begin_task_session(task_id, assert_owner=assert_owner)
        if result["status"] == "ready":
            self.backend.bound_target = self._target
        return result

    def _clear_lease(self):
        self.backend.bound_target = None
        self.backend.snapshot = None
        self.backend.clear_edit_target()
        self.backend.session = "clickclick-" + uuid4().hex
        super()._clear_lease()

    async def close(self) -> None:
        await self.backend.tools.close()

    async def end_task_session(self, task_id="", *, assert_owner=None):
        result = await super().end_task_session(task_id, assert_owner=assert_owner)
        if result["status"] == "released":
            await self.close()
        return result


def build_cua_driver(settings) -> CuaDesktopDriver:
    executable = Path(settings.desktop_cua_path)
    if not executable.is_absolute() or not executable.is_file():
        raise ValueError("Cua Driver executable must be an existing absolute path")
    platform = desktop_host_platform()
    backend = CuaDesktopBackend(platform, CuaTools(executable), settings.desktop_cua_app.strip(), settings.desktop_cua_title.strip())
    driver = CuaDesktopDriver(
        backend, target_app=_application_identity(platform, settings.desktop_cua_app),
        target_title=settings.desktop_cua_title,
        focus_timeout_s=settings.desktop_focus_wait_s,
        binding_dir=settings.data_dir / "desktop-cua-bindings",
        resource_lock_path=desktop_input_lock_path(settings),
    )
    driver.serial += ":cua"
    return driver
