"""Bounded UI Automation worker for a single selected Windows HWND."""

from __future__ import annotations

import ctypes
import json
import sys


_MAX_NODES = 240
_MAX_DEPTH = 14
_INTERACTIVE = {
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem", "MenuItem",
    "RadioButton", "Slider", "Spinner", "SplitButton", "TabItem", "TreeItem",
}
_SCROLLABLE = {"List", "DataGrid", "Table", "Tree", "Document", "ScrollBar", "Pane"}
_PROPERTY_NAMES = (
    "Name", "ControlType", "AutomationId", "BoundingRectangle", "ProcessId",
    "NativeWindowHandle", "IsOffscreen", "IsEnabled", "IsKeyboardFocusable",
    "HasKeyboardFocus", "IsPassword",
)


def dump_window(hwnd: int, pid: int) -> list[dict] | None:
    user = ctypes.WinDLL("user32")
    foreground = user.GetForegroundWindow
    foreground.restype, foreground.argtypes = ctypes.c_void_p, ()
    visible = user.IsWindowVisible
    visible.restype, visible.argtypes = ctypes.c_int32, (ctypes.c_void_p,)
    if foreground() != hwnd or not visible(hwnd):
        return None

    # A fresh worker creates the client on a non-UI MTA. Keep generated
    # wrappers in memory so an installed payload can be read-only.
    sys.coinit_flags = 0
    import comtypes.client

    comtypes.client.gen_dir = None
    uia = comtypes.client.GetModule("UIAutomationCore.dll")
    client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    request = client.CreateCacheRequest()
    request.TreeScope = uia.TreeScope_Element
    for name in _PROPERTY_NAMES:
        request.AddProperty(getattr(uia, f"UIA_{name}PropertyId"))
    names = {
        getattr(uia, key): key.removeprefix("UIA_").removesuffix("ControlTypeId")
        for key in dir(uia) if key.startswith("UIA_") and key.endswith("ControlTypeId")
    }
    root = client.ElementFromHandleBuildCache(hwnd, request)
    if not root or root.CachedProcessId != pid or int(root.CachedNativeWindowHandle) != hwnd:
        return None
    walker = client.ControlViewWalker
    visited = 0

    def read(elem, depth):
        nonlocal visited
        visited += 1
        if visited > _MAX_NODES or depth > _MAX_DEPTH:
            # A truncated snapshot is optional and must not be treated as a
            # complete tree by the shared observation policy.
            raise ValueError("UI Automation tree exceeds traversal bounds")
        native_handle = elem.CachedNativeWindowHandle
        if elem.CachedProcessId != pid or elem.CachedIsOffscreen or (
            native_handle and not visible(native_handle)
        ):
            return None
        native_rect = elem.CachedBoundingRectangle
        role = names.get(elem.CachedControlType, "Unknown")
        password = bool(elem.CachedIsPassword)
        enabled = bool(elem.CachedIsEnabled)
        node = {
            "class": f"windows.{role}",
            # UIA Name normally carries an accessible label. Do not request
            # ValuePattern or expose even the label for password controls.
            "text": "" if password else (elem.CachedName or "")[:320],
            "resource-id": "" if password else (elem.CachedAutomationId or "")[:160],
            "bounds": [native_rect.left, native_rect.top, native_rect.right, native_rect.bottom],
            "visible-to-user": True,
            "enabled": enabled,
            "focusable": bool(elem.CachedIsKeyboardFocusable),
            "focused": bool(elem.CachedHasKeyboardFocus),
            "clickable": enabled and role in _INTERACTIVE,
            "editable": enabled and role == "Edit",
            "scrollable": role in _SCROLLABLE,
            "password": password,
            "children": [],
        }
        child = walker.GetFirstChildElementBuildCache(elem, request)
        while child:
            node_or_none = read(child, depth + 1)
            if node_or_none is not None:
                node["children"].append(node_or_none)
            child = walker.GetNextSiblingElementBuildCache(child, request)
        return node

    node = read(root, 0)
    return [node] if node and foreground() == hwnd and visible(hwnd) else None


def replace_focused_value(hwnd: int, pid: int, text: str | None) -> str:
    user = ctypes.WinDLL("user32")
    foreground = user.GetForegroundWindow
    foreground.restype, foreground.argtypes = ctypes.c_void_p, ()
    if foreground() != hwnd:
        return "focus_changed"
    sys.coinit_flags = 0
    import comtypes.client

    comtypes.client.gen_dir = None
    uia = comtypes.client.GetModule("UIAutomationCore.dll")
    client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    root = client.ElementFromHandle(hwnd)
    if not root or root.CurrentProcessId != pid or int(root.CurrentNativeWindowHandle) != hwnd:
        return "focus_changed"

    field = client.GetFocusedElement()
    roles = {uia.UIA_EditControlTypeId}
    if text is None:
        roles.add(uia.UIA_DataItemControlTypeId)
    if (not field or field.CurrentProcessId != pid or field.CurrentControlType not in roles
            or not field.CurrentHasKeyboardFocus or field.CurrentIsPassword or field.CurrentIsOffscreen
            or not field.CurrentIsEnabled):
        return "editable_focus_required"
    ancestor = field
    for _ in range(32):
        if not ancestor or ancestor.CurrentProcessId != pid:
            return "focus_changed"
        if client.CompareElements(ancestor, root):
            break
        ancestor = client.RawViewWalker.GetParentElement(ancestor)
    else:
        return "focus_changed"
    try:
        pattern = field.GetCurrentPattern(uia.UIA_ValuePatternId).QueryInterface(uia.IUIAutomationValuePattern)
        if pattern.CurrentIsReadOnly:
            return "editable_focus_required"
        if text is not None and not isinstance(pattern.CurrentValue, str):
            return "editable_focus_required"
    except Exception:
        return "editable_focus_required"
    if foreground() != hwnd or not client.CompareElements(field, client.GetFocusedElement()):
        return "focus_changed"
    if text is None:
        return "eligible"
    try:
        pattern.SetValue(text)
        if (foreground() == hwnd and client.CompareElements(field, client.GetFocusedElement())
                and pattern.CurrentValue == text):
            return "verified"
    except Exception:
        pass
    return "unknown"


if __name__ == "__main__":
    try:
        handle, owner_pid = int(sys.argv[1]), int(sys.argv[2])
        if sys.argv[3:] == ["replace-focused-value"]:
            requested_text = sys.stdin.buffer.read(16_385).decode("utf-8")
            if not requested_text or len(requested_text.encode("utf-16-le")) > 8_192 or "\0" in requested_text:
                sys.exit(1)
            result = replace_focused_value(handle, owner_pid, requested_text)
        elif sys.argv[3:] == ["probe-focused-paste"]:
            result = replace_focused_value(handle, owner_pid, None)
        elif len(sys.argv) == 3:
            result = dump_window(handle, owner_pid)
        else:
            sys.exit(1)
        sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    except Exception:  # noqa: BLE001 - optional provider reports failure, not partial evidence
        sys.exit(1)
