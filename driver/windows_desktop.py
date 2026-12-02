"""Windows capture and input for an authorized window or interactive desktop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import ctypes as ct
from contextlib import contextmanager, suppress
from functools import partial
from hashlib import sha256
import importlib.util
import io
import json
import math
from pathlib import Path
import sys
import time

from PIL import ImageGrab
import psutil

from driver.desktop_input import DESKTOP_KEYS, MAX_LITERAL_TEXT, edit_key_chords, literal_text_valid
from driver.frame_stream import SerialDesktopCapture, paced_desktop_frames
from driver.native_desktop import DesktopDispatchError, DesktopDisplay, DesktopWindow, replace_through_worker
from driver.processes import background_process_kwargs
from shared.schemas import Action


_HANDLE = ct.c_void_p
_DWORD = ct.c_uint32
_LONG = ct.c_int32
_UPTR = ct.c_size_t
_BOOL = ct.c_int32
_MOVE_ABSOLUTE = 0x0001 | 0x4000 | 0x8000
_MOVE_NOCOALESCE = 0x2000
_LEFT_DOWN = 0x0002
_LEFT_UP = 0x0004
_RIGHT_DOWN = 0x0008
_RIGHT_UP = 0x0010
_WHEEL = 0x0800
_HWHEEL = 0x1000
_KEY_UP = 0x0002
_KEY_UNICODE = 0x0004
_KEY_EXTENDED = 0x0001
_MOUSE = 0
_KEYBOARD = 1
_VK = {
    "enter": 0x0D, "delete": 0x08, "escape": 0x1B, "tab": 0x09, "left": 0x25,
    "right": 0x27, "up": 0x26, "down": 0x28, "home": 0x24, "end": 0x23,
    "page_up": 0x21, "page_down": 0x22,
}
_VK_MODIFIERS = {"ctrl": 0x11, "shift": 0x10}
_EXTENDED_KEYS = {"left", "right", "up", "down", "home", "end", "page_up", "page_down"}
_UIA_TIMEOUT_S = 1.6
_STREAM_FRAME_INTERVAL_S = 1 / 6
_CF_UNICODETEXT = 13


class _Point(ct.Structure):
    _fields_ = [("x", _LONG), ("y", _LONG)]


class _Rect(ct.Structure):
    _fields_ = [("left", _LONG), ("top", _LONG), ("right", _LONG), ("bottom", _LONG)]

    def bounds(self) -> tuple[int, int, int, int]:
        return self.left, self.top, self.right, self.bottom


class _GuiThreadInfo(ct.Structure):
    _fields_ = [
        ("size", _DWORD), ("flags", _DWORD), ("active", _HANDLE), ("focus", _HANDLE),
        ("capture", _HANDLE), ("menu", _HANDLE), ("move", _HANDLE), ("caret", _HANDLE),
        ("caret_rect", _Rect),
    ]


class _MouseInput(ct.Structure):
    _fields_ = [
        ("x", _LONG), ("y", _LONG), ("data", _DWORD), ("flags", _DWORD),
        ("time", _DWORD), ("extra", _UPTR),
    ]


class _KeyInput(ct.Structure):
    _fields_ = [
        ("vk", ct.c_uint16), ("scan", ct.c_uint16), ("flags", _DWORD),
        ("time", _DWORD), ("extra", _UPTR),
    ]


class _InputData(ct.Union):
    # Mouse input is the largest native INPUT member on both x86 and x64.
    _fields_ = [("mouse", _MouseInput), ("key", _KeyInput)]


class _Input(ct.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("kind", _DWORD), ("data", _InputData)]


def _mouse(flags: int, *, x: int = 0, y: int = 0, data: int = 0) -> _Input:
    return _Input(_MOUSE, _InputData(mouse=_MouseInput(x, y, data, flags)))


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> _Input:
    return _Input(_KEYBOARD, _InputData(key=_KeyInput(vk, scan, flags)))


def _virtual_coordinate(pixel: int, origin: int, size: int) -> int:
    if size <= 0 or not origin <= pixel < origin + size:
        raise DesktopDispatchError("windows_point_outside_virtual_desktop")
    # Aim at the center of the pixel in SendInput's normalized address space.
    return ((2 * (pixel - origin) + 1) * 65536) // (2 * size)


def _intersects(a: tuple, b: tuple) -> bool:
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def _bind(dll, name, result, *arguments):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = arguments
    return fn


def windows_display() -> DesktopDisplay:
    """Use the logged-in session's authentication LUID and the current boot."""
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    advapi = ct.WinDLL("advapi32", use_last_error=True)
    current = _bind(kernel, "GetCurrentProcess", _HANDLE)
    close = _bind(kernel, "CloseHandle", _BOOL, _HANDLE)
    open_token = _bind(advapi, "OpenProcessToken", _BOOL, _HANDLE, _DWORD, ct.POINTER(_HANDLE))
    token_info = _bind(advapi, "GetTokenInformation", _BOOL, _HANDLE, ct.c_int, ct.c_void_p,
                       _DWORD, ct.POINTER(_DWORD))
    token = _HANDLE()
    if not open_token(current(), 0x0008, ct.byref(token)):  # TOKEN_QUERY
        raise ct.WinError(ct.get_last_error())
    try:
        # TOKEN_STATISTICS starts with TokenId followed by AuthenticationId.
        statistics = ct.create_string_buffer(64)
        size = _DWORD()
        if not token_info(token, 10, statistics, ct.sizeof(statistics), ct.byref(size)):
            raise ct.WinError(ct.get_last_error())
        if size.value < 16:
            raise ValueError("Windows token statistics are incomplete")
        authentication_id = statistics.raw[8:16].hex()
    finally:
        close(token)
    return DesktopDisplay(f"windows:{int(psutil.boot_time())}:{authentication_id}")


class _Win32:
    """Small, typed interface to the desktop Win32 APIs."""

    def __init__(self):
        user = ct.WinDLL("user32", use_last_error=True)
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        dwm = ct.WinDLL("dwmapi", use_last_error=True)
        self.get_thread_id = _bind(kernel, "GetCurrentThreadId", _DWORD)
        self.foreground_window = _bind(user, "GetForegroundWindow", _HANDLE)
        self.window_thread = _bind(user, "GetWindowThreadProcessId", _DWORD, _HANDLE, ct.POINTER(_DWORD))
        self.visible = _bind(user, "IsWindowVisible", _BOOL, _HANDLE)
        self.minimized = _bind(user, "IsIconic", _BOOL, _HANDLE)
        self.ancestor = _bind(user, "GetAncestor", _HANDLE, _HANDLE, _DWORD)
        self.window = _bind(user, "GetWindow", _HANDLE, _HANDLE, _DWORD)
        self.window_from_point = _bind(user, "WindowFromPoint", _HANDLE, _Point)
        self.monitor_from_point = _bind(user, "MonitorFromPoint", _HANDLE, _Point, _DWORD)
        self.window_title = _bind(user, "GetWindowTextW", ct.c_int, _HANDLE, ct.c_wchar_p, ct.c_int)
        self.window_attr = _bind(dwm, "DwmGetWindowAttribute", _LONG, _HANDLE, _DWORD, ct.c_void_p, _DWORD)
        self.set_dpi = _bind(user, "SetThreadDpiAwarenessContext", _HANDLE, _HANDLE)
        self.system_metric = _bind(user, "GetSystemMetrics", ct.c_int, ct.c_int)
        self.open_input_desktop = _bind(user, "OpenInputDesktop", _HANDLE, _DWORD, _BOOL, _DWORD)
        self.thread_desktop = _bind(user, "GetThreadDesktop", _HANDLE, _DWORD)
        self.close_desktop = _bind(user, "CloseDesktop", _BOOL, _HANDLE)
        self.object_info = _bind(
            user, "GetUserObjectInformationW", _BOOL, _HANDLE, ct.c_int, ct.c_void_p,
            _DWORD, ct.POINTER(_DWORD),
        )
        self.gui_thread_info = _bind(
            user, "GetGUIThreadInfo", _BOOL, _DWORD, ct.POINTER(_GuiThreadInfo),
        )
        self.key_state = _bind(user, "GetAsyncKeyState", ct.c_int16, ct.c_int)
        self.send_input = _bind(user, "SendInput", _DWORD, _DWORD, ct.POINTER(_Input), ct.c_int)
        self.create_window = _bind(
            user, "CreateWindowExW", _HANDLE, _DWORD, ct.c_wchar_p, ct.c_wchar_p, _DWORD,
            ct.c_int, ct.c_int, ct.c_int, ct.c_int, _HANDLE, _HANDLE, _HANDLE, ct.c_void_p,
        )
        self.destroy_window = _bind(user, "DestroyWindow", _BOOL, _HANDLE)
        self.clipboard_open = _bind(user, "OpenClipboard", _BOOL, _HANDLE)
        self.clipboard_close = _bind(user, "CloseClipboard", _BOOL)
        self.clipboard_empty = _bind(user, "EmptyClipboard", _BOOL)
        self.clipboard_count = _bind(user, "CountClipboardFormats", ct.c_int)
        self.clipboard_sequence = _bind(user, "GetClipboardSequenceNumber", _DWORD)
        self.clipboard_owner = _bind(user, "GetClipboardOwner", _HANDLE)
        self.clipboard_format = _bind(user, "RegisterClipboardFormatW", ct.c_uint, ct.c_wchar_p)
        self.clipboard_set = _bind(user, "SetClipboardData", _HANDLE, ct.c_uint, _HANDLE)
        self.global_allocate = _bind(kernel, "GlobalAlloc", _HANDLE, ct.c_uint, ct.c_size_t)
        self.global_lock = _bind(kernel, "GlobalLock", _HANDLE, _HANDLE)
        self.global_unlock = _bind(kernel, "GlobalUnlock", _BOOL, _HANDLE)
        self.global_free = _bind(kernel, "GlobalFree", _HANDLE, _HANDLE)

    @contextmanager
    def physical_pixels(self):
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 is a documented pseudo-handle.
        prior = self.set_dpi(_HANDLE(-4))
        if not prior:
            raise DesktopDispatchError("windows_physical_coordinates_unavailable")
        try:
            yield
        finally:
            self.set_dpi(prior)

    def _desktop_name(self, handle) -> str:
        if not handle:
            return ""
        name = ct.create_unicode_buffer(256)
        size = _DWORD()
        if not self.object_info(handle, 2, name, ct.sizeof(name), ct.byref(size)):
            return ""
        return name.value

    def same_input_desktop(self) -> bool:
        # Query the active input desktop. Secure or inaccessible desktops fail closed.
        desktop = self.open_input_desktop(0, False, 0x0001)
        if not desktop:
            return False
        try:
            current = self._desktop_name(self.thread_desktop(self.get_thread_id()))
            return bool(current) and current == self._desktop_name(desktop)
        finally:
            self.close_desktop(desktop)

    def pid(self, hwnd: int) -> int:
        pid = _DWORD()
        self.window_thread(hwnd, ct.byref(pid))
        return pid.value

    def usable(self, hwnd: int) -> bool:
        if not self.visible(hwnd) or self.minimized(hwnd):
            return False
        cloaked = _DWORD()
        # DWMWA_CLOAKED. Nonzero status means DWM could not report this attribute.
        result = self.window_attr(hwnd, 14, ct.byref(cloaked), ct.sizeof(cloaked))
        return result != 0 or not cloaked.value

    def bounds(self, hwnd: int) -> tuple[int, int, int, int] | None:
        rect = _Rect()
        # DWMWA_EXTENDED_FRAME_BOUNDS excludes invisible resize borders.
        if self.window_attr(hwnd, 9, ct.byref(rect), ct.sizeof(rect)) != 0:
            return None
        left, top, right, bottom = rect.bounds()
        return (left, top, right, bottom) if left < right and top < bottom else None

    def virtual_desktop(self) -> tuple[int, int, int, int]:
        # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN.
        return tuple(self.system_metric(index) for index in (76, 77, 78, 79))

    def point_on_monitor(self, x: int, y: int) -> bool:
        return bool(self.monitor_from_point(_Point(x, y), 0))

    def current_window(self) -> DesktopWindow | None:
        if not self.same_input_desktop():
            return None
        hwnd = self.foreground_window()
        if not hwnd or not self.usable(hwnd):
            return None
        pid = self.pid(hwnd)
        bounds = self.bounds(hwnd)
        if not pid or bounds is None:
            return None
        try:
            process = psutil.Process(pid)
            app_id = process.name().casefold()
            process_instance = str(process.create_time())
        except (OSError, psutil.Error):
            return None
        left, top, right, bottom = bounds
        x, y, width, height = self.virtual_desktop()
        crop = max(left, x), max(top, y), min(right, x + width), min(bottom, y + height)
        if not app_id or crop[0] >= crop[2] or crop[1] >= crop[3]:
            return None
        title = ct.create_unicode_buffer(257)
        self.window_title(hwnd, title, len(title))
        owner = self.ancestor(hwnd, 3)  # GA_ROOTOWNER
        owner_id = str(owner) if owner and owner != hwnd and self.pid(owner) == pid else None
        return DesktopWindow(app_id, pid, str(hwnd), crop, title.value, process_instance, owner_id)

    def belongs_to_window(self, candidate: int, window: DesktopWindow) -> bool:
        if candidate == int(window.window_id):
            return True
        # GA_ROOTOWNER admits owned popups from the same process only.
        return self.pid(candidate) == window.pid and self.ancestor(candidate, 3) == int(window.window_id)

    def assert_crop_visible(self, window: DesktopWindow) -> None:
        # GW_HWNDPREV walks higher windows in the Z-order. Any overlapping
        # unrelated window would place pixels outside the chosen window's scope.
        hwnd = int(window.window_id)
        visited = {hwnd}
        while hwnd := self.window(hwnd, 3):
            if hwnd in visited or len(visited) >= 512:
                raise DesktopDispatchError("windows_z_order_unavailable")
            visited.add(hwnd)
            if self.usable(hwnd) and not self.belongs_to_window(hwnd, window):
                bounds = self.bounds(hwnd)
                if bounds is None or _intersects(window.bounds, bounds):
                    raise DesktopDispatchError("windows_foreground_crop_is_occluded")

    def assert_hit(self, window: DesktopWindow, x: int, y: int) -> None:
        hit = self.window_from_point(_Point(x, y))
        root = self.ancestor(hit, 2) if hit else None  # GA_ROOT
        if not root or not self.belongs_to_window(root, window) or self.pid(hit) != window.pid:
            raise DesktopDispatchError("windows_pointer_would_leave_target")

    def assert_focus(self, window: DesktopWindow) -> int:
        thread = self.window_thread(int(window.window_id), None)
        info = _GuiThreadInfo()
        info.size = ct.sizeof(info)
        if not thread or not self.gui_thread_info(thread, ct.byref(info)) or not info.focus:
            raise DesktopDispatchError("windows_keyboard_focus_unavailable")
        root = self.ancestor(info.focus, 2)
        if not root or not self.belongs_to_window(root, window) or self.pid(info.focus) != window.pid:
            raise DesktopDispatchError("windows_keyboard_focus_changed")
        return int(info.focus)

    def send(self, events: list[_Input]) -> int:
        data = (_Input * len(events))(*events)
        return self.send_input(len(events), data, ct.sizeof(_Input))

    def _write_clipboard_data(self, format_id: int, data: bytes) -> None:
        handle = self.global_allocate(0x0002, len(data))  # GMEM_MOVEABLE
        if not handle:
            raise DesktopDispatchError("windows_literal_clipboard_unavailable")
        try:
            address = self.global_lock(handle)
            if not address:
                raise DesktopDispatchError("windows_literal_clipboard_unavailable")
            try:
                ct.memmove(address, data, len(data))
            finally:
                self.global_unlock(handle)
            if not self.clipboard_set(format_id, handle):
                raise DesktopDispatchError("windows_literal_clipboard_unavailable")
            handle = None  # Windows now owns this memory.
        finally:
            if handle is not None:
                self.global_free(handle)

    @contextmanager
    def temporary_clipboard(self, text: str):
        owner = self.create_window(0, "STATIC", None, 0, 0, 0, 0, 0, _HANDLE(-3), None, None, None)
        if not owner:
            raise DesktopDispatchError("windows_literal_clipboard_unavailable")
        sequence = None
        try:
            if not self.clipboard_open(owner):
                raise DesktopDispatchError("windows_literal_clipboard_occupied")
            try:
                ct.set_last_error(0)
                if self.clipboard_count() or self.clipboard_owner():
                    raise DesktopDispatchError("windows_literal_clipboard_occupied")
                if ct.get_last_error() or not self.clipboard_empty():
                    raise DesktopDispatchError("windows_literal_clipboard_unavailable")
                try:
                    exclusion = self.clipboard_format("ExcludeClipboardContentFromMonitorProcessing")
                    if not exclusion:
                        raise DesktopDispatchError("windows_literal_clipboard_unavailable")
                    self._write_clipboard_data(exclusion, bytes(4))
                    # CF_UNICODETEXT defines CRLF line endings and a NUL terminator.
                    text = text.replace("\r\n", "\n").replace("\n", "\r\n")
                    self._write_clipboard_data(_CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))
                finally:
                    sequence = self.clipboard_sequence()
            finally:
                self.clipboard_close()
            yield lambda: self.clipboard_sequence() == sequence and self.clipboard_owner() == owner
        finally:
            try:
                if sequence is not None:
                    self._clear_temporary_clipboard(owner)
            finally:
                self.destroy_window(owner)

    def _clear_temporary_clipboard(self, owner: int) -> None:
        for _ in range(8):
            if self.clipboard_owner() != owner:
                return
            if self.clipboard_open(owner):
                try:
                    # A reader can make Windows synthesize another format.
                    # An ownership change is what makes cleanup unsafe.
                    if self.clipboard_owner() == owner:
                        if not self.clipboard_empty():
                            break
                    return
                finally:
                    self.clipboard_close()
            time.sleep(0.015)
        raise DesktopDispatchError("windows_literal_clipboard_cleanup_uncertain", uncertain=True)


async def _read_uia(window: DesktopWindow) -> list[dict] | None:
    if importlib.util.find_spec("comtypes") is None:
        return None
    process = None
    try:
        async with asyncio.timeout(_UIA_TIMEOUT_S):
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-m", "driver.windows_uia", window.window_id, str(window.pid),
                cwd=Path(__file__).resolve().parents[1],
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                **background_process_kwargs(),
            )
            output, _ = await process.communicate()
    except TimeoutError:
        return None
    finally:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            # Drain the stdout pipe too, since a canceled reader may have
            # paused the pipe after filling its streaming buffer.
            with suppress(TimeoutError):
                await asyncio.wait_for(process.communicate(), 0.5)
    if process.returncode != 0 or len(output) > 512_000:
        return None
    try:
        nodes = json.loads(output)
    except (UnicodeError, ValueError):
        return None
    return nodes if isinstance(nodes, list) else None


async def _replace_uia(window: DesktopWindow, value: str) -> None:
    if importlib.util.find_spec("comtypes") is None:
        raise DesktopDispatchError("windows_uia_editable_focus_unavailable")
    if not literal_text_valid(value, max_length=MAX_LITERAL_TEXT, length_unit="utf16_code_units"):
        raise DesktopDispatchError("windows_invalid_unicode_input")
    status = await replace_through_worker(
        [sys.executable, "-B", "-m", "driver.windows_uia", window.window_id, str(window.pid), "replace-focused-value"],
        value, platform="windows", cwd=Path(__file__).resolve().parents[1],
    )
    if status == "verified":
        return
    if status == "focus_changed":
        raise DesktopDispatchError("windows_keyboard_focus_changed")
    if status == "editable_focus_required":
        raise DesktopDispatchError("windows_uia_editable_focus_unavailable")
    raise DesktopDispatchError("windows_replace_outcome_unknown", uncertain=True, input_settled=status == "unknown")


async def _probe_uia_paste(window: DesktopWindow) -> None:
    if importlib.util.find_spec("comtypes") is None:
        raise DesktopDispatchError("windows_uia_editable_focus_unavailable")
    status = await replace_through_worker(
        [sys.executable, "-B", "-m", "driver.windows_uia", window.window_id, str(window.pid), "probe-focused-paste"],
        None, platform="windows", cwd=Path(__file__).resolve().parents[1],
    )
    if status == "focus_changed":
        raise DesktopDispatchError("windows_keyboard_focus_changed")
    if status != "eligible":
        raise DesktopDispatchError("windows_uia_editable_focus_unavailable")


class WindowsBackend:
    platform = "windows"
    snapshot_native_resolution = True
    unsupported_action_fields = ("drag.duration_ms",)
    input_keys = DESKTOP_KEYS
    input_key_chords = edit_key_chords("ctrl")
    extra_pointer_actions = ("right_click", "hover")
    pointer_modifiers = ("ctrl", "shift")
    drag_waypoints = True
    scroll_steps = True
    input_text = {
        "mode": "unicode_events_or_temporary_clipboard", "unicode": True, "multiline": True, "tabs": True,
        "max_length": MAX_LITERAL_TEXT, "length_unit": "utf16_code_units",
        "clipboard_must_be_unowned": True,
        "tab_and_newline_require_editable_focus": True,
    }
    input_replace_text = {
        "mode": "focused_accessibility_value", "requires_focus": True, "readback": True,
        "multiline": True, "tabs": True, "max_length": MAX_LITERAL_TEXT, "length_unit": "utf16_code_units",
    }

    def __init__(self, *, native=None, tree_reader=_read_uia, display: DesktopDisplay | None = None):
        self._api = native if native is not None else _Win32()
        self._tree_reader = tree_reader
        self._capture_worker = SerialDesktopCapture()
        self.display = display

    async def readiness(self) -> dict:
        try:
            interactive = await asyncio.to_thread(self._interactive)
        except (DesktopDispatchError, OSError):
            interactive = False
        if not interactive:
            return {"status": "degraded", "reason": "windows_interactive_desktop_required"}
        return {"status": "ready"}

    def _interactive(self) -> bool:
        with self._api.physical_pixels():
            return self._api.same_input_desktop()

    async def foreground(self) -> DesktopWindow | None:
        return await asyncio.to_thread(self._foreground)

    def _foreground(self) -> DesktopWindow | None:
        with self._api.physical_pixels():
            if self.display is not None:
                return self._display_surface()
            return self._api.current_window()

    def _display_surface(self) -> DesktopWindow | None:
        if not self._api.same_input_desktop():
            return None
        left, top, width, height = self._api.virtual_desktop()
        if min(width, height) <= 0:
            return None
        return self.display.surface((left, top, left + width, top + height))

    def _is_display(self, window: DesktopWindow) -> bool:
        return self.display is not None and window.target == self.display.target

    def _assert_window(self, window: DesktopWindow) -> None:
        current = self._api.current_window()
        if current is None or not window.same_target(current) or window.bounds != current.bounds:
            raise DesktopDispatchError("windows_foreground_changed")

    def _assert_surface(self, window: DesktopWindow) -> None:
        if self._is_display(window):
            current = self._display_surface()
            if current is None or current.bounds != window.bounds:
                raise DesktopDispatchError("windows_desktop_geometry_changed")
        else:
            self._assert_window(window)
            self._api.assert_crop_visible(window)

    async def foreground_application(self, surface: DesktopWindow) -> DesktopWindow | None:
        with self._api.physical_pixels():
            self._assert_surface(surface)
            return self._api.current_window()

    def _display_context(self, surface: DesktopWindow) -> tuple[str, DesktopWindow | None, int]:
        self._assert_surface(surface)
        active = self._api.current_window()
        focus = 0
        if active is not None:
            with suppress(DesktopDispatchError):
                focus = self._api.assert_focus(active)
        identity = (active.target, active.bounds) if active else self._api.foreground_window()
        return sha256(repr((surface.bounds, identity, focus)).encode()).hexdigest(), active, focus

    async def input_context(self, window: DesktopWindow) -> str:
        with self._api.physical_pixels():
            if self._is_display(window):
                return self._display_context(window)[0]
            self._assert_window(window)
            try:
                return str(self._api.assert_focus(window))
            except DesktopDispatchError:
                return "0"

    async def perform_bound(self, window: DesktopWindow, action: Action, input_context: str | None) -> None:
        if self._is_display(window):
            if action.type in {"key", "type", "replace_text"}:
                with self._api.physical_pixels():
                    context, active, focus = self._display_context(window)
                if input_context != context or active is None or not focus:
                    raise DesktopDispatchError("desktop_input_context_changed")
                await self.perform(active, action, expected_focus=focus)
            else:
                self._perform_input_now(window, action, expected_context=input_context)
            return
        if input_context is None or await self.input_context(window) != input_context:
            raise DesktopDispatchError("desktop_input_context_changed")
        focus = int(input_context) if action.type in {"type", "key", "replace_text"} else None
        await self.perform(window, action, expected_focus=focus)

    async def screenshot(self, window: DesktopWindow) -> bytes:
        image, _ = await self._capture_once(window, compress_level=6)
        return image

    def stream_frames(self, window: DesktopWindow) -> AsyncIterator[tuple[bytes, float]]:
        """Sample the same visible window pixels throughout a task's stream."""
        capture = partial(self._capture_once, window, compress_level=1)
        return paced_desktop_frames(capture, interval_s=_STREAM_FRAME_INTERVAL_S)

    async def _capture_once(self, window: DesktopWindow, *, compress_level: int) -> tuple[bytes, float]:
        return await self._capture_worker.run(partial(self._capture, window, compress_level))

    def _capture(self, window: DesktopWindow, compress_level: int) -> tuple[bytes, float]:
        with self._api.physical_pixels():
            self._assert_surface(window)
            bbox = tuple(map(int, window.bounds))
            # A frame after an input fence must have started acquisition after
            # that fence. Timestamp before GDI and PNG encoding can queue work.
            captured_at = time.monotonic()
            with ImageGrab.grab(bbox=bbox, all_screens=True, include_layered_windows=True) as image:
                self._assert_surface(window)
                if image.size != (bbox[2] - bbox[0], bbox[3] - bbox[1]):
                    raise DesktopDispatchError("windows_screenshot_geometry_changed")
                output = io.BytesIO()
                image.save(output, format="PNG", compress_level=compress_level)
                return output.getvalue(), captured_at

    async def accessibility(self, window: DesktopWindow) -> list[dict] | None:
        try:
            if self._is_display(window):
                window = await self.foreground_application(window)
                if window is None:
                    return None
            return await self._tree_reader(window)
        except (DesktopDispatchError, OSError, ValueError):
            return None

    def _point(self, window: DesktopWindow, x: float | None, y: float | None) -> tuple[int, int]:
        if x is None or y is None or not math.isfinite(x) or not math.isfinite(y):
            raise DesktopDispatchError("windows_native_coordinates_required")
        left, top, right, bottom = window.bounds
        if not (left <= x < right and top <= y < bottom):
            raise DesktopDispatchError("windows_point_outside_target")
        return math.floor(x), math.floor(y)

    @staticmethod
    def _move(x: int, y: int, desktop: tuple[int, int, int, int], *, continuous: bool = False) -> _Input:
        left, top, width, height = desktop
        return _mouse(
            _MOVE_ABSOLUTE | (_MOVE_NOCOALESCE if continuous else 0), x=_virtual_coordinate(x, left, width),
            y=_virtual_coordinate(y, top, height),
        )

    def _pointer_events(
        self, window: DesktopWindow, action: Action, desktop: tuple[int, int, int, int],
    ) -> tuple[list[_Input], tuple[tuple[int, int], ...]]:
        x, y = action.x, action.y
        if action.type == "scroll" and x is None and y is None:
            left, top, right, bottom = window.bounds
            x, y = (left + right) / 2, (top + bottom) / 2
        start = self._point(window, x, y)
        events = [self._move(*start, desktop)]
        if action.type == "hover":
            return events, (start,)
        if action.type == "right_click":
            return [*events, _mouse(_RIGHT_DOWN), _mouse(_RIGHT_UP)], (start,)
        if action.type == "drag":
            if action.hold_before_move or action.duration_ms:
                raise DesktopDispatchError("windows_timed_drag_unsupported")
            path = tuple(self._point(window, x, y)
                         for x, y in (*(action.waypoints or ()), (action.x2, action.y2)))
            events.extend((
                _mouse(_LEFT_DOWN),
                *(self._move(*point, desktop, continuous=bool(action.waypoints)) for point in path),
                _mouse(_LEFT_UP),
            ))
            return events, (start, *path)
        if action.type == "scroll":
            if action.direction not in {"up", "down", "left", "right"}:
                raise DesktopDispatchError("windows_scroll_direction_required")
            flag = _HWHEEL if action.direction in {"left", "right"} else _WHEEL
            delta = -120 if action.direction in {"down", "left"} else 120
            return [*events, _mouse(flag, data=delta * (action.scroll_steps or 1))], (start,)
        if action.modifiers:
            modifier = _VK_MODIFIERS[action.modifiers[0]]
            return [*events, _key(modifier), _mouse(_LEFT_DOWN), _mouse(_LEFT_UP),
                    _key(modifier, flags=_KEY_UP)], (start,)
        clicks = 2 if action.type == "double_tap" else 1
        return [*events, *([_mouse(_LEFT_DOWN), _mouse(_LEFT_UP)] * clicks)], (start,)

    def _keyboard_events(self, action: Action) -> list[_Input]:
        if action.type == "key":
            modifiers = action.modifiers or ()
            if action.key_chord not in (self.input_key_chords if modifiers else self.input_keys):
                raise DesktopDispatchError("windows_key_unsupported")
            parts = action.key_chord.split("+")
            key_name = parts[-1]
            vk = ord(key_name.upper()) if len(key_name) == 1 else _VK[key_name]
            modifier_keys = [_VK_MODIFIERS[name] for name in parts[:-1]]
            flags = _KEY_EXTENDED if key_name in _EXTENDED_KEYS else 0
            if self._api.key_state(vk) & 0x8000:
                raise DesktopDispatchError("windows_key_already_pressed")
            return [
                *(_key(code) for code in modifier_keys),
                _key(vk, flags=flags), _key(vk, flags=flags | _KEY_UP),
                *(_key(code, flags=_KEY_UP) for code in reversed(modifier_keys)),
            ]
        if action.type == "type" and action.text:
            if any(char in action.text for char in "\n\t") or not literal_text_valid(
                action.text, max_length=MAX_LITERAL_TEXT, length_unit="utf16_code_units",
            ):
                raise DesktopDispatchError("windows_invalid_unicode_input")
            try:
                text = action.text.encode("utf-16-le")
            except UnicodeError as exc:
                raise DesktopDispatchError("windows_invalid_unicode_input") from exc
            events = []
            for index in range(0, len(text), 2):
                unit = int.from_bytes(text[index:index + 2], "little")
                events.extend((_key(scan=unit, flags=_KEY_UNICODE),
                               _key(scan=unit, flags=_KEY_UNICODE | _KEY_UP)))
            return events
        raise DesktopDispatchError("windows_keyboard_action_unsupported")

    async def perform(self, window: DesktopWindow, action: Action, *, expected_focus: int | None = None) -> None:
        if action.type == "replace_text":
            with self._api.physical_pixels():
                self._assert_window(window)
                self._api.assert_crop_visible(window)
                focused = self._api.assert_focus(window)
                if expected_focus is not None and focused != expected_focus:
                    raise DesktopDispatchError("desktop_input_context_changed")
                if any(self._api.key_state(code) & 0x8000 for code in (0x01, 0x02, 0x10, 0x11, 0x12, 0x5B, 0x5C)):
                    raise DesktopDispatchError("windows_input_already_active")
            await _replace_uia(window, action.text or "")
            return
        if action.type == "type" and action.text and any(char in action.text for char in "\n\t"):
            if not literal_text_valid(action.text, max_length=MAX_LITERAL_TEXT, length_unit="utf16_code_units"):
                raise DesktopDispatchError("windows_invalid_unicode_input")
            with self._api.physical_pixels():
                self._assert_window(window)
                self._api.assert_crop_visible(window)
                focused = self._api.assert_focus(window)
                if expected_focus is not None and focused != expected_focus:
                    raise DesktopDispatchError("desktop_input_context_changed")
            await _probe_uia_paste(window)
            with self._api.temporary_clipboard(action.text) as clipboard_owned:
                self._perform_input_now(
                    window, Action(type="key", key="v", modifiers=["ctrl"]),
                    expected_focus=focused, clipboard_owned=clipboard_owned,
                )
                await asyncio.sleep(0.35)
                if not clipboard_owned():
                    raise DesktopDispatchError("windows_literal_paste_outcome_unknown", uncertain=True)
            return
        self._perform_input_now(window, action, expected_focus=expected_focus)

    def _perform_input_now(self, window: DesktopWindow, action: Action, *, expected_focus=None,
                           clipboard_owned=None, expected_context=None) -> None:
        # Keep the final check and synchronous native mutation on this thread.
        # A cancelled coroutine must not leave a queued input job behind.
        with self._api.physical_pixels():
            full_display = self._is_display(window)
            if full_display:
                self._assert_surface(window)
            else:
                self._assert_window(window)
            if any(self._api.key_state(vk) & 0x8000 for vk in (0x01, 0x02, 0x10, 0x11, 0x12, 0x5B, 0x5C)):
                raise DesktopDispatchError("windows_input_already_active")
            desktop = None
            points = ()
            if action.type in {"tap", "tap_xy", "double_tap", "drag", "scroll", "right_click", "hover"}:
                desktop = self._api.virtual_desktop()
                events, points = self._pointer_events(window, action, desktop)
            elif action.type in {"key", "type"}:
                events = self._keyboard_events(action)
            else:
                raise DesktopDispatchError("windows_action_unsupported")
            self._assert_surface(window)
            if desktop is not None:
                if desktop != self._api.virtual_desktop():
                    raise DesktopDispatchError("windows_virtual_desktop_changed")
                for point in points:
                    if full_display:
                        if not self._api.point_on_monitor(*point):
                            raise DesktopDispatchError("windows_point_outside_monitor")
                    else:
                        self._api.assert_hit(window, *point)
            else:
                current_focus = self._api.assert_focus(window)
                if expected_focus is not None and current_focus != expected_focus:
                    raise DesktopDispatchError("windows_keyboard_focus_changed")
            if clipboard_owned is not None and not clipboard_owned():
                raise DesktopDispatchError("windows_literal_clipboard_changed")
            if full_display and self._display_context(window)[0] != expected_context:
                raise DesktopDispatchError("desktop_input_context_changed")
            # The destination must open the clipboard after this chord. A
            # concurrent copy can still win between this check and that read.
            count = self._api.send(events)
            if count == len(events):
                return
            if count == 0:
                raise DesktopDispatchError("windows_input_rejected")
            # A partial batch is never replayed. Best-effort release only an
            # input that this batch already pressed.
            self._release_partial(events[:count])
            raise DesktopDispatchError("windows_input_partially_dispatched", uncertain=True)

    def _release_partial(self, sent: list[_Input]) -> None:
        buttons_held = set()
        pressed = {}
        for event in sent:
            if event.kind == _MOUSE:
                for down, up in ((_LEFT_DOWN, _LEFT_UP), (_RIGHT_DOWN, _RIGHT_UP)):
                    if event.mouse.flags & down:
                        buttons_held.add(up)
                    if event.mouse.flags & up:
                        buttons_held.discard(up)
            if event.kind == _KEYBOARD:
                item = event.key
                identity = (item.vk, item.scan, item.flags & ~_KEY_UP)
                if item.flags & _KEY_UP:
                    pressed.pop(identity, None)
                else:
                    pressed[identity] = None
        if buttons_held:
            self._api.send([_mouse(flag) for flag in sorted(buttons_held)])
        if pressed:
            self._api.send([_key(vk, scan, flags | _KEY_UP) for vk, scan, flags in reversed(pressed)])
