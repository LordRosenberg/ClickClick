"""Bounded stdio bridge for the macOS desktop helper."""

from __future__ import annotations

import asyncio
import base64
import json
import math
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from time import monotonic

from driver.desktop_input import DESKTOP_KEYS, MAX_LITERAL_TEXT, edit_key_chords
from driver.execution_journal import current_input
from driver.native_desktop import DesktopDispatchError, DesktopWindow
from driver.processes import owned_process_args
from shared.schemas import Action


_HELPER_NAME = "ClickClickDesktop"
_MAX_REPLY_BYTES = 24 * 1024 * 1024
_MAX_STREAM_FRAME_BYTES = 16 * 1024 * 1024
_STREAM_HEADER_LIMIT = 256
_STREAM_READ_TIMEOUT_S = 3.0
_TIMEOUTS = {
    "readiness": 3.0, "request-access": 45.0, "foreground": 3.0,
    "screenshot": 6.0, "screenshot-native": 6.0, "tree": 2.0, "perform": 5.0,
}
_HELPER_ERRORS = {
    "invalid_request": "Invalid macOS desktop request",
    "capture_permission": "Grant macOS Screen Recording permission to ClickClick's desktop helper",
    "input_permission": "Grant macOS Accessibility permission to ClickClick's desktop helper",
    "no_window": "No eligible foreground macOS window",
    "window_changed": "The macOS window or focus changed. Refresh the observation",
    "target_obscured": "The local input point is covered by another window",
    "user_input_held": "Release the held keyboard modifiers or mouse button before using ClickClick",
    "capture_unavailable": "ScreenCaptureKit could not capture the bound window",
    "unsupported_action": "Unsupported macOS desktop action",
    "editable_focus_required": "The macOS input requires a supported focused editable text field",
    "dispatch_interrupted": "The macOS window changed after input started",
}


class MacOSDesktopBackend:
    platform = "macos"
    input_keys = DESKTOP_KEYS
    input_key_chords = edit_key_chords("meta")
    extra_pointer_actions = ("right_click", "hover")
    pointer_modifiers = ("meta", "shift")
    drag_waypoints = True
    scroll_steps = True
    input_text = {
        "mode": "unicode_events_or_accessibility_selection", "unicode": True, "multiline": True, "tabs": True,
        "max_length": MAX_LITERAL_TEXT, "length_unit": "utf16_code_units",
        "tab_and_newline_require_editable_selection": True,
        "unicode_event_grapheme_max_utf16": 20,
    }
    input_replace_text = {
        "mode": "focused_accessibility_value", "requires_focus": True, "readback": True,
        "multiline": True, "tabs": True, "max_length": MAX_LITERAL_TEXT, "length_unit": "utf16_code_units",
    }

    def __init__(self, executable: str | Path | None = None, *, spawn=None):
        self._configured = Path(executable).expanduser() if executable else None
        self._spawn = spawn or asyncio.create_subprocess_exec

    def _executable(self) -> Path | None:
        if self._configured is not None:
            return self._configured.resolve() if self._configured.is_file() else None
        app = Path(__file__).resolve().parents[1]
        for base in (app, app.parent):
            candidate = base / "tools" / "native-desktop" / _HELPER_NAME
            if candidate.is_file():
                return candidate
        return None

    async def _call(self, command: str, payload: dict | None = None):
        executable = self._executable()
        if executable is None:
            raise DesktopDispatchError("macOS desktop helper is missing")
        try:
            body = json.dumps(payload or {}, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise DesktopDispatchError("Invalid macOS desktop request") from exc

        mutates = command == "perform"
        owned = current_input.get() if mutates else None
        ordinal = None
        process = None
        if owned is not None:
            journal, envelope = owned
            journal.check(envelope)
            ordinal = journal.begin_subaction(envelope)
        argv, options = owned_process_args([str(executable), command], owned)
        try:
            async with asyncio.timeout(_TIMEOUTS[command]):
                process = await self._spawn(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    **options,
                )
                stdout, _ = await process.communicate(body)
        except TimeoutError as exc:
            raise DesktopDispatchError(
                "macOS desktop helper timed out", uncertain=mutates and process is not None
            ) from exc
        except OSError as exc:
            raise DesktopDispatchError(
                "macOS desktop helper failed", uncertain=mutates and process is not None
            ) from exc
        finally:
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                # The durable supervisor owns the helper's process group. It can
                # be orphaned if the supervisor is killed before its child.
                if owned is not None:
                    await asyncio.to_thread(journal._reap_children, envelope["device_key"])
                with suppress(TimeoutError):
                    await asyncio.wait_for(process.communicate(), 2.0)
        if owned is not None and ordinal is not None and process.returncode is not None:
            journal.end_subaction(envelope, ordinal, process.returncode)

        if process.returncode or len(stdout) > _MAX_REPLY_BYTES:
            raise DesktopDispatchError("Invalid macOS desktop helper response", uncertain=mutates)
        try:
            reply = json.loads(stdout)
        except (UnicodeError, ValueError) as exc:
            raise DesktopDispatchError("Invalid macOS desktop helper response", uncertain=mutates) from exc
        if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
            raise DesktopDispatchError("Invalid macOS desktop helper response", uncertain=mutates)
        if reply["ok"] is False:
            code = reply.get("error")
            known = isinstance(code, str) and code in _HELPER_ERRORS
            reason = _HELPER_ERRORS[code] if known else "macOS desktop helper rejected the request"
            raise DesktopDispatchError(
                reason, uncertain=mutates and (not known or code == "dispatch_interrupted"),
                input_settled=mutates and code == "dispatch_interrupted",
            )
        if "result" not in reply:
            raise DesktopDispatchError("Invalid macOS desktop helper response", uncertain=mutates)
        return reply["result"]

    async def readiness(self) -> dict:
        return await self._permission_status("readiness")

    async def request_permissions(self) -> dict:
        """Request consent only from the explicit user-facing setup command."""
        return await self._permission_status("request-access")

    async def _permission_status(self, command: str) -> dict:
        try:
            flags = await self._call(command)
            if not isinstance(flags, dict) or any(
                type(flags.get(key)) is not bool for key in ("screen_recording", "accessibility")
            ):
                raise DesktopDispatchError("Invalid macOS desktop readiness response")
        except DesktopDispatchError as exc:
            return {"ok": False, "status": "unavailable", "platform": self.platform, "reason": str(exc)}
        ready = flags["screen_recording"] and flags["accessibility"]
        reason = ""
        if not flags["screen_recording"]:
            reason = _HELPER_ERRORS["capture_permission"]
        elif not flags["accessibility"]:
            reason = _HELPER_ERRORS["input_permission"]
        return {
            "ok": ready, "status": "ready" if ready else "needs_setup", "platform": self.platform,
            "reason": reason, "screen_recording": flags["screen_recording"],
            "accessibility": flags["accessibility"],
        }

    async def foreground(self) -> DesktopWindow | None:
        value = await self._call("foreground")
        if value is None:
            return None
        try:
            bounds = tuple(float(item) for item in value["bounds"])
            identity = tuple(value[key] for key in ("app_id", "window_id", "process_instance"))
            if (
                len(bounds) != 4 or not all(map(math.isfinite, bounds))
                or bounds[2] <= bounds[0] or bounds[3] <= bounds[1]
                or any(not isinstance(item, str) or not item for item in identity)
                or type(value["pid"]) is not int or value["pid"] <= 0
            ):
                raise ValueError("invalid geometry or identity")
            return DesktopWindow(
                app_id=identity[0], pid=value["pid"], window_id=identity[1], bounds=bounds,
                title=str(value.get("title") or ""), process_instance=identity[2],
                owner_window_id=value.get("owner_window_id") if isinstance(value.get("owner_window_id"), str) else None,
            )
        except (TypeError, ValueError, KeyError, OverflowError) as exc:
            raise DesktopDispatchError("Invalid macOS desktop window response") from exc

    async def screenshot(self, window: DesktopWindow) -> bytes:
        return await self._screenshot(window, "screenshot")

    async def native_screenshot(self, window: DesktopWindow) -> bytes:
        return await self._screenshot(window, "screenshot-native")

    async def _screenshot(self, window: DesktopWindow, command: str) -> bytes:
        value = await self._call(command, {"window": asdict(window)})
        try:
            image = base64.b64decode(value, validate=True)
        except (TypeError, ValueError) as exc:
            raise DesktopDispatchError("Invalid macOS desktop screenshot response") from exc
        if not image.startswith(b"\x89PNG\r\n\x1a\n"):
            raise DesktopDispatchError("Invalid macOS desktop screenshot response")
        return image

    async def stream_frames(self, window: DesktopWindow) -> AsyncIterator[tuple[bytes, float]]:
        """Yield scoped ScreenCaptureKit frames in the host monotonic clock."""
        executable = self._executable()
        if executable is None:
            raise DesktopDispatchError("macOS desktop helper is missing")
        process = None
        try:
            body = json.dumps({"window": asdict(window)}, allow_nan=False).encode("utf-8")
            last_timestamp = monotonic()
            async with asyncio.timeout(_STREAM_READ_TIMEOUT_S):
                process = await self._spawn(
                    str(executable), "stream", stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    limit=_STREAM_HEADER_LIMIT,
                )
                process.stdin.write(body)
                await process.stdin.drain()
                process.stdin.close()
            while True:
                async with asyncio.timeout(_STREAM_READ_TIMEOUT_S):
                    parts = (await process.stdout.readline()).split()
                    if len(parts) == 2 and parts[0] == b"E":
                        code = parts[1].decode("ascii")
                        raise DesktopDispatchError(
                            _HELPER_ERRORS.get(code, "macOS desktop stream unavailable")
                        )
                    if not parts:
                        raise DesktopDispatchError("macOS desktop stream closed")
                    if len(parts) != 3 or parts[0] != b"F":
                        raise DesktopDispatchError("Invalid macOS desktop stream header")
                    size, timestamp = int(parts[1]), float(parts[2])
                    if not 8 <= size <= _MAX_STREAM_FRAME_BYTES:
                        raise DesktopDispatchError("Invalid macOS desktop stream frame size")
                    png = await process.stdout.readexactly(size)
                # Python's macOS monotonic clock and the Swift helper both use
                # mach_absolute_time. Reject an incompatible or regressing clock.
                if not math.isfinite(timestamp) or not last_timestamp < timestamp <= monotonic():
                    raise DesktopDispatchError("Invalid macOS desktop stream timestamp")
                if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise DesktopDispatchError("Invalid macOS desktop stream image")
                last_timestamp = timestamp
                yield png, timestamp
        except TimeoutError as exc:
            raise DesktopDispatchError("macOS desktop stream timed out") from exc
        except (OSError, ValueError, TypeError, asyncio.IncompleteReadError) as exc:
            raise DesktopDispatchError("Invalid macOS desktop stream response") from exc
        finally:
            if process is not None:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                # Drain an in-flight frame so async subprocess pipes can close.
                with suppress(TimeoutError, OSError):
                    await asyncio.wait_for(process.communicate(), 2.0)

    async def accessibility(self, window: DesktopWindow) -> list[dict] | None:
        value = await self._call("tree", {"window": asdict(window)})
        if value is None:
            return None
        if not isinstance(value, list) or any(not isinstance(node, dict) for node in value):
            raise DesktopDispatchError("Invalid macOS desktop accessibility response")
        return value

    async def perform(self, window: DesktopWindow, action: Action) -> None:
        command = action.model_dump(mode="json", exclude_none=True)
        if action.modifiers:
            command["modifiers"] = action.key_chord.split("+")[:-1]
        value = await self._call("perform", {
            "window": asdict(window), "action": command,
        })
        if value is not True:
            raise DesktopDispatchError("Invalid macOS desktop action acknowledgement", uncertain=True)
