"""Native single-window capture and input on a local Linux Xorg session."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import contextmanager, suppress
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import time

from PIL import Image

from driver.desktop_input import (
    DESKTOP_KEYS, MAX_LITERAL_TEXT, X11_LITERAL_INPUT, edit_key_chords, literal_text_valid, short_ascii,
)
from driver.frame_stream import SerialDesktopCapture, paced_desktop_frames
from driver.linux_clipboard import paste_literal, prepare_x11_paste
from driver.linux_input_focus import active_edit_target, requires_editable_focus
from driver.native_desktop import DesktopDispatchError, DesktopWindow, RawNode, replace_through_worker
from shared.schemas import Action


_LOCAL_DISPLAY = re.compile(r"(?:unix)?:[0-9]+(?:\.[0-9]+)?\Z")
_FRAME_INTERVAL_S = 1 / 6
_TREE_TIMEOUT_S = 1.25
_INPUT_START_TIMEOUT_S = 1.0
_MAX_CAPTURE_PIXELS = 16_777_216
_POINTER_ACTIONS = {"tap", "tap_xy", "double_tap", "drag", "scroll", "right_click", "hover"}
_TREE_HELPER = Path(__file__).with_name("linux_atspi.py")
_X11_KEYS = {
    "enter": "Return", "delete": "BackSpace", "escape": "Escape", "tab": "Tab",
    "left": "Left", "right": "Right", "up": "Up", "down": "Down", "home": "Home",
    "end": "End", "page_up": "Page_Up", "page_down": "Page_Down",
}
_X11_MODIFIERS = {"ctrl": "Control_L", "shift": "Shift_L"}
_X11_CHORDS = edit_key_chords("ctrl")


def _process_instance(pid: int) -> tuple[str, str] | None:
    process = Path("/proc") / str(pid)
    try:
        if process.stat().st_uid != os.getuid():
            return None
        # Field 2 may contain spaces and parentheses. Field 22 is starttime.
        start = process.joinpath("stat").read_text(errors="replace").rsplit(")", 1)[1].split()[19]
        name = process.joinpath("exe").readlink().name
        if start.isdigit() and name and not name.endswith(" (deleted)"):
            return name, start
    except (OSError, IndexError):
        pass
    return None


class _X11:
    def __init__(self, display, constants, atoms, keysyms, resource):
        self.display = display
        self.x = constants
        self.atoms = atoms
        self.keysyms = keysyms
        self.resource = resource
        self.screen = display.screen()
        self.root = self.screen.root

    def verify_extensions(self) -> None:
        if not self.display.has_extension("XTEST"):
            raise DesktopDispatchError("linux_xtest_required")
        if not self.display.has_extension("X-Resource"):
            raise DesktopDispatchError("linux_xresource_1_2_required")
        version = self.display.res_query_version()
        if (version.server_major, version.server_minor) < (1, 2):
            raise DesktopDispatchError("linux_xresource_1_2_required")

    def verify_pixel_format(self) -> None:
        info = self.display.display.info
        depth = self.screen.root_depth
        formats = [fmt for fmt in info.pixmap_formats if fmt.depth == depth]
        visuals = [visual for layer in self.screen.allowed_depths for visual in layer.visuals
                   if visual.visual_id == self.screen.root_visual]
        if (depth != 24 or info.image_byte_order != self.x.LSBFirst
                or len(formats) != 1 or (formats[0].bits_per_pixel, formats[0].scanline_pad) != (32, 32)
                or len(visuals) != 1 or visuals[0].visual_class != self.x.TrueColor
                or (visuals[0].red_mask, visuals[0].green_mask, visuals[0].blue_mask)
                != (0xFF0000, 0x00FF00, 0x0000FF)):
            raise DesktopDispatchError("linux_x11_truecolor_24_required")

    @contextmanager
    def server_grab(self):
        # Validate window state and read pixels or enqueue a bounded input sequence
        # on the same connection, while other X clients cannot change the target.
        self.display.grab_server()
        try:
            yield
        finally:
            # A dead connection also releases its server grab. Preserve the
            # original operation result if cleanup detects the disconnect.
            with suppress(Exception):
                self.display.ungrab_server()
                self.display.flush()

    def _window(self, window: DesktopWindow):
        return self.display.create_resource_object("window", int(window.window_id))

    def _bounds(self, window, *, include_border: bool = False) -> tuple[int, int, int, int]:
        geometry = window.get_geometry()
        position = self.root.translate_coords(window, 0, 0)
        if not position.same_screen:
            raise DesktopDispatchError("linux_window_outside_display")
        border = geometry.border_width if include_border else 0
        return (position.x - border, position.y - border,
                position.x + geometry.width + border, position.y + geometry.height + border)

    def _owner_pid(self, window) -> int | None:
        if not self.display.has_extension("X-Resource"):
            return None
        mask = self.resource.LocalClientPIDMask
        reply = self.display.res_query_client_ids([{"client": window.id, "mask": mask}])
        candidates = [item.value[0] for item in reply.ids if item.spec.mask == mask and len(item.value) == 1]
        return candidates[0] if len(candidates) == 1 and candidates[0] > 0 else None

    def foreground(self) -> DesktopWindow | None:
        active_atom = self.display.intern_atom("_NET_ACTIVE_WINDOW", only_if_exists=True)
        if not active_atom:
            return None
        active = self.root.get_property(active_atom, self.atoms.WINDOW, 0, 1)
        if active is None or active.format != 32 or len(active.value) != 1 or not active.value[0]:
            return None
        handle = self.display.create_resource_object("window", int(active.value[0]))
        if handle.get_attributes().map_state != self.x.IsViewable:
            return None
        pid = self._owner_pid(handle)
        identity = _process_instance(pid) if pid is not None else None
        if identity is None:
            return None
        app_id, process_instance = identity
        left, top, right, bottom = bounds = self._bounds(handle)
        display_size = self.root.get_geometry()
        if (not (0 <= left < right <= display_size.width and 0 <= top < bottom <= display_size.height)
                or (right - left) * (bottom - top) > _MAX_CAPTURE_PIXELS):
            return None
        title = ""
        title_atom = self.display.intern_atom("_NET_WM_NAME", only_if_exists=True)
        utf8_atom = self.display.intern_atom("UTF8_STRING", only_if_exists=True)
        name = handle.get_property(title_atom, utf8_atom, 0, 128) if title_atom and utf8_atom else None
        encoding = "utf-8"
        if name is None:
            name = handle.get_property(self.atoms.WM_NAME, self.atoms.STRING, 0, 128)
            encoding = "latin-1"
        if name is not None and name.format == 8:
            title = bytes(name.value).decode(encoding, errors="replace")
        owner_id = self._transient_owner(handle, pid)
        return DesktopWindow(app_id, pid, str(handle.id), bounds, title, process_instance, owner_id)

    def _transient_owner(self, handle, pid: int) -> str | None:
        owner_id = None
        candidate = handle
        seen = {handle.id}
        # X11 transient properties are client-controlled. Verify the X server's
        # owning PID at every link before using them as a scope extension.
        for _ in range(8):
            owner = candidate.get_wm_transient_for()
            if owner is None or owner.id in seen or self._owner_pid(owner) != pid:
                break
            seen.add(owner.id)
            owner_id = str(owner.id)
            candidate = owner
        return owner_id

    def require_window(self, window: DesktopWindow) -> None:
        current = self.foreground()
        if current is None or not window.same_target(current) or current.bounds != window.bounds:
            raise DesktopDispatchError("linux_foreground_changed")

    def _top_level(self, handle):
        for _ in range(32):
            parent = handle.query_tree().parent
            if parent == self.root:
                return handle
            if not parent:
                break
            handle = parent
        raise DesktopDispatchError("linux_window_hierarchy_changed")

    def require_visible(self, window: DesktopWindow, *, for_input: bool = False) -> None:
        top_level = self._top_level(self._window(window))
        x1, y1, x2, y2 = window.bounds
        # XQueryTree returns children in bottom-to-top stacking order, including
        # override-redirect popup windows omitted by the window manager.
        for candidate in reversed(self.root.query_tree().children):
            if candidate == top_level:
                return
            state = candidate.get_attributes()
            if state.map_state != self.x.IsViewable or (state.win_class == self.x.InputOnly and not for_input):
                continue
            if (state.override_redirect and self._owner_pid(candidate) == window.pid
                    and self._transient_owner(candidate, window.pid) == window.window_id):
                continue
            a1, b1, a2, b2 = self._bounds(candidate, include_border=True)
            if max(x1, a1) < min(x2, a2) and max(y1, b1) < min(y2, b2):
                raise DesktopDispatchError("linux_target_occluded")
        raise DesktopDispatchError("linux_window_hierarchy_changed")

    def accessibility_frame(self, window: DesktopWindow) -> tuple[int, int, int, int]:
        with self.server_grab():
            self.require_window(window)
            top_level = self._top_level(self._window(window))
            return self._bounds(top_level, include_border=True)

    def require_focus(self, window: DesktopWindow) -> None:
        expected = self._window(window)
        focused = self.display.get_input_focus().focus
        for _ in range(32):
            if focused == expected:
                return
            if not hasattr(focused, "query_tree") or focused == self.root:
                break
            parent = focused.query_tree().parent
            if (parent == self.root and focused.get_attributes().override_redirect
                    and self._owner_pid(focused) == window.pid
                    and self._transient_owner(focused, window.pid) == window.window_id):
                return
            focused = parent
        raise DesktopDispatchError("linux_keyboard_focus_changed")

    def read_pixels(self, window: DesktopWindow) -> tuple[bytes, tuple[int, int], float]:
        self.verify_pixel_format()
        with self.server_grab():
            self.require_window(window)
            self.require_visible(window)
            left, top, right, bottom = map(int, window.bounds)
            size = right - left, bottom - top
            acquired_at = time.monotonic()
            image = self.root.get_image(left, top, *size, self.x.ZPixmap, 0xFFFFFFFF)
        if image is None or len(image.data) != size[0] * size[1] * 4:
            raise DesktopDispatchError("linux_capture_size_changed")
        return image.data, size, acquired_at

    def _point(self, window: DesktopWindow, x: float | None, y: float | None) -> tuple[int, int]:
        left, top, right, bottom = window.bounds
        if x is None or y is None or not (left <= x < right and top <= y < bottom):
            raise DesktopDispatchError("linux_point_outside_target")
        point = math.floor(x), math.floor(y)
        translated = self.root.translate_coords(self.root, *point)
        if translated.child != self._top_level(self._window(window)):
            raise DesktopDispatchError("linux_pointer_target_changed")
        return point

    def _pointer_events(self, window: DesktopWindow, action: Action) -> list[tuple[int, ...]]:
        start = self._point(window, action.x, action.y)
        move = (self.x.MotionNotify, 0, *start)
        if action.type == "hover":
            return [move]
        if action.type == "right_click":
            return [move, (self.x.ButtonPress, 3), (self.x.ButtonRelease, 3)]
        left_press = (self.x.ButtonPress, 1)
        left_release = (self.x.ButtonRelease, 1)
        if action.type == "drag":
            if action.hold_before_move or action.duration_ms:
                raise DesktopDispatchError("linux_timed_drag_unsupported")
            path = [self._point(window, x, y)
                    for x, y in (*(action.waypoints or ()), (action.x2, action.y2))]
            return [move, left_press, *((self.x.MotionNotify, 0, *point) for point in path), left_release]
        if action.type == "scroll":
            button = {"up": 4, "down": 5, "left": 6, "right": 7}.get(action.direction)
            if button is None:
                raise DesktopDispatchError("linux_scroll_direction_required")
            return [move, *([(self.x.ButtonPress, button), (self.x.ButtonRelease, button)]
                            * (action.scroll_steps or 1))]
        if action.modifiers:
            modifier = _X11_MODIFIERS[action.modifiers[0]]
            code = self.display.keysym_to_keycode(self.keysyms.string_to_keysym(modifier))
            if not code:
                raise DesktopDispatchError("linux_key_unsupported")
            return [move, (self.x.KeyPress, code), left_press, left_release, (self.x.KeyRelease, code)]
        return [move, *([left_press, left_release] * (2 if action.type == "double_tap" else 1))]

    def _keyboard_events(self, action: Action) -> list[tuple[int, ...]]:
        press, release = self.x.KeyPress, self.x.KeyRelease
        if action.type == "key":
            chord = action.key_chord
            if chord not in (_X11_CHORDS if action.modifiers else DESKTOP_KEYS):
                raise DesktopDispatchError("linux_key_unsupported")
            parts = chord.split("+")
            names = [*(_X11_MODIFIERS[name] for name in parts[:-1]), _X11_KEYS.get(parts[-1], parts[-1])]
            codes = [self.display.keysym_to_keycode(self.keysyms.string_to_keysym(name)) for name in names]
            if 0 in codes:
                raise DesktopDispatchError("linux_key_unsupported")
            return [*((press, code) for code in codes), *((release, code) for code in reversed(codes))]

        text = action.text or ""
        if not short_ascii(text):
            raise DesktopDispatchError("linux_type_requires_printable_ascii_up_to_512_chars")
        shift = self.display.keysym_to_keycode(self.keysyms.string_to_keysym("Shift_L"))
        events = []
        for char in text:
            mapping = next(((code, level) for code, level in self.display.keysym_to_keycodes(ord(char))
                            if level in (0, 1)), None)
            if mapping is None or (mapping[1] and not shift):
                raise DesktopDispatchError("linux_character_unavailable_in_keyboard_mapping")
            code, shifted = mapping
            if shifted:
                events.append((press, shift))
            events.extend(((press, code), (release, code)))
            if shifted:
                events.append((release, shift))
        return events

    def dispatch(self, window: DesktopWindow, action: Action, expires_at: float, expected_focus: int | None = None) -> None:
        self.verify_extensions()
        value = action.text or ""
        if action.type == "type" and not short_ascii(value):
            if not literal_text_valid(value, max_length=MAX_LITERAL_TEXT, length_unit="unicode_code_points"):
                raise DesktopDispatchError("linux_invalid_literal_text")

            def prepare_paste(focused):
                self.require_window(window)
                self.require_focus(window)
                self.require_visible(window, for_input=True)
                if time.monotonic() >= expires_at or (expected_focus is not None and focused.id != expected_focus):
                    return None
                return prepare_x11_paste(self.display, focused)

            status = paste_literal(self.display, value, prepare_paste)
            if status != "paste_dispatched":
                raise DesktopDispatchError(
                    f"linux_{status}", uncertain=status in {"paste_unknown", "paste_dispatch_uncertain"},
                    input_settled=status == "paste_unknown",
                )
            return
        with self.server_grab():
            self.require_window(window)
            self.require_focus(window)
            self.require_visible(window, for_input=True)
            if expected_focus is not None and self.display.get_input_focus().focus.id != expected_focus:
                raise DesktopDispatchError("desktop_input_context_changed")
            active = self.root.query_pointer().mask
            # Disallow held modifiers and buttons. Num Lock (usually Mod2) has
            # no effect on the non-keypad keycodes used below.
            if active & ((0xFF & ~self.x.Mod2Mask) | 0x1F00):
                raise DesktopDispatchError("linux_input_already_active")
            if action.type in _POINTER_ACTIONS:
                events = self._pointer_events(window, action)
            elif action.type in {"type", "key"}:
                events = self._keyboard_events(action)
                keymap = self.display.query_keymap()
                if any(keymap[code // 8] & (1 << (code % 8)) for kind, code in events if kind == self.x.KeyPress):
                    raise DesktopDispatchError("linux_key_already_pressed")
            else:
                raise DesktopDispatchError("linux_action_unsupported")
            if time.monotonic() >= expires_at:
                raise DesktopDispatchError("linux_input_start_expired")
            self._send(events)

    def _send(self, events: list[tuple[int, ...]]) -> None:
        errors = []
        down_to_up = {self.x.KeyPress: self.x.KeyRelease, self.x.ButtonPress: self.x.ButtonRelease}
        pressed = set()
        self.display.set_error_handler(lambda error, _request: errors.append(error) or True)
        try:
            for event, code, *point in events:
                if event in down_to_up:
                    pressed.add((down_to_up[event], code))
                if point:
                    self.display.xtest_fake_input(event, code, root=self.root, x=point[0], y=point[1])
                else:
                    self.display.xtest_fake_input(event, code)
                pressed.discard((event, code))
            self.display.sync()
            if errors:
                raise RuntimeError("XTEST request failed")
        except Exception as exc:
            # The server may have applied a prefix of the events. Release only
            # inputs this dispatch could still have held, and report uncertainty.
            if errors:
                pressed.update((down_to_up[event], code) for event, code, *_ in events if event in down_to_up)
            with suppress(Exception):
                for release, code in pressed:
                    self.display.xtest_fake_input(release, code)
                self.display.sync()
            raise DesktopDispatchError("linux_input_outcome_unknown", uncertain=True) from exc


class LinuxDesktopBackend:
    platform = "linux"
    snapshot_native_resolution = True
    unsupported_action_fields = ("drag.duration_ms",)
    input_keys = DESKTOP_KEYS
    input_key_chords = _X11_CHORDS
    extra_pointer_actions = ("right_click", "hover")
    pointer_modifiers = ("ctrl", "shift")
    drag_waypoints = True
    scroll_steps = True
    input_text = X11_LITERAL_INPUT
    input_replace_text = {
        "mode": "focused_accessibility_value", "requires_focus": True, "readback": True,
        "multiline": True, "tabs": True, "max_length": MAX_LITERAL_TEXT, "length_unit": "unicode_code_points",
    }

    def __init__(self):
        self._display_name = os.environ.get("DISPLAY", "")
        self._session_type = os.environ.get("XDG_SESSION_TYPE", "").casefold()
        self._serial_capture = SerialDesktopCapture()
        self._tree_import_missing = False

    @contextmanager
    def _connect(self):
        if sys.platform != "linux" or self._session_type == "wayland" or not _LOCAL_DISPLAY.fullmatch(self._display_name):
            raise DesktopDispatchError("linux_local_xorg_session_required")
        try:
            from Xlib import X, Xatom, XK, display, error
            from Xlib.ext import res
        except ImportError as exc:
            raise DesktopDispatchError("linux_python_xlib_required") from exc
        connection = None
        try:
            connection = display.Display(self._display_name)
            yield _X11(connection, X, Xatom, XK, res)
        except (error.DisplayError, error.ConnectionClosedError, error.XError, OSError) as exc:
            raise DesktopDispatchError("linux_x11_connection_or_window_unavailable") from exc
        finally:
            if connection is not None:
                with suppress(error.DisplayError, error.ConnectionClosedError, error.XError, OSError):
                    connection.close()

    async def readiness(self) -> dict:
        try:
            await asyncio.to_thread(self._check_readiness)
        except DesktopDispatchError as error:
            return {"status": "needs_setup", "reason": str(error)}
        return {"status": "ready", "session": "x11", "accessibility_optional": "at_spi"}

    def _check_readiness(self) -> None:
        with self._connect() as x11:
            x11.verify_extensions()
            x11.verify_pixel_format()

    async def foreground(self) -> DesktopWindow | None:
        return await asyncio.to_thread(self._foreground)

    def _foreground(self) -> DesktopWindow | None:
        with self._connect() as x11:
            return x11.foreground()

    async def screenshot(self, window: DesktopWindow) -> bytes:
        pixels, _ = await self._capture_once(window, compress_level=6)
        return pixels

    def stream_frames(self, window: DesktopWindow) -> AsyncIterator[tuple[bytes, float]]:
        return paced_desktop_frames(lambda: self._capture_once(window, compress_level=1), interval_s=_FRAME_INTERVAL_S)

    async def _capture_once(self, window: DesktopWindow, *, compress_level: int) -> tuple[bytes, float]:
        return await self._serial_capture.run(lambda: self._capture(window, compress_level))

    def _capture(self, window: DesktopWindow, compress_level: int) -> tuple[bytes, float]:
        with self._connect() as x11:
            pixels, size, acquired_at = x11.read_pixels(window)
        output = io.BytesIO()
        with Image.frombytes("RGB", size, pixels, "raw", "BGRX") as image:
            image.save(output, format="PNG", compress_level=compress_level)
        return output.getvalue(), acquired_at

    async def accessibility(self, window: DesktopWindow) -> list[RawNode] | None:
        if self._tree_import_missing:
            return None
        interpreter = Path(sys.executable) if importlib.util.find_spec("pyatspi") else Path("/usr/bin/python3")
        if not interpreter.is_file():
            return None
        try:
            frame = await asyncio.to_thread(self._accessibility_frame, window)
            process = await asyncio.create_subprocess_exec(
                str(interpreter), str(_TREE_HELPER), str(window.pid),
                *map(str, map(int, window.bounds)), *map(str, frame),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, "DISPLAY": self._display_name},
            )
            try:
                async with asyncio.timeout(_TREE_TIMEOUT_S):
                    output, _ = await process.communicate()
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.communicate()
            if process.returncode == 2:
                self._tree_import_missing = True
            if process.returncode or len(output) > 4 * 1024 * 1024:
                return None
            current = await self.foreground()
            if current is None or not current.same_target(window) or current.bounds != window.bounds:
                return None
            nodes = json.loads(output)
            return nodes if isinstance(nodes, list) else None
        except (DesktopDispatchError, OSError, TimeoutError, ValueError):
            return None

    def _accessibility_frame(self, window: DesktopWindow) -> tuple[int, int, int, int]:
        with self._connect() as x11:
            return x11.accessibility_frame(window)

    async def _x11_focus(self, window: DesktopWindow) -> str:
        def read_focus():
            with self._connect() as x11, x11.server_grab():
                x11.require_window(window)
                return str(getattr(x11.display.get_input_focus().focus, "id", 0))

        return await asyncio.to_thread(read_focus)

    async def _editable_focus(self, window: DesktopWindow) -> str | None:
        try:
            async with asyncio.timeout(0.6):
                target = await asyncio.to_thread(self._active_edit_target, window)
                token = await self._focused_worker(window, target, None, mode="probe-focused-identity")
            if isinstance(token, str) and re.fullmatch(r"[a-f0-9]{64}", token):
                return token
        except (DesktopDispatchError, OSError, TimeoutError):
            pass
        return None

    async def input_context(self, window: DesktopWindow) -> str:
        token = await self._editable_focus(window)
        base = await self._x11_focus(window)
        return f"{base}:{token}" if token else base

    async def perform_bound(self, window: DesktopWindow, action: Action, input_context: str | None) -> None:
        if input_context is None:
            raise DesktopDispatchError("desktop_input_context_changed")
        expected, _, editable = input_context.partition(":")
        if editable and requires_editable_focus(action) and await self._editable_focus(window) != editable:
            raise DesktopDispatchError("desktop_input_context_changed")
        if await self._x11_focus(window) != expected:
            raise DesktopDispatchError("desktop_input_context_changed")
        focus = int(expected) if action.type in {"type", "key", "replace_text"} else None
        await self.perform(window, action, expected_focus=focus)

    async def perform(self, window: DesktopWindow, action: Action, *, expected_focus: int | None = None) -> None:
        if action.type == "replace_text":
            await self._replace_focused_value(window, action.text or "", expected_focus)
            return
        if action.type == "type" and action.text and any(char in action.text for char in "\n\t"):
            target = await asyncio.to_thread(self._active_edit_target, window)
            if expected_focus is not None and target[1] != expected_focus:
                raise DesktopDispatchError("desktop_input_context_changed")
            status = await self._focused_worker(window, target, None)
            if status != "eligible":
                raise DesktopDispatchError("linux_atspi_editable_focus_unavailable")
            expected_focus = target[1]
        try:
            await asyncio.to_thread(
                self._perform, window, action, time.monotonic() + _INPUT_START_TIMEOUT_S, expected_focus,
            )
        except DesktopDispatchError as error:
            if str(error) != "linux_clipboard_occupied" or error.uncertain:
                raise
            target = await asyncio.to_thread(self._active_edit_target, window)
            if expected_focus is not None and target[1] != expected_focus:
                raise DesktopDispatchError("desktop_input_context_changed") from error
            status = await self._focused_worker(window, target, action.text, mode="insert-focused-text")
            if status == "verified":
                return
            if status == "focus_changed":
                raise DesktopDispatchError("linux_keyboard_focus_changed") from error
            if status == "editable_focus_required":
                raise
            raise DesktopDispatchError(
                "linux_insert_outcome_unknown", uncertain=True, input_settled=status == "unknown",
            ) from error

    def _active_edit_target(self, window: DesktopWindow):
        with self._connect() as x11:
            target = active_edit_target(x11.display)
            if (target is None or (str(target[0]), target[2], target[3], target[4]) !=
                    (window.window_id, window.pid, window.process_instance, window.bounds)):
                raise DesktopDispatchError("linux_keyboard_focus_changed")
            return target

    async def _focused_worker(self, window, target, value, *, mode=None):
        interpreter = Path(sys.executable) if importlib.util.find_spec("pyatspi") else Path("/usr/bin/python3")
        if self._tree_import_missing or not interpreter.is_file():
            raise DesktopDispatchError("linux_atspi_editable_focus_unavailable")
        mode = mode or ("replace-focused-value" if value is not None else "probe-focused-paste")
        return await replace_through_worker(
            [str(interpreter), str(_TREE_HELPER), str(window.pid), *map(str, target[4]),
             *map(str, target[5]), mode, json.dumps(target[:4])],
            value, platform="linux", display=self._display_name,
        )

    async def _replace_focused_value(self, window: DesktopWindow, value: str, expected_focus: int | None) -> None:
        if not literal_text_valid(value, max_length=MAX_LITERAL_TEXT, length_unit="unicode_code_points"):
            raise DesktopDispatchError("linux_invalid_literal_text")
        target = await asyncio.to_thread(self._active_edit_target, window)
        if expected_focus is not None and target[1] != expected_focus:
            raise DesktopDispatchError("desktop_input_context_changed")
        status = await self._focused_worker(window, target, value)
        if status == "verified":
            return
        if status == "focus_changed":
            raise DesktopDispatchError("linux_keyboard_focus_changed")
        if status == "editable_focus_required":
            raise DesktopDispatchError("linux_atspi_editable_focus_unavailable")
        raise DesktopDispatchError("linux_replace_outcome_unknown", uncertain=True, input_settled=status == "unknown")

    def _perform(self, window: DesktopWindow, action: Action, expires_at: float, expected_focus: int | None) -> None:
        with self._connect() as x11:
            x11.dispatch(window, action, expires_at, expected_focus)
