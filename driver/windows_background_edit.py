"""Select and edit a native Windows Edit control without activating its window."""

from dataclasses import dataclass
import ctypes as ct

from driver.native_desktop import DesktopDispatchError, DesktopWindow
from driver.windows_desktop import _BOOL, _DWORD, _HANDLE, _Point, _Rect, _Win32, _bind


_EDIT_UNAVAILABLE = "windows_background_editable_focus_unavailable"
_EDIT_CHANGED = "windows_background_input_context_changed"
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_EM_GETSEL = 0x00B0
_EM_SETSEL = 0x00B1
_EM_REPLACESEL = 0x00C2
_EM_CHARFROMPOS = 0x00D7


@dataclass(frozen=True)
class EditSelection:
    hwnd: int
    bounds: tuple[int, int, int, int]
    caret: int


class WindowsBackgroundEdit:
    def __init__(self):
        self.api = _Win32()
        user = ct.WinDLL("user32", use_last_error=True)
        self.screen_to_client = _bind(user, "ScreenToClient", _BOOL, _HANDLE, ct.POINTER(_Point))
        self.to_control_dpi = _bind(user, "PhysicalToLogicalPointForPerMonitorDPI", _BOOL, _HANDLE, ct.POINTER(_Point))
        self.child_at = _bind(user, "ChildWindowFromPointEx", _HANDLE, _HANDLE, _Point, ct.c_uint)
        self.window_rect = _bind(user, "GetWindowRect", _BOOL, _HANDLE, ct.POINTER(_Rect))
        self.get_class_name = _bind(user, "GetClassNameW", ct.c_int, _HANDLE, ct.c_wchar_p, ct.c_int)
        self.get_style = _bind(user, "GetWindowLongW", ct.c_long, _HANDLE, ct.c_int)
        self.enabled = _bind(user, "IsWindowEnabled", _BOOL, _HANDLE)
        self.unicode = _bind(user, "IsWindowUnicode", _BOOL, _HANDLE)
        self.send_message = _bind(
            user, "SendMessageTimeoutW", ct.c_ssize_t, _HANDLE, ct.c_uint, ct.c_size_t,
            ct.c_ssize_t, ct.c_uint, ct.c_uint, ct.POINTER(ct.c_size_t),
        )

    def _message(self, hwnd, message, wparam=0, lparam=0, *, mutating=False):
        result = ct.c_size_t()
        # These system messages are below WM_USER and Windows marshals their buffers.
        # SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT bounds cross-process calls.
        if not self.send_message(hwnd, message, wparam, lparam, 0x23, 180, ct.byref(result)):
            raise DesktopDispatchError("windows_background_edit_message_failed", uncertain=mutating)
        return result.value

    def _bounds(self, window: DesktopWindow, hwnd: int) -> tuple[int, int, int, int] | None:
        root = int(window.window_id)
        name, rect = ct.create_unicode_buffer(128), _Rect()
        if not (
            hwnd != root and self.api.ancestor(hwnd, 2) == root and self.api.pid(hwnd) == window.pid
            and self.api.visible(hwnd) and self.enabled(hwnd) and self.unicode(hwnd)
            and self.get_class_name(hwnd, name, len(name)) and self.window_rect(hwnd, ct.byref(rect))
        ):
            return None
        classname = name.value.casefold()
        style = self.get_style(hwnd, -16)  # GWL_STYLE
        if not (classname == "edit" or classname.startswith("windowsforms10.edit.")):
            return None
        if not style & 0x40000000 or style & (0x20 | 0x800):  # WS_CHILD | ES_PASSWORD | ES_READONLY
            return None
        return rect.bounds()

    def _child_at_point(self, window: DesktopWindow, x: int, y: int) -> tuple[int, _Point]:
        hwnd = int(window.window_id)
        for _ in range(24):
            point = _Point(x, y)
            if not self.screen_to_client(hwnd, ct.byref(point)):
                break
            child = self.child_at(hwnd, point, 0x07)  # Skip invisible, disabled and transparent children.
            if child == hwnd:
                return hwnd, point
            if not child or self.api.pid(child) != window.pid:
                break
            hwnd = child
        raise DesktopDispatchError(_EDIT_UNAVAILABLE)

    def _selection(self, hwnd: int) -> tuple[int, int]:
        start, end = _DWORD(), _DWORD()
        self._message(hwnd, _EM_GETSEL, ct.addressof(start), ct.addressof(end))
        return start.value, end.value

    def select(self, window: DesktopWindow, x: int, y: int) -> EditSelection:
        with self.api.physical_pixels():
            hwnd, point = self._child_at_point(window, x, y)
            bounds = self._bounds(window, hwnd)
            origin, hit = _Point(x - point.x, y - point.y), _Point(x, y)
            if bounds is None or not (
                self.to_control_dpi(hwnd, ct.byref(origin)) and self.to_control_dpi(hwnd, ct.byref(hit))
            ):
                raise DesktopDispatchError(_EDIT_UNAVAILABLE)
            point = _Point(hit.x - origin.x, hit.y - origin.y)
            if not (0 <= point.x <= 32767 and 0 <= point.y <= 32767):
                raise DesktopDispatchError(_EDIT_UNAVAILABLE)
            length = self._message(hwnd, _WM_GETTEXTLENGTH)
            caret = self._message(hwnd, _EM_CHARFROMPOS, 0, point.x | (point.y << 16)) & 0xFFFF
            if caret > length or length >= 0xFFFF:
                raise DesktopDispatchError(_EDIT_UNAVAILABLE)
            if self._bounds(window, hwnd) != bounds:
                raise DesktopDispatchError(_EDIT_CHANGED)
            self._message(hwnd, _EM_SETSEL, caret, caret, mutating=True)
            try:
                if self._selection(hwnd) == (caret, caret):
                    return EditSelection(hwnd, bounds, caret)
            except DesktopDispatchError:
                pass  # The selection command has already been attempted.
            raise DesktopDispatchError("windows_background_caret_unverifiable", uncertain=True, input_settled=True)

    def _text(self, hwnd: int) -> str:
        size = self._message(hwnd, _WM_GETTEXTLENGTH)
        if size >= 0xFFFF:
            raise DesktopDispatchError(_EDIT_UNAVAILABLE)
        buffer = ct.create_unicode_buffer(size + 1)
        if self._message(hwnd, _WM_GETTEXT, len(buffer), ct.addressof(buffer)) != size:
            raise DesktopDispatchError(_EDIT_CHANGED)
        return buffer.value

    def insert(self, window: DesktopWindow, selection: EditSelection, text: str) -> EditSelection:
        hwnd, caret = selection.hwnd, selection.caret
        with self.api.physical_pixels():
            if self._bounds(window, hwnd) != selection.bounds or self._selection(hwnd) != (caret, caret):
                raise DesktopDispatchError(_EDIT_CHANGED)
            before = self._text(hwnd).encode("utf-16-le", errors="surrogatepass")
            payload = text.encode("utf-16-le")
            offset = caret * 2
            if offset > len(before) or self._selection(hwnd) != (caret, caret):
                raise DesktopDispatchError(_EDIT_CHANGED)
            buffer = ct.create_unicode_buffer(text)
            self._message(hwnd, _EM_REPLACESEL, 1, ct.addressof(buffer), mutating=True)
            expected = before[:offset] + payload + before[offset:]
            try:
                if self._bounds(window, hwnd) == selection.bounds:
                    after = self._text(hwnd).encode("utf-16-le", errors="surrogatepass")
                    next_caret = caret + len(payload) // 2
                    if after == expected and self._selection(hwnd) == (next_caret, next_caret):
                        return EditSelection(hwnd, selection.bounds, next_caret)
            except DesktopDispatchError:
                pass  # The insertion has already been attempted.
            raise DesktopDispatchError("windows_background_insert_unverifiable", uncertain=True, input_settled=True)
