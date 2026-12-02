"""iPhone DeviceDriver: native WDA facts feeding the shared observation pipeline."""

from __future__ import annotations

import asyncio
import base64
import io
import math
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from PIL import Image

from driver.go_ios import GoIOSBridge
from driver.ios_mjpeg import decode_mjpeg_frame, mjpeg_packets
from driver.ios_tree import decode_tree
from driver.mobile import IOS_CAPABILITIES, resolve_xy, scroll_coords, viewport
from driver.observation_deadline import CURRENT_DEADLINE_MS, ObservationDeadline, ObservationStageError
from driver.wda import WDAClient, WDAError, canonical_wda_endpoint
from perception.normalizer import normalize_a11y_tree
from shared.schemas import Action, ActionReceipt, ActionResult


@dataclass(frozen=True)
class _FrameContext:
    session_id: str
    foreground: tuple[str, int]
    orientation: str
    points: tuple[float, float]

    @property
    def sequence_source(self) -> str:
        # A WDA session is an authorization boundary. Avoid exposing its token
        # in observations while retaining its continuity across screenshots.
        identity = (self.session_id, self.foreground, self.orientation, self.points)
        return "ios:" + sha256(repr(identity).encode("utf-8")).hexdigest()


_EDITABLE_TYPES = {"TextField", "SecureTextField", "TextView", "SearchField"}
_STREAM_FRAME_INTERVAL_S = 1 / 6
_STREAM_PUBLISH_MAX_AGE_S = 0.4


class IOSDriver:
    continuous_frame_provider = "wda_mjpeg"
    rebind_task_session_on_recovery = True

    def __init__(
        self,
        udid: str,
        *,
        url: str = "",
        mjpeg_url: str = "",
        bridge=None,
        client=None,
        resolver=None,
        runner: dict | None = None,
        data_dir: Path = Path("data"),
    ):
        self._serial = udid
        self.bridge = bridge or GoIOSBridge()
        self.client = client or (WDAClient(url) if url else None)
        self._resolver = resolver
        self.runner = runner or {}
        self.data_dir = data_dir
        self._mjpeg_url = canonical_wda_endpoint(mjpeg_url) if mjpeg_url else ""
        self._managed_stream = self.client is None and bool(self.runner)
        self._task = ""
        self._stream_end = asyncio.Event()
        self._stream_end.set()
        self._last_ui = None
        self._last_frame_geometry = None
        self._points = None
        self._pixels = None
        self._frame_context: _FrameContext | None = None
        self._generation = 0
        self._device_io = asyncio.Lock()
        self._session_lifecycle = asyncio.Lock()

    @property
    def serial(self) -> str:
        return f"ios:{self._serial}"

    @property
    def continuous_frame_available(self) -> bool:
        return bool(self._mjpeg_url or (
            self._managed_stream and callable(getattr(self.bridge, "mjpeg_endpoint", None))
        ))

    @property
    def capabilities(self) -> dict:
        enabled = self.continuous_frame_available
        return {
            **IOS_CAPABILITIES, "continuous_frames": enabled, "live_preview": enabled,
            "screen_detail": True,
        }

    def _wda(self):
        if self.client is None:
            raise WDAError("WDA is not running; use explicit start or configure an attach URL")
        return self.client

    def set_last_ui(self, ui):
        self._last_ui = ui

    def set_frame_geometry(self, geometry):
        self._last_frame_geometry = geometry

    def _invalidate_capture(self):
        self._last_ui = None
        self._last_frame_geometry = None
        self._frame_context = None
        self._points = self._pixels = None
        self._generation += 1

    async def begin_task_session(self, task_id: str, *, assert_owner=None):
        async with self._session_lifecycle:
            if assert_owner is not None:
                assert_owner()
            return await self._begin_task_session(task_id)

    async def _begin_task_session(self, task_id: str):
        if self._task and self._task != task_id:
            raise RuntimeError("iPhone already leased to another task")
        self._task = task_id
        if self.client is None:
            if not self.runner:
                self._task = ""
                self._stream_end.set()
                return {"status": "failed", "reason": "configure a WDA attach URL or signed runner"}
            try:
                url = await self.bridge.start(
                    self._serial,
                    **self.runner,
                    pair_records=self.data_dir / "ios" / self._serial / "pair-records",
                )
                self.client = WDAClient(url)
                deadline = time.monotonic() + 30
                while True:
                    try:
                        await self.client.status()
                        break
                    except WDAError:
                        if time.monotonic() >= deadline:
                            raise
                        await asyncio.sleep(0.25)
            except BaseException:
                await self._end_task_session(task_id)
                raise
        try:
            result = await self.readiness()
        except BaseException:
            await self._end_task_session(task_id)
            raise
        if result["status"] != "ready":
            await self._end_task_session(task_id)
            return {**result, "status": "failed"}
        if self._stream_end.is_set():
            self._stream_end = asyncio.Event()
        return result

    async def end_task_session(self, task_id: str = "", *, assert_owner=None):
        async with self._session_lifecycle:
            if assert_owner is not None:
                assert_owner()
            return await self._end_task_session(task_id)

    async def _end_task_session(self, task_id: str):
        if task_id and self._task and self._task != task_id:
            return {"status": "not_owner"}
        self._stream_end.set()
        async with self._device_io:
            try:
                if self.client is not None and self.bridge.owned:
                    client, self.client = self.client, None
                    await client.close()
                elif self.client is not None:
                    await self.client.release_session()
            finally:
                try:
                    await self.bridge.close()
                finally:
                    self._task = ""
                    self._invalidate_capture()
        return {"status": "released"}

    async def wake_and_unlock(self):
        # Secure unlock/trust/developer settings remain operator actions.
        return None

    async def _foreground(self, *, timeout_s: float | None = None) -> tuple[str, int]:
        data = await self._wda().request(
            "GET", "/wda/activeAppInfo", session=False, timeout=timeout_s
        )
        if not isinstance(data, dict):
            raise WDAError("WDA active application response is invalid")
        bundle = str(data.get("bundleId") or "")
        if bundle in {"unknown", "null"}:
            bundle = ""
        pid = data.get("pid")
        return bundle, pid if type(pid) is int and pid > 0 else 0

    async def current_foreground_identity(self, *, timeout_s: float | None = None):
        bundle, _ = await self._foreground(timeout_s=timeout_s)
        return {
            "package": bundle,
            "activity": "",
            "component": "",
            "sources": ["wda_activeAppInfo"],
            "conflict": False,
        }

    async def current_activity(self, *, timeout_s=None):
        return (await self.current_foreground_identity(timeout_s=timeout_s))["package"], ""

    async def screenshot(self, *, expected_session: str | None = None):
        value = await self._wda().request("GET", "/screenshot", expected_session=expected_session)
        if not isinstance(value, str):
            raise ValueError("WDA screenshot response is invalid")
        return base64.b64decode(value, validate=True)

    async def stream_frame_identity(self) -> str:
        """Return continuity for WDA pixels in the active task, independent of one-shot IDs."""
        if not self._task or self._stream_end.is_set():
            return ""
        async with self._device_io:
            if not self._task or self._stream_end.is_set():
                return ""
            async with asyncio.timeout(2):
                client = self._wda()
                session = await client.ensure_session()
                frame = await self._frame_state(session)
            if self._stream_end.is_set() or client.session_id != session or not frame.foreground[0]:
                return ""
            return frame.sequence_source

    async def stream_frames(self, *, expected_source: str = "") -> AsyncIterator[tuple[bytes, float]]:
        """Stream evidence-only WDA images during the task that owns this device."""
        task, stop = self._task, self._stream_end
        if not self.continuous_frame_available or not task or stop.is_set():
            return
        async with self._device_io:
            if stop.is_set():
                return
            client = self._wda()
            async with asyncio.timeout(2):
                session = await client.ensure_session()
                source = await self._frame_state(session)
            if not source.foreground[0] or (expected_source and source.sequence_source != expected_source):
                return

        url = self._mjpeg_url or await self.bridge.mjpeg_endpoint(self._serial)
        if stop.is_set():
            return

        latest: tuple[bytes, float] | None = None
        changed = asyncio.Event()

        async def receive_latest() -> None:
            nonlocal latest
            try:
                async with aclosing(mjpeg_packets(url)) as packets:
                    async for packet in packets:
                        latest = packet
                        changed.set()
            finally:
                changed.set()

        receiver = asyncio.create_task(receive_latest())

        async def stop_receiver() -> None:
            await stop.wait()
            receiver.cancel()
            changed.set()

        stopped = asyncio.create_task(stop_receiver())
        next_check = 0.0
        try:
            while not stop.is_set() and self._task == task and self.client is client and client.session_id == session:
                if (delay := next_check - time.monotonic()) > 0:
                    await asyncio.sleep(delay)
                await changed.wait()
                changed.clear()
                if stop.is_set() or self.client is not client or client.session_id != session:
                    return
                packet, latest = latest, None
                if receiver.done():
                    receiver.result()
                    if packet is None:
                        return
                    changed.set()
                if packet is None:
                    continue
                jpeg, received = packet
                now = time.monotonic()
                remaining = received + _STREAM_PUBLISH_MAX_AGE_S - now
                if remaining <= 0 or self._device_io.locked():
                    continue
                next_check = now + _STREAM_FRAME_INTERVAL_S
                png = await decode_mjpeg_frame(jpeg)
                remaining = received + _STREAM_PUBLISH_MAX_AGE_S - time.monotonic()
                # Leave device I/O to an action or full observation when it is busy.
                if remaining <= 0 or self._device_io.locked():
                    continue
                try:
                    async with asyncio.timeout(remaining):
                        async with self._device_io:
                            if stop.is_set() or client.session_id != session:
                                return
                            # MJPEG parts have no application identity or capture timestamp.
                            # Check the context after receiving data and keep it evidence-only.
                            if await self._frame_state(session) != source:
                                return
                except TimeoutError:
                    continue
                if stop.is_set() or client.session_id != session:
                    return
                if time.monotonic() - received <= _STREAM_PUBLISH_MAX_AGE_S:
                    yield png, received
        finally:
            stopped.cancel()
            receiver.cancel()
            await asyncio.gather(stopped, receiver, return_exceptions=True)

    async def get_frame(self):
        deadline = ObservationDeadline("wda_frame", CURRENT_DEADLINE_MS)
        tree, shot, _ = await self.capture_deadline_frame(deadline)
        return tree, shot

    async def _frame_state(self, session_id: str) -> _FrameContext:
        client = self._wda()
        window = await client.request("GET", "/window/size", expected_session=session_id)
        orientation = await client.request("GET", "/orientation", expected_session=session_id)
        try:
            points = (float(window["width"]), float(window["height"]))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise WDAError("WDA window geometry is invalid") from exc
        if not all(math.isfinite(v) and v > 0 for v in points) or not isinstance(orientation, str) or orientation not in {
            "PORTRAIT", "PORTRAIT_UPSIDEDOWN", "LANDSCAPE", "LANDSCAPE_RIGHT", "LANDSCAPE_LEFT",
        }:
            raise WDAError("WDA window geometry or orientation is invalid")
        return _FrameContext(session_id, await self._foreground(), orientation, points)

    async def _focused_element(self, session_id: str) -> str:
        active = await self._wda().request("GET", "/element/active", expected_session=session_id)
        if not isinstance(active, dict):
            return ""
        native = active.get("element-6066-11e4-a52e-4f735466cecf") or active.get("ELEMENT")
        if not isinstance(native, str):
            return ""
        token = native.replace("-", "")
        return native if token.isascii() and token.isalnum() else ""

    async def _element_kind(self, session_id: str, native: str) -> str:
        kind = await self._wda().request("GET", f"/element/{native}/name", expected_session=session_id)
        return str(kind).removeprefix("XCUIElementType")

    async def _capture(self, deadline: ObservationDeadline):
        client = self._wda()
        session_id = await client.ensure_session()
        before = await self._frame_state(session_id)
        shot = await self.screenshot(expected_session=session_id)
        pixel_monotonic_ms = time.monotonic() * 1000
        with Image.open(io.BytesIO(shot)) as image:
            image.load()
            pixels = image.size
        after = await self._frame_state(session_id)
        points = before.points
        compatible = (
            before == after
            and bool(before.foreground[0])
            and abs(pixels[0] / points[0] - pixels[1] / points[1]) < 0.02
        )
        tree = {}
        errors = []
        if compatible:
            # Capture the usable pixel path first. A slow optional accessibility
            # query may block WDA until it finishes even when the client cancels it.
            tree_budget_s = min(1.5, deadline.remaining_ms * 0.5 / 1000)
            try:
                async with asyncio.timeout(tree_budget_s):
                    source = await client.request("GET", "/source?format=json", expected_session=session_id)
                    if await self._frame_state(session_id) == before:
                        tree = decode_tree(source, pixels=pixels, points=points)
                    else:
                        errors.append("wda_tree_context_changed")
                        compatible = False
            except (WDAError, TimeoutError, ValueError, TypeError, KeyError):
                errors.append("wda_tree_unavailable")
            if tree:
                try:
                    async with asyncio.timeout(min(0.35, deadline.remaining_ms * 0.25 / 1000)):
                        native = await self._focused_element(session_id)
                        if native:
                            rect = await client.request(
                                "GET", f"/element/{native}/rect", expected_session=session_id
                            )
                            kind = await self._element_kind(session_id, native)
                            focus = {"rect": rect, "type": kind}
                            tree = decode_tree(source, pixels=pixels, points=points, focus=focus)
                except (WDAError, TimeoutError, ValueError, TypeError, KeyError):
                    errors.append("wda_focus_unavailable")
        else:
            errors.append("wda_frame_context_changed")
        if session_id != client.session_id:
            tree = {}
            compatible = False
            errors.append("wda_session_changed")
        tree["_capture"] = {
            "platform": "ios",
            "provider": "wda",
            "complete": bool(tree),
            "coordinate_compatible": compatible,
            "coordinate_input_compatible": compatible,
            "generation": self._generation,
            "sequence_source": before.sequence_source if compatible else "",
            "frame_geometry": list(pixels),
            "pixel_provider": "wda_screenshot",
            "pixels_capture_complete": bool(shot),
            "pixels_native_resolution": compatible,
            "pixel_monotonic_ms": pixel_monotonic_ms,
            "reasons": errors,
            "capabilities": self.capabilities,
            "native_point_geometry": list(points),
            "orientation": before.orientation,
            "tree_ownership": "unknown",
        }
        if compatible:
            self._frame_context = before
            self._points, self._pixels = points, pixels
            self._last_frame_geometry = pixels
        return tree, shot

    async def capture_native_frame(self, deadline: ObservationDeadline):
        return await self.capture_deadline_frame(deadline)

    async def capture_deadline_frame(self, deadline: ObservationDeadline):
        try:
            async with asyncio.timeout(deadline.remaining_seconds("pixel_capture")):
                async with self._device_io:
                    self._invalidate_capture()
                    tree, shot = await self._capture(deadline)
                    return tree, shot, tree["_capture"]
        except (WDAError, TimeoutError, OSError, ValueError, Image.DecompressionBombError) as exc:
            raise ObservationStageError(
                "pixel_capture", "wda_capture_timeout" if isinstance(exc, TimeoutError)
                else f"wda_capture_failed:{type(exc).__name__}",
                elapsed_ms=deadline.elapsed_ms, budget_ms=deadline.budget_ms,
                timed_out=isinstance(exc, TimeoutError),
            ) from exc

    async def get_ui_state(self):
        tree, _ = await self.get_frame()
        self._last_ui = normalize_a11y_tree(tree, platform="ios")
        return self._last_ui

    async def get_input_diagnostics(self, *, timeout_s=0.35):
        return {"platform": "ios", "keyboard_visible": None, "focused_editable": None}

    async def readiness(self):
        identity = {"serial": self.serial, "platform": "ios"}
        if self.client is None:
            return {
                **identity,
                "status": "start_required" if self.runner else "degraded",
                "managed_runtime_configured": bool(self.runner),
                "runtime_state": "not_started" if self.runner else "not_configured",
                "reason": "Configured WDA runner is stopped" if self.runner else "WDA is not configured",
                "guide": "docs/ios-setup.zh-CN.md",
            }
        try:
            status = await self.client.status()
            if self._frame_context and self.client.session_id != self._frame_context.session_id:
                self._invalidate_capture()
            if not isinstance(status, dict) or status.get("ready") is not True:
                return {**identity, "status": "degraded", "reason": "WDA not ready"}
            if (
                self.client.reported_session_id
                and self.client.reported_session_id != self.client.session_id
            ):
                return {
                    **identity,
                    "status": "degraded",
                    "reason": "external WDA session active",
                }
            locked = await self.client.request("GET", "/wda/locked", session=False, timeout=3)
            if locked is not False:
                return {
                    **identity,
                    "status": "degraded",
                    "reason": "unlock iPhone or verify lock state",
                }
            return {
                **identity,
                "status": "ready",
                "capabilities": self.capabilities,
                "versions": {
                    "ios": (status.get("os") or {}).get("version"),
                    "wda": (status.get("build") or {}).get("version"),
                },
            }
        except WDAError as exc:
            return {**identity, "status": "degraded", "reason": str(exc)}

    async def initialize_environment(self):
        return await self.readiness()

    async def reconcile_environment(self):
        return await self.readiness()

    async def health(self):
        result = await self.readiness()
        if result["status"] == "start_required":
            result["usb_connected"] = await self.bridge.usb_connected(self._serial)
        return {**result, "ok": result["status"] == "ready"}

    async def search_installed_apps(self, query: str, *, limit=12):
        return await self._resolver.search_installed_apps(query, self._serial, limit=limit)

    async def resolve_installed_app(self, app: str):
        return (await self._resolver.resolve_with_status(app, self._serial)).model_dump(mode="json")

    async def validate_installed_app(self, package: str):
        return await self._resolver.validate_installed(package, self._serial)

    async def record_installed_app_selection(self, display_name: str, package: str):
        return await self._resolver.record_explicit_selection(display_name, package, self._serial)

    async def skill_profile_ids(self):
        return []

    def _point(self, x, y):
        if self._points is None or self._pixels is None or x is None or y is None:
            raise ValueError("fresh compatible screenshot geometry required")
        if not (
            math.isfinite(x)
            and math.isfinite(y)
            and 0 <= x < self._pixels[0]
            and 0 <= y < self._pixels[1]
        ):
            raise ValueError("coordinates outside captured frame")
        return {
            "x": x * self._points[0] / self._pixels[0],
            "y": y * self._points[1] / self._pixels[1],
        }

    async def _require_current_context(self) -> str:
        basis = self._frame_context
        if basis is None:
            raise ValueError("fresh compatible screenshot geometry required")
        try:
            async with asyncio.timeout(2):
                current = await self._frame_state(basis.session_id)
        except (WDAError, TimeoutError):
            self._invalidate_capture()
            raise ValueError("iOS foreground or geometry could not be verified; observe again") from None
        if current != basis:
            self._invalidate_capture()
            raise ValueError("iOS foreground or geometry changed; observe again")
        return basis.session_id

    async def act(self, action: Action):
        async with self._device_io:
            return await self._act(action)

    async def _act(self, action: Action):
        phases = []
        resolved_package = ""
        client = self.client

        async def send(path, body=None, *, session=True, expected_session=None):
            if session and expected_session is None:
                expected_session = await client.ensure_session()
            phases.append(path + ":sent")
            await client.request(
                "POST", path, body or {}, session=session, expected_session=expected_session,
            )
            phases[-1] = path + ":acknowledged"

        try:
            kind = action.type
            if (
                kind not in IOS_CAPABILITIES["actions"]
                or action.hold_before_move
                or action.modifiers
                or action.scroll_steps is not None
                or action.waypoints is not None or action.detail_tile is not None
                or (kind == "scroll" and action.x is not None)
            ):
                raise ValueError(f"unsupported action: {kind}")
            if kind == "replace_text" and action.index is not None:
                raise ValueError("iOS replacement requires a separately focused field")
            if kind == "key" and action.key not in IOS_CAPABILITIES["keys"]:
                raise ValueError(f"unsupported key: {action.key}")
            if action.duration_ms is not None and action.duration_ms < 0:
                raise ValueError("duration must be nonnegative")
            if kind != "sleep":
                client = self._wda()
            if kind == "sleep":
                await asyncio.sleep(
                    (action.duration_ms if action.duration_ms is not None else 200) / 1000
                )
            elif kind in {"home", "key"}:
                if kind == "home" or action.key == "home":
                    await send("/wda/homescreen", session=False)
                else:
                    await send(
                        "/wda/keys", {"value": ["\n" if action.key == "enter" else "\b"]},
                        expected_session=await self._require_current_context(),
                    )
            elif kind == "launch":
                if self._resolver is None:
                    raise ValueError("app resolver is unavailable")
                package = await self._resolver.resolve(action.app or "", self._serial)
                if not package or not await self.validate_installed_app(package):
                    raise ValueError("app is not a validated installed bundle")
                await send("/wda/apps/launch", {"bundleId": package})
                resolved_package = package
            elif kind in {"tap", "tap_xy", "double_tap", "long_press"}:
                body = self._point(*resolve_xy(action, self._last_ui))
                path = {
                    "tap": "tap",
                    "tap_xy": "tap",
                    "double_tap": "doubleTap",
                    "long_press": "touchAndHold",
                }[kind]
                if kind == "long_press":
                    body["duration"] = (action.duration_ms or 1000) / 1000
                await send("/wda/" + path, body, expected_session=await self._require_current_context())
            elif kind in {"swipe", "scroll", "drag"}:
                if kind == "scroll" and action.direction is None:
                    raise ValueError("scroll requires a direction")
                coordinates = (
                    scroll_coords(
                        action.direction, viewport(self._last_frame_geometry, self._last_ui)
                    )
                    if kind == "scroll"
                    else (action.x, action.y, action.x2, action.y2)
                )
                if coordinates is None:
                    raise ValueError("unknown viewport")
                start, end = self._point(*coordinates[:2]), self._point(*coordinates[2:])
                duration = (action.duration_ms or (500 if kind == "drag" else 300)) / 1000
                distance = math.hypot(end["x"] - start["x"], end["y"] - start["y"])
                await send(
                    "/wda/pressAndDragWithVelocity",
                    {
                        "fromX": start["x"],
                        "fromY": start["y"],
                        "toX": end["x"],
                        "toY": end["y"],
                        "pressDuration": 0,
                        "holdDuration": 0,
                        "velocity": max(1, distance / duration),
                    },
                    expected_session=await self._require_current_context(),
                )
            elif kind in {"type", "replace_text"}:
                # Focus comes from the current provider, not text/content inference.
                if self._frame_context is None:
                    raise ValueError("fresh iOS frame required for text entry")
                session_id = self._frame_context.session_id
                native = await self._focused_element(session_id)
                if not native:
                    raise ValueError("active native element unavailable")
                if await self._element_kind(session_id, native) not in _EDITABLE_TYPES:
                    raise ValueError("active native element is not editable")
                await self._require_current_context()
                if await self._focused_element(session_id) != native:
                    raise ValueError("iOS input focus changed; observe again")
                if kind == "replace_text":
                    await send(f"/element/{native}/clear", expected_session=session_id)
                    await self._require_current_context()
                    if await self._focused_element(session_id) != native:
                        raise ValueError("iOS input focus changed after clear; observe again")
                await send(f"/element/{native}/value", {"value": list(action.text or "")}, expected_session=session_id)
            if kind != "sleep":
                self._invalidate_capture()
            return ActionResult(
                success=True,
                message="delay completed" if kind == "sleep" else "WDA acknowledged",
                detail={
                    "phases": phases,
                    **({"resolved_package": resolved_package} if resolved_package else {}),
                },
                receipt=ActionReceipt(dispatch_succeeded=True),
            )
        except asyncio.CancelledError:
            if phases:
                self._invalidate_capture()
            raise
        except (ValueError, WDAError) as exc:
            partial = any(phase.endswith(":acknowledged") for phase in phases)
            uncertain = bool(phases) and isinstance(exc, WDAError) and exc.uncertain
            if phases or (isinstance(exc, WDAError) and exc.session_lost):
                self._invalidate_capture()
            return ActionResult(
                success=False,
                message=str(exc),
                detail={
                    "phases": phases,
                    "dispatch_unknown": partial or uncertain,
                    **({"execution_result": "unknown"} if partial or uncertain else {}),
                },
                receipt=ActionReceipt(
                    effect_reason="partial_or_unknown" if phases else "unsupported_or_invalid"
                ),
            )
