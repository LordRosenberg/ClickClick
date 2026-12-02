"""Geometry shared by native mobile transports, in captured-frame pixels."""

from __future__ import annotations

from typing import Any

from shared.schemas import Action, CanonicalUI


def resolve_xy(action: Action, ui: CanonicalUI | None) -> tuple[float | None, float | None]:
    if action.x is not None and action.y is not None:
        return action.x, action.y
    if action.index is None or ui is None:
        return None, None
    element = next((e for e in ui.elements if e.index == action.index), None)
    if element is None or len(element.bounds) != 4:
        return None, None
    x1, y1, x2, y2 = element.bounds
    return (x1 + x2) / 2, (y1 + y2) / 2


def viewport(geometry: Any, ui: CanonicalUI | None) -> tuple[int, int] | None:
    if geometry is not None:
        width = int(getattr(geometry, "device_width", 0) or 0)
        height = int(getattr(geometry, "device_height", 0) or 0)
        if width > 0 and height > 0:
            return width, height
        if isinstance(geometry, (list, tuple)) and len(geometry) == 2:
            width, height = int(geometry[0]), int(geometry[1])
            if width > 0 and height > 0:
                return width, height
    candidates = []
    for element in ui.semantic_tree if ui else ():
        if element.depth > 1 and not element.window_wrapper:
            continue
        if len(element.bounds) != 4:
            continue
        x1, y1, x2, y2 = (int(v) for v in element.bounds)
        width, height = x2 - x1, y2 - y1
        if width > 0 and height > 0:
            candidates.append((width * height, width, height))
    if not candidates:
        return None
    _, width, height = max(candidates)
    return width, height


def scroll_coords(direction: str, size: tuple[int, int] | None):
    if size is None:
        return None
    width, height = size
    cx, cy = width / 2, height / 2
    delta = min(width, height) * 0.4
    if direction == "up":
        return cx, cy - delta / 2, cx, cy + delta / 2
    if direction == "down":
        return cx, cy + delta / 2, cx, cy - delta / 2
    if direction == "left":
        return cx - delta / 2, cy, cx + delta / 2, cy
    return cx + delta / 2, cy, cx - delta / 2, cy


IOS_CAPABILITIES = {
    "platform": "ios",
    "native_node_click": False,
    "live_preview": False,
    "actions": [
        "tap",
        "tap_xy",
        "double_tap",
        "long_press",
        "scroll",
        "swipe",
        "drag",
        "type",
        "replace_text",
        "launch",
        "home",
        "sleep",
        "key",
    ],
    "keys": ["home", "enter", "delete"],
    # Stock WDA tree data cannot authorize mutation by a model-visible index.
    "unsupported": ["back", "drag.hold_before_move", "replace_text.index", "skill_authorized_action"],
}
