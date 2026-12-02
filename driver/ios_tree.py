"""Translate WDA JSON accessibility facts into the common normalizer input."""

from __future__ import annotations

import math


def native_bool(value):
    if value in (True, 1, "1", "true"):
        return True
    if value in (False, 0, "0", "false"):
        return False
    return None


def decode_tree(source: dict, *, pixels: tuple[int, int], points: tuple[float, float], focus=None):
    sx, sy = pixels[0] / points[0], pixels[1] / points[1]
    count = 0
    focus_candidates = []

    def visit(node, depth=0):
        nonlocal count
        count += 1
        if depth > 100 or count > 20000 or not isinstance(node, dict):
            raise ValueError("invalid or oversized WDA tree")
        kind = str(node.get("type") or "Other").removeprefix("XCUIElementType")
        rect = node.get("rect") or {}
        x, y, w, h = (float(rect.get(key, 0)) for key in ("x", "y", "width", "height"))
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w < 0 or h < 0:
            raise ValueError("invalid WDA rectangle")
        password = kind == "SecureTextField"
        editable = kind in {"TextField", "SecureTextField", "TextView", "SearchField"}
        states = {"editable": editable, "password": password}
        for native, canonical in [("isEnabled", "enabled"), ("isFocused", "focused")]:
            value = native_bool(node.get(native))
            if value is not None:
                states[canonical] = value
        result = {
            "class": kind,
            "text": "" if password else str(node.get("value") or ""),
            "contentDescription": str(node.get("label") or ""),
            "hint": str(node.get("placeholderValue") or ""),
            "resource_id": str(node.get("rawIdentifier") or ""),
            "bounds": [round(x * sx), round(y * sy), round((x + w) * sx), round((y + h) * sy)],
            "clickable": kind in {"Button", "Link", "Cell", "Switch", "CheckBox", "Tab"},
            **states,
            # WDA's stock JSON has no independently captured owner bundle or node UUID.
            "children": [visit(child, depth + 1) for child in node.get("children", [])],
        }
        visible = native_bool(node.get("isVisible"))
        if visible is not None:
            result["visible"] = visible
        if (
            focus
            and editable
            and visible is not False
            and focus.get("type") == kind
            and focus.get("rect") == rect
        ):
            focus_candidates.append(result)
        return result

    result = visit(source)
    if len(focus_candidates) == 1:
        focus_candidates[0]["focused"] = True
    return result
