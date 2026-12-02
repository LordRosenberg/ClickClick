"""Shared observation and input for authorized desktop windows and displays."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass
from io import BytesIO
import math
import os
from pathlib import Path
import time
from typing import Any, Protocol, TypeAlias

from PIL import Image

from desktop.files import read_json, write_json
from driver.desktop_input import literal_text_valid
from driver.execution_journal import current_input, ensure_input_job
from driver.mobile import resolve_xy
from driver.observation_deadline import CURRENT_DEADLINE_MS, ObservationDeadline, ObservationStageError
from driver.processes import owned_process_args
from perception.filters import DetailedFilter
from perception.normalizer import normalize_a11y_tree
from shared.schemas import Action, ActionResult, CanonicalUI


_ACTIONS = ("tap", "tap_xy", "double_tap", "drag", "scroll", "type", "key", "sleep")
_LEGACY_KEYS = ("enter", "delete")
_UNSUPPORTED = (
    "launch", "home", "back", "skill_authorized_action",
    "drag.hold_before_move", "key.duration_ms", "scroll.duration_ms",
)
_TREE_TIMEOUT_S = 1.5
_INPUT_TIMEOUT_S = 5.0
_INPUT_COMPLETION_GRACE_S = 4.0
_READINESS_TIMEOUT_S = 3.0
_FRAME_MAX_AGE_S = 60.0
_MAX_TREE_NODES = 2_000
_MAX_TREE_DEPTH = 40
_TREE_FLAGS = (
    "visible", "enabled", "focusable", "focused", "selected", "checked",
    "checkable", "scrollable", "editable", "clickable", "password",
)
_TREE_TEXT = ("text", "desc", "contentDescription", "hint", "placeholder", "resource_id")

Bounds: TypeAlias = tuple[float, float, float, float]
Target: TypeAlias = tuple[str, int, str, str]
RawNode: TypeAlias = dict[str, Any]


@dataclass(frozen=True, slots=True)
class DesktopWindow:
    app_id: str
    pid: int
    window_id: str
    bounds: Bounds
    title: str = ""
    process_instance: str = ""
    owner_window_id: str | None = None

    @property
    def target(self) -> Target:
        return self.app_id, self.pid, self.window_id, self.process_instance

    def same_target(self, other: DesktopWindow | None) -> bool:
        return (other is not None and self.target == other.target
                and self.owner_window_id == other.owner_window_id)


@dataclass(frozen=True, slots=True)
class DesktopDisplay:
    """Stable identity of an authorized display across foreground changes."""

    session_id: str
    app_id: str = "desktop-display"
    title: str = "Desktop display"

    def __post_init__(self) -> None:
        if not self.session_id.strip():
            raise ValueError("Desktop display requires a session identity")

    @property
    def target(self) -> Target:
        # Represent a display in the existing capture and binding format.
        return self.app_id, 1, self.session_id, self.session_id

    def surface(self, bounds: Bounds) -> DesktopWindow:
        app_id, pid, window_id, instance = self.target
        return DesktopWindow(app_id, pid, window_id, bounds, self.title, instance)


class DesktopDispatchError(RuntimeError):
    """Native input failure with an explicit unknown-outcome flag."""

    def __init__(self, message: str, *, uncertain: bool = False, input_settled: bool = False):
        super().__init__(message)
        self.uncertain = uncertain
        self.input_settled = input_settled


async def replace_through_worker(
    args: list[str], value: str | None, *, platform: str, cwd: Path | None = None, display: str | None = None,
) -> str | None:
    owned = current_input.get() if value is not None else None
    argv, options = owned_process_args(args, owned)
    if display is not None:
        options["env"] = {**options.get("env", os.environ), "DISPLAY": display}
    journal, envelope = owned if owned is not None else (None, None)
    ordinal = None
    if journal is not None:
        ensure_input_job()
        ordinal = journal.begin_subaction(envelope)
    process = None
    try:
        async with asyncio.timeout(3.0):
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, **options,
            )
            if journal is not None and os.name == "nt":
                journal.register_child(process.pid, envelope)
            output, _ = await process.communicate(value.encode("utf-8") if value is not None else None)
            if process.returncode == 2:
                return "editable_focus_required"
            if not process.returncode and len(output) <= 256:
                status = json.loads(output)
                return status if isinstance(status, str) else None
            return None
    except (OSError, ValueError, TimeoutError) as exc:
        status = "focused_editor_unavailable" if value is None else "replace_outcome_unknown"
        raise DesktopDispatchError(f"{platform}_{status}", uncertain=value is not None and process is not None) from exc
    finally:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            if journal is not None:
                await asyncio.to_thread(journal._reap_children, envelope["device_key"])
            with suppress(TimeoutError, OSError):
                await asyncio.wait_for(process.communicate(), 0.5)
        if journal is not None and process is not None and process.returncode is not None:
            journal.end_subaction(envelope, ordinal, process.returncode)
            if os.name == "nt":
                journal.unregister_child(process.pid)


class DesktopBackend(Protocol):
    platform: str

    async def readiness(self) -> dict[str, Any]: ...

    async def foreground(self) -> DesktopWindow | None: ...

    async def screenshot(self, window: DesktopWindow) -> bytes: ...

    async def accessibility(self, window: DesktopWindow) -> list[RawNode] | None: ...

    async def perform(self, window: DesktopWindow, action: Action) -> None: ...


@dataclass(frozen=True, slots=True)
class _Frame:
    window: DesktopWindow
    size: tuple[int, int]
    captured_at: float
    input_context: str | None = None

    def to_native(self, x: float | None, y: float | None) -> tuple[float, float]:
        width, height = self.size
        if x is None or y is None or not (0 <= x < width and 0 <= y < height):
            raise ValueError("desktop_coordinate_out_of_bounds")
        left, top, right, bottom = self.window.bounds
        return left + x * (right - left) / width, top + y * (bottom - top) / height

    def to_pixels(self, bounds: Any) -> list[int]:
        if not _valid_bounds(bounds):
            return [0, 0, 0, 0]
        left, top, right, bottom = self.window.bounds
        width, height = self.size
        x1, y1, x2, y2 = bounds
        clipped = max(x1, left), max(y1, top), min(x2, right), min(y2, bottom)
        if not _valid_bounds(clipped):
            return [0, 0, 0, 0]
        x1, y1, x2, y2 = clipped
        return [
            math.floor((x1 - left) * width / (right - left)),
            math.floor((y1 - top) * height / (bottom - top)),
            min(width, math.ceil((x2 - left) * width / (right - left))),
            min(height, math.ceil((y2 - top) * height / (bottom - top))),
        ]


def _valid_bounds(value: Any) -> bool:
    return (
        isinstance(value, (tuple, list))
        and len(value) == 4
        and all(
            isinstance(coordinate, (int, float))
            and not isinstance(coordinate, bool)
            and math.isfinite(coordinate)
            for coordinate in value
        )
        and value[0] < value[2]
        and value[1] < value[3]
    )


def _valid_window(window: DesktopWindow | None) -> bool:
    return bool(
        window
        and window.app_id
        and type(window.pid) is int
        and window.pid > 0
        and window.window_id
        and window.process_instance
        and _valid_bounds(window.bounds)
    )


def _tree_for_frame(roots: list[RawNode] | None, frame: _Frame) -> list[RawNode]:
    count = 0

    def project(node: RawNode, depth: int, private: bool = False) -> RawNode:
        nonlocal count
        count += 1
        if count > _MAX_TREE_NODES or depth > _MAX_TREE_DEPTH:
            raise ValueError("desktop_tree_too_large")
        if not isinstance(node, dict):
            raise ValueError("desktop_tree_node_invalid")
        role = str(node.get("class") or node.get("role") or "desktop_element")[:256]
        private = private or node.get("password") is True or "secure" in role.casefold()
        facts = {name: node[name] for name in _TREE_FLAGS if type(node.get(name)) is bool}
        if private:
            facts["password"] = True
        labels = {} if private else {
            name: node[name][:512] for name in _TREE_TEXT if isinstance(node.get(name), str)
        }
        children = node.get("children", [])
        if not isinstance(children, list):
            raise ValueError("desktop_tree_children_invalid")
        return {
            "class": role, "package": frame.window.app_id,
            "bounds": frame.to_pixels(node.get("bounds")), **facts, **labels,
            "children": [project(child, depth + 1, private) for child in children],
        }

    return [project(node, 0) for node in roots or ()]


class DesktopDriver:
    """Bind observations and actions to the task's authorized desktop scope."""

    def __init__(
        self, backend: DesktopBackend, *, target_app: str = "", target_title: str = "",
        display: DesktopDisplay | None = None,
        focus_timeout_s: float = 8.0, binding_dir: Path | None = None,
        resource_lock_path: Path | None = None,
    ):
        self.backend = backend
        self.serial = f"desktop:{backend.platform}"
        self.target_app = target_app.strip().casefold()
        self.target_title = target_title.strip()
        self.display = display
        if display is not None and (self.target_app or self.target_title):
            raise ValueError("Choose exactly one desktop scope")
        if display is not None and not all(
            callable(getattr(backend, method, None)) for method in ("input_context", "perform_bound")
        ):
            raise ValueError("Desktop display requires input context validation")
        self.focus_timeout_s = max(0.001, focus_timeout_s)
        self._readiness_timeout_s = getattr(backend, "readiness_timeout_s", _READINESS_TIMEOUT_S)
        self._input_timeout_s = getattr(backend, "input_timeout_s", _INPUT_TIMEOUT_S)
        self.binding_dir = binding_dir
        self._resource_lock_path = resource_lock_path
        self._resource_lock = None
        self._bindings: dict[str, Target] = {}
        self._lock = asyncio.Lock()
        self._task_id: str | None = None
        self._target: Target | None = None
        self._frame: _Frame | None = None
        self._last_ui: CanonicalUI | None = None
        self._generation = 0
        self._pending_input: asyncio.Task[None] | None = None
        self._release_after_input = False

    def _binding_path(self, task_id: str) -> Path | None:
        if self.binding_dir is None:
            return None
        digest = hashlib.sha256(task_id.encode()).hexdigest()
        return self.binding_dir / f"{digest}.json"

    def _load_binding(self, task_id: str) -> Target | None:
        if task_id in self._bindings:
            return self._bindings[task_id]
        path = self._binding_path(task_id)
        if path is None or not path.exists():
            return None
        value = read_json(path)
        app_id, pid = value.get("app_id"), value.get("pid")
        window_id, process_instance = value.get("window_id"), value.get("process_instance")
        if (
            not isinstance(app_id, str) or not app_id or type(pid) is not int or pid <= 0
            or not isinstance(window_id, str) or not window_id
            or not isinstance(process_instance, str) or not process_instance
        ):
            raise ValueError("invalid_desktop_task_binding")
        return app_id, pid, window_id, process_instance

    def _save_binding(self, task_id: str, target: Target) -> None:
        path = self._binding_path(task_id)
        if path is not None:
            app_id, pid, window_id, process_instance = target
            write_json(path, {
                "app_id": app_id, "pid": pid, "window_id": window_id,
                "process_instance": process_instance,
            })
        self._bindings[task_id] = target

    @property
    def continuous_frame_available(self) -> bool:
        return callable(getattr(self.backend, "stream_frames", None))

    @property
    def continuous_frame_provider(self) -> str:
        return f"{self.backend.platform}_window_stream"

    @property
    def capabilities(self) -> dict[str, Any]:
        keys = getattr(self.backend, "input_keys", _LEGACY_KEYS)
        chords = getattr(self.backend, "input_key_chords", ())
        text = getattr(self.backend, "input_text", {
            "mode": "platform_default", "unicode": False, "multiline": False, "tabs": False,
        })
        replacement = getattr(self.backend, "input_replace_text", {"mode": "unsupported"})
        can_replace = replacement["mode"] != "unsupported"
        pointer_actions = getattr(self.backend, "extra_pointer_actions", ())
        unsupported = [*_UNSUPPORTED, *getattr(self.backend, "unsupported_action_fields", ())]
        if not can_replace:
            unsupported.append("replace_text")
        return {
            "platform": self.backend.platform,
            "actions": [*_ACTIONS, *pointer_actions, *(("replace_text",) if can_replace else ())],
            "keys": list(keys),
            "native_node_click": False, "live_preview": self.continuous_frame_available,
            "continuous_frames": self.continuous_frame_available,
            "screen_detail": getattr(self, "screen_detail_available", False),
            "foreground_window_only": self.display is None,
            "desktop_scope": "window" if self.display is None else "display",
            "foreground_app_verified": self.display is None,
            "unsupported": unsupported,
            "input": {
                "text": dict(text),
                "replace_text": dict(replacement),
                "key_chords": list(chords),
                "scroll_anchor": True,
                "scroll_steps": getattr(self.backend, "scroll_steps", False),
                "pointer_modifiers": list(getattr(self.backend, "pointer_modifiers", ())),
                "drag_waypoints": getattr(self.backend, "drag_waypoints", False),
                "detail_coordinates": self.screen_detail_available,
            },
        }

    async def _native_readiness(self) -> dict[str, Any]:
        if self.display is None and not self.target_app:
            native = {"status": "needs_setup", "reason": "desktop_target_app_required"}
        else:
            try:
                async with asyncio.timeout(self._readiness_timeout_s):
                    native = await self.backend.readiness()
            except TimeoutError:
                native = {"status": "degraded", "reason": "desktop_readiness_timeout"}
            except (OSError, RuntimeError, ValueError):
                native = {"status": "degraded", "reason": "desktop_readiness_unavailable"}
        return {
            **native, "serial": self.serial, "platform": self.backend.platform,
            "ok": native.get("status") == "ready",
            "capabilities": self.capabilities,
        }

    def _matches_target(self, window: DesktopWindow, target: Target | None) -> bool:
        if self.display is not None:
            return window.target == self.display.target and target in (None, self.display.target)
        if window.app_id.casefold() != self.target_app:
            return False
        if target is None:
            return not self.target_title or window.title == self.target_title
        return window.target == target or (
            window.owner_window_id == target[2]
            and (window.app_id, window.pid, window.process_instance) == (target[0], target[1], target[3])
        )

    async def readiness(self) -> dict[str, Any]:
        status = await self._native_readiness()
        if status["status"] != "ready":
            return status
        try:
            async with asyncio.timeout(self._readiness_timeout_s):
                window = await self.backend.foreground()
        except (OSError, RuntimeError, ValueError, TimeoutError):
            return {**status, "status": "degraded", "ok": False, "reason": "desktop_target_unavailable"}
        if window is None or not _valid_window(window) or not self._matches_target(window, self._target):
            return {**status, "status": "degraded", "ok": False, "reason": "desktop_target_not_foreground"}
        return status

    async def health(self) -> dict[str, Any]:
        return await self.readiness()

    async def initialize_environment(self) -> dict[str, Any]:
        return await self.readiness()

    async def reconcile_environment(self) -> dict[str, Any]:
        return await self.readiness()

    async def wake_and_unlock(self) -> None:
        return None

    def owns_task_session(self, task_id: str) -> bool:
        return bool(task_id) and task_id == self._task_id and not self._release_after_input

    def _clear_lease(self) -> None:
        if self._resource_lock is not None:
            self._resource_lock.close()
            self._resource_lock = None
        self._task_id = None
        self._target = None
        self._frame = None
        self._last_ui = None
        self._release_after_input = False

    def _input_in_progress(self) -> bool:
        operation = self._pending_input
        if operation is None:
            return False
        if not operation.done():
            return True
        self._pending_input = None
        if self._release_after_input:
            self._clear_lease()
        return False

    def _on_input_completed(self, operation: asyncio.Task[None]) -> None:
        _consume_input_error(operation)
        if self._pending_input is operation and self._release_after_input:
            self._input_in_progress()

    async def begin_task_session(self, task_id: str, *, assert_owner=None) -> dict[str, Any]:
        async with self._lock:
            if assert_owner is not None:
                assert_owner()
            if not task_id or self._input_in_progress() or self._task_id not in (None, task_id):
                return {"status": "failed", "reason": "desktop_lease_unavailable"}
            status = await self._native_readiness()
            if status.get("status") != "ready":
                return {**status, "status": "failed", "ok": False}
            try:
                target = self._load_binding(task_id)
                async with asyncio.timeout(self.focus_timeout_s):
                    while True:
                        candidate = await self.backend.foreground()
                        if (
                            candidate is not None and _valid_window(candidate)
                            and self._matches_target(candidate, target)
                        ):
                            if assert_owner is not None:
                                assert_owner()
                            if target is None:
                                self._save_binding(task_id, candidate.target)
                            if self._resource_lock_path is not None and self._resource_lock is None:
                                from shared.file_lock import FileLock, FileLockBusy

                                lock = FileLock(self._resource_lock_path)
                                try:
                                    lock.acquire()
                                except FileLockBusy:
                                    return {"status": "failed", "reason": "desktop_input_resource_busy"}
                                self._resource_lock = lock
                            self._task_id = task_id
                            self._target = target or candidate.target
                            self._frame = None
                            self._last_ui = None
                            return status
                        await asyncio.sleep(0.1)
            except TimeoutError:
                return {"status": "failed", "reason": "desktop_target_not_foreground"}
            except (OSError, RuntimeError, ValueError):
                return {"status": "failed", "reason": "desktop_target_unavailable"}

    async def end_task_session(self, task_id: str = "", *, assert_owner=None) -> dict[str, Any]:
        async with self._lock:
            if assert_owner is not None:
                assert_owner()
            if task_id and self._task_id not in (None, task_id):
                return {"status": "not_owned"}
            if self._input_in_progress():
                self._release_after_input = True
                return {"status": "release_pending"}
            self._clear_lease()
            return {"status": "released"}

    @asynccontextmanager
    async def recovery_observation_session(self, task_id: str, *, assert_owner):
        from shared.recovery_store import RecoveryConflict

        session = await self.begin_task_session(task_id, assert_owner=assert_owner)
        if session["status"] != "ready":
            raise RecoveryConflict(session.get("reason") or "desktop_recovery_session_unavailable")
        try:
            yield
        finally:
            release = await self.end_task_session(task_id, assert_owner=assert_owner)
            if release["status"] != "released":
                raise RecoveryConflict("desktop_recovery_session_release_failed")

    async def _require_foreground(self) -> DesktopWindow:
        if self._target is None or self._input_in_progress():
            raise ValueError("desktop_lease_unavailable")
        window = await self.backend.foreground()
        if not _valid_window(window) or window is None or not self._matches_target(window, self._target):
            raise ValueError("desktop_target_not_foreground")
        return window

    async def current_foreground_identity(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        async with asyncio.timeout(timeout_s):
            window = await self._require_foreground()
            window = await self._observed_application(window) or window
        return {
            "package": window.app_id, "activity": window.title,
            "component": f"{window.pid}:{window.window_id}:{window.process_instance}",
            "sources": [f"{self.backend.platform}_foreground_window"], "conflict": False,
        }

    async def _observed_application(self, surface: DesktopWindow) -> DesktopWindow | None:
        if self.display is None:
            return surface
        read_app = getattr(self.backend, "foreground_application", None)
        app = await read_app(surface) if callable(read_app) else None
        return app if _valid_window(app) else None

    async def current_activity(self, *, timeout_s: float | None = None) -> tuple[str, str]:
        identity = await self.current_foreground_identity(timeout_s=timeout_s)
        return identity["package"], identity["activity"]

    def _stream_identity(self, window: DesktopWindow) -> str:
        return hashlib.sha256(
            repr((self._task_id, window.target, window.bounds)).encode()
        ).hexdigest()

    async def stream_frame_identity(self) -> str:
        return self._stream_identity(await self._require_foreground())

    async def stream_frames(self, *, expected_source: str = ""):
        window = await self._require_foreground()
        if expected_source and expected_source != self._stream_identity(window):
            return
        async with aclosing(self.backend.stream_frames(window)) as frames:
            async for frame in frames:
                yield frame

    @property
    def screen_detail_available(self) -> bool:
        return (
            callable(getattr(self.backend, "native_screenshot", None))
            or getattr(self.backend, "snapshot_native_resolution", False) is True
        )

    async def _capture(
        self, deadline: ObservationDeadline, *, native_resolution: bool = False,
    ) -> tuple[RawNode, bytes, RawNode]:
        window = await self._require_foreground()
        read_input_context = getattr(self.backend, "input_context", None)
        input_context = await read_input_context(window) if callable(read_input_context) else None
        if self.display is not None and not input_context:
            raise ObservationStageError("pixel_capture", "desktop_input_context_unavailable")
        application = await self._observed_application(window)
        native_screenshot = getattr(self.backend, "native_screenshot", None)
        if native_resolution and callable(native_screenshot):
            screenshot = await native_screenshot(window)
        else:
            screenshot = await self.backend.screenshot(window)
        captured_at = time.monotonic()
        with Image.open(BytesIO(screenshot), formats=("PNG",)) as image:
            size = image.size
            image.verify()
        frame = _Frame(window, size, captured_at, input_context)
        current = await self._require_foreground()
        if not window.same_target(current) or current.bounds != window.bounds:
            raise ValueError("desktop_geometry_changed")
        nodes = []
        try:
            slice_s = min(_TREE_TIMEOUT_S, deadline.remaining_seconds("accessibility_tree") / 2)
            async with asyncio.timeout(slice_s):
                roots = await self.backend.accessibility(window)
            nodes = _tree_for_frame(roots, frame)
        except (OSError, RuntimeError, TypeError, ValueError, TimeoutError):
            nodes = []
        current = await self._require_foreground()
        if not window.same_target(current) or current.bounds != window.bounds:
            raise ValueError("desktop_geometry_changed")
        if callable(read_input_context) and await read_input_context(window) != input_context:
            raise ObservationStageError("pixel_capture", "desktop_input_context_changed_during_capture")
        facts = {
            "platform": self.backend.platform, "provider": f"{self.backend.platform}_accessibility",
            "pixel_provider": "driver_get_frame", "pixel_monotonic_ms": captured_at * 1000,
            "frame_geometry": list(size), "generation": self._generation,
            "sequence_source": self._stream_identity(window), "pixels_capture_complete": True,
            "pixels_native_resolution": (
                native_resolution or getattr(self.backend, "snapshot_native_resolution", False) is True
            ),
            "complete": bool(nodes), "coordinate_compatible": True,
            "coordinate_input_compatible": True,
            "reasons": [] if nodes else ["desktop_accessibility_unavailable"],
            "capabilities": self.capabilities,
        }
        if input_context is not None:
            facts["desktop_input_context"] = input_context
        facts["capabilities"]["foreground_app_verified"] = application is not None
        tree = {
            "class": "desktop_window", "package": (application or window).app_id,
            "bounds": [0, 0, *size], "children": nodes, "_capture": facts,
        }
        self._frame = frame
        self._last_ui = None
        return tree, screenshot, facts

    async def capture_deadline_frame(
        self, deadline: ObservationDeadline, *, native_resolution: bool = False,
    ) -> tuple[RawNode, bytes, RawNode]:
        if native_resolution and not self.screen_detail_available:
            raise ObservationStageError("pixel_capture", "desktop_native_detail_unavailable")
        try:
            async with asyncio.timeout(deadline.remaining_seconds("pixel_capture")):
                async with self._lock:
                    self._frame = None
                    self._last_ui = None
                    self._generation += 1
                    return await self._capture(deadline, native_resolution=native_resolution)
        except (OSError, RuntimeError, TypeError, ValueError, TimeoutError, Image.DecompressionBombError) as exc:
            if isinstance(exc, ObservationStageError):
                raise
            timed_out = isinstance(exc, TimeoutError)
            reason = "desktop_capture_timeout" if timed_out else "desktop_capture_unavailable"
            raise ObservationStageError(
                "pixel_capture", reason, elapsed_ms=deadline.elapsed_ms,
                budget_ms=deadline.budget_ms, timed_out=timed_out,
            ) from exc

    async def capture_native_frame(self, deadline: ObservationDeadline) -> tuple[RawNode, bytes, RawNode]:
        return await self.capture_deadline_frame(deadline, native_resolution=True)

    async def get_frame(self) -> tuple[RawNode, bytes]:
        tree, png, _ = await self.capture_deadline_frame(ObservationDeadline("desktop_frame", CURRENT_DEADLINE_MS))
        return tree, png

    async def screenshot(self) -> bytes:
        async with asyncio.timeout(CURRENT_DEADLINE_MS / 1000):
            async with self._lock:
                window = await self._require_foreground()
                pixels = await self.backend.screenshot(window)
                if (await self._require_foreground()).bounds != window.bounds:
                    raise ValueError("desktop_geometry_changed")
                return pixels

    async def get_ui_state(self) -> CanonicalUI:
        tree, _ = await self.get_frame()
        ui = normalize_a11y_tree(
            tree, platform=self.backend.platform, app_id=tree["package"],
            tree_filter=DetailedFilter(screen=tuple(tree["_capture"]["frame_geometry"])),
        )
        self.set_last_ui(ui)
        return ui

    def set_last_ui(self, ui: CanonicalUI) -> None:
        self._last_ui = ui

    def _prepare_input(self, action: Action, frame: _Frame) -> Action:
        if action.type in {"tap", "tap_xy", "double_tap", "right_click", "hover", "drag"}:
            x, y = resolve_xy(action, self._last_ui)
            x, y = frame.to_native(x, y)
            updates: dict[str, Any] = {"type": "tap_xy" if action.type == "tap" else action.type, "x": x, "y": y}
            if action.type == "drag":
                updates["x2"], updates["y2"] = frame.to_native(action.x2, action.y2)
                if action.waypoints:
                    updates["waypoints"] = [frame.to_native(x, y) for x, y in action.waypoints]
            return action.model_copy(update=updates)
        if action.type == "scroll":
            if action.direction is None:
                raise ValueError("desktop_scroll_requires_direction")
            x, y = action.x, action.y
            if x is None and y is None:
                x, y = frame.size[0] / 2, frame.size[1] / 2
            x, y = frame.to_native(x, y)
            return action.model_copy(update={"x": x, "y": y})
        return action

    async def act(self, action: Action) -> ActionResult:
        async with self._lock:
            capabilities = self.capabilities
            if action.type not in capabilities["actions"] or action.hold_before_move:
                return ActionResult(success=False, message="desktop_action_unsupported")
            if action.detail_tile is not None or (action.waypoints and not capabilities["input"]["drag_waypoints"]):
                return ActionResult(success=False, message="desktop_coordinate_action_unsupported")
            if action.type == "tap_xy" and action.modifiers and (
                len(action.modifiers) != 1 or action.modifiers[0] not in capabilities["input"]["pointer_modifiers"]
            ):
                return ActionResult(success=False, message="desktop_click_modifier_unsupported")
            if action.scroll_steps is not None and not capabilities["input"]["scroll_steps"]:
                return ActionResult(success=False, message="desktop_scroll_steps_unsupported")
            if action.type == "key":
                allowed_keys = capabilities["input"]["key_chords"] if getattr(action, "modifiers", ()) else capabilities["keys"]
                if action.key_chord not in allowed_keys:
                    return ActionResult(success=False, message="desktop_key_unsupported")
            if action.type in {"type", "replace_text"}:
                limits = capabilities["input"]["text" if action.type == "type" else "replace_text"]
                value = action.text or ""
                maximum = limits.get("max_length")
                if not value or (maximum is not None and not literal_text_valid(
                    value, max_length=maximum, length_unit=limits["length_unit"],
                )):
                    return ActionResult(success=False, message="desktop_text_invalid_or_over_limit")
                if maximum is not None and (("\n" in value and not limits.get("multiline"))
                                            or ("\t" in value and not limits.get("tabs"))):
                    return ActionResult(success=False, message="desktop_text_control_unsupported")
            if action.duration_ms is not None and action.duration_ms < 0:
                return ActionResult(success=False, message="desktop_duration_invalid")
            frame = self._frame
            if self._input_in_progress() or self._task_id is None:
                return ActionResult(success=False, message="desktop_lease_unavailable")
            if action.type == "sleep":
                await asyncio.sleep((200 if action.duration_ms is None else action.duration_ms) / 1000)
                return ActionResult(success=True, message="delay completed")
            if frame is None or time.monotonic() - frame.captured_at > _FRAME_MAX_AGE_S:
                return ActionResult(
                    success=False, message="desktop_fresh_frame_required", detail={"next_observation": "refresh_focus"},
                )
            try:
                prepared = self._prepare_input(action, frame)
                async with asyncio.timeout(2):
                    current = await self._require_foreground()
                if not frame.window.same_target(current) or current.bounds != frame.window.bounds:
                    raise ValueError("desktop_geometry_changed")
            except (OSError, RuntimeError, TypeError, ValueError, TimeoutError) as exc:
                self._frame = None
                self._last_ui = None
                reason = str(exc) if isinstance(exc, ValueError) else ""
                return ActionResult(
                    success=False,
                    message=reason if reason.startswith("desktop_") else "desktop_target_or_action_invalid",
                    detail={"next_observation": "refresh_focus"},
                )

            self._frame = None
            self._last_ui = None
            perform_bound = getattr(self.backend, "perform_bound", None)
            if callable(perform_bound):
                dispatch = perform_bound(frame.window, prepared, frame.input_context)
            else:
                dispatch = self.backend.perform(frame.window, prepared)
            operation = asyncio.create_task(dispatch)
            self._pending_input = operation
            operation.add_done_callback(self._on_input_completed)
            try:
                done, _ = await asyncio.wait((operation,), timeout=self._input_timeout_s)
                if not done:
                    # Wait on the original operation before declaring its outcome
                    # unknown. It may have reached the GUI while the reply was late.
                    async with asyncio.timeout(_INPUT_COMPLETION_GRACE_S):
                        await asyncio.shield(operation)
                else:
                    operation.result()
            except DesktopDispatchError as error:
                detail = {}
                if error.uncertain:
                    detail["dispatch_unknown"] = True
                    if error.input_settled:
                        # The driver returned a final receipt. The GUI effect
                        # remains unknown and the observation path can inspect it.
                        detail["desktop_input_settled"] = True
                    else:
                        detail["execution_result"] = "unknown"
                message = str(error)
                editor_unavailable = message.endswith((
                    "editable_focus_required", "editable_focus_unavailable", "paste_editor_required",
                ))
                if editor_unavailable or message.endswith((
                    "keyboard_focus_changed", "input_context_changed", "geometry_changed",
                )):
                    detail["next_observation"] = "refresh_focus"
                if not error.uncertain and editor_unavailable and action.type == "type":
                    text = action.text or ""
                    controls = [label for char, label in (("\n", "newline"), ("\t", "tab")) if char in text]
                    if controls:
                        detail["unverified_literal_controls"] = controls
                return ActionResult(success=False, message=message, detail=detail)
            except (OSError, RuntimeError, TypeError, ValueError, TimeoutError):
                return ActionResult(
                    success=False, message="desktop_input_outcome_unknown",
                    detail={"dispatch_unknown": True, "execution_result": "unknown"},
                )
            finally:
                self._input_in_progress()
            detail = {}
            if frame.input_context is not None:
                detail["desktop_input_context"] = frame.input_context
            if action.type == "replace_text":
                detail["replacement_readback"] = True
                return ActionResult(success=True, message="desktop_replacement_verified", detail=detail)
            return ActionResult(success=True, message="desktop_input_dispatched", detail=detail)


def _consume_input_error(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()
