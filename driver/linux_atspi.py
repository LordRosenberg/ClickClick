"""Use AT-SPI within one window using the desktop session's system Python."""

from __future__ import annotations

from contextlib import suppress
import json
import sys


_MAX_NODES = 512
_MAX_DEPTH = 32
_MAX_LABEL_LENGTH = 256
_MAX_EDITABLE_LENGTH = 65_536
_TEXT_ROLES = {"entry", "label", "paragraph", "static", "text"}


def _children(node):
    for index in range(min(node.childCount, _MAX_NODES)):
        child = node.getChildAtIndex(index)
        if child is not None:
            yield child


def _screen_bounds(node, api):
    with suppress(NotImplementedError):
        rect = node.queryComponent().getExtents(api.XY_SCREEN)
        if rect.width > 0 and rect.height > 0:
            return rect.x, rect.y, rect.x + rect.width, rect.y + rect.height
    return None


def _showing(state, api) -> bool:
    return state.contains(api.STATE_VISIBLE) and state.contains(api.STATE_SHOWING)


def _window_for_pid(api, pid: int, expected_bounds, *, active_edit_target: bool = False):
    desktop = api.Registry.getDesktop(0)
    if desktop is None:
        return None
    matches = []
    for app in _children(desktop):
        if app.get_process_id() != pid:
            continue
        for candidate in _children(app):
            state = candidate.getState()
            if not _showing(state, api) or (active_edit_target and not state.contains(api.STATE_ACTIVE)):
                continue
            reported = _screen_bounds(candidate, api)
            if reported in expected_bounds:
                matches.append(candidate)
                continue
            if active_edit_target and reported is not None:
                # Some providers include the title bar but omit the window
                # manager's resize shadow from the reported frame.
                client, outer = expected_bounds
                if (outer[0] <= reported[0] <= client[0] and outer[1] <= reported[1] <= client[1]
                        and client[2] <= reported[2] <= outer[2] and client[3] <= reported[3] <= outer[3]):
                    matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def read_tree(
    api, pid: int, client_bounds: tuple[int, int, int, int],
    frame_bounds: tuple[int, int, int, int] | None = None,
) -> list[dict]:
    # GTK may report the window manager's outer frame. Both rectangles are
    # exact native X11 geometry for this client, never approximate matches.
    root = _window_for_pid(api, pid, (client_bounds, frame_bounds or client_bounds))
    if root is None:
        return []
    visited = 0
    flags = {
        "enabled": api.STATE_ENABLED,
        "focusable": api.STATE_FOCUSABLE,
        "focused": api.STATE_FOCUSED,
        "selected": api.STATE_SELECTED,
        "checked": api.STATE_CHECKED,
        "checkable": api.STATE_CHECKABLE,
        "editable": api.STATE_EDITABLE,
    }

    def project(node, depth: int):
        nonlocal visited
        if visited >= _MAX_NODES or depth > _MAX_DEPTH:
            return None
        visited += 1
        state = node.getState()
        visible = _showing(state, api)
        bounds = _screen_bounds(node, api) if visible else None
        role = (node.getRoleName() or "unknown")[:_MAX_LABEL_LENGTH]
        normalized_role = role.casefold()
        private = "password" in normalized_role or "secure" in normalized_role
        result = {
            "class": role, "visible": visible, "bounds": bounds or [0, 0, 0, 0],
            "password": private, "children": [],
            **{name: state.contains(flag) for name, flag in flags.items()},
        }
        if private:
            return result
        if visible:
            name = (node.name or "")[:_MAX_LABEL_LENGTH]
            if normalized_role in _TEXT_ROLES:
                with suppress(NotImplementedError):
                    text = node.queryText()
                    value = text.getText(0, min(_MAX_LABEL_LENGTH, text.characterCount))
                    if value:
                        result["text"] = value[:_MAX_LABEL_LENGTH]
            if not result.get("text"):
                result["text"] = name
            elif name and name != result["text"]:
                result["desc"] = name
            with suppress(NotImplementedError):
                action = node.queryAction()
                result["clickable"] = any(
                    action.getName(index).casefold() in {"activate", "click", "press", "toggle"}
                    for index in range(min(16, action.nActions))
                )
            result["scrollable"] = normalized_role in {"scroll pane", "scroll bar"}
        for child in _children(node):
            if visited >= _MAX_NODES:
                break
            projected = project(child, depth + 1)
            if projected is not None:
                result["children"].append(projected)
        return result

    node = project(root, 0)
    return [node] if node is not None else []


def focused_editable(api, pid, bounds, *, paste=False):
    window = _window_for_pid(api, pid, bounds, active_edit_target=True)
    if window is None:
        return None
    visited = 0
    stack = [(window, 0)]
    fields = []
    roles = {"entry", "text", "paragraph", "edit bar"}
    if paste:
        roles.update(("table cell", "table"))
    while stack:
        node, depth = stack.pop()
        visited += 1
        if visited > _MAX_NODES or depth > _MAX_DEPTH:
            return None
        state = node.getState()
        if not _showing(state, api):
            continue
        role = node.getRoleName().casefold()
        if ((role in roles or role == "document frame") and node != window
                and state.contains(api.STATE_FOCUSED) and state.contains(api.STATE_EDITABLE)
                and state.contains(api.STATE_ENABLED) and node.get_process_id() == pid):
            if role == "document frame":
                # Drawing documents can expose hundreds of static shapes alongside
                # the active text object. Follow the single selected object only.
                with suppress(NotImplementedError, AttributeError):
                    selection = node.querySelection()
                    if selection.nSelectedChildren == 1:
                        selected = selection.getSelectedChild(0)
                        if selected is not None and selected.get_parent() == node:
                            stack.append((selected, depth + 1))
                            continue
            elif role == "paragraph":
                # Some editors leave STATE_FOCUSED on the last paragraph after
                # exiting text edit mode. A live caret distinguishes those states.
                with suppress(NotImplementedError, AttributeError):
                    text = node.queryText()
                    if 0 <= text.caretOffset <= text.characterCount:
                        fields.append(node)
            else:
                fields.append(node)
        # Virtual spreadsheet tables advertise all rows/columns as children.
        # The focused editable table itself is the clipboard target.
        if role == "table" and state.contains(api.STATE_MANAGES_DESCENDANTS):
            continue
        if role in {"menu", "menu bar"}:
            continue
        if node.childCount > _MAX_NODES:
            return None
        stack.extend((child, depth + 1) for child in _children(node))
    if len(fields) != 1:
        return None
    return fields[0]


def focused_editable_token(api, pid, bounds):
    """Identify a focused control without reading its text or exposing its bus path."""
    from hashlib import sha256

    field = focused_editable(api, pid, bounds)
    path = getattr(field, "path", None)
    if isinstance(path, str) and path.startswith("/") and path != "/":
        return sha256(path.encode()).hexdigest()
    return None


def focused_paste_editor(api, pid, client_bounds, frame_bounds):
    field = focused_editable(api, pid, (client_bounds, frame_bounds), paste=True)
    return field is not None


def replace_focused_value(api, pid: int, client_bounds, frame_bounds, value: str, target_still_active=None) -> str:
    bounds = (client_bounds, frame_bounds)
    field = focused_editable(api, pid, bounds)
    if field is None:
        return "editable_focus_required"
    try:
        editor = field.queryEditableText()
        text = field.queryText()
        if not isinstance(text.getText(0, min(1, text.characterCount)), str):
            return "editable_focus_required"
    except (NotImplementedError, AttributeError):
        return "editable_focus_required"
    if focused_editable(api, pid, bounds) != field or not field.getState().contains(api.STATE_FOCUSED):
        return "focus_changed"
    if target_still_active is not None and not target_still_active():
        return "focus_changed"
    try:
        if (editor.setTextContents(value) and focused_editable(api, pid, bounds) == field and text.getText(0, -1) == value
                and (target_still_active is None or target_still_active())):
            return "verified"
    except Exception:
        pass
    return "unknown"


def insert_focused_text(api, pid, client_bounds, frame_bounds, value, target_still_active) -> str:
    """Insert literal text without taking the clipboard or replacing the whole control."""
    bounds = (client_bounds, frame_bounds)
    field = focused_editable(api, pid, bounds)
    if field is None:
        return "editable_focus_required"

    def active():
        return target_still_active() and focused_editable(api, pid, bounds) == field

    def contents():
        count = text.characterCount
        if not 0 <= count <= _MAX_EDITABLE_LENGTH:
            raise ValueError("Unsupported editable text length")
        current = text.getText(0, count)
        if not isinstance(current, str) or len(current) != count:
            raise ValueError("Unsupported editable text offsets")
        return current

    def snapshot():
        current = contents()
        selection_count = text.getNSelections()
        if selection_count == 0:
            start = end = text.caretOffset
        elif selection_count == 1:
            start, end = sorted(text.getSelection(0))
        else:
            raise ValueError("Unsupported multiple selections")
        if not 0 <= start <= end <= len(current):
            raise ValueError("Invalid editable text range")
        return current, start, end

    try:
        text = field.queryText()
        editor = field.queryEditableText()
        before, start, end = snapshot()
        if len(before) + len(value) > _MAX_EDITABLE_LENGTH:
            return "editable_focus_required"
        if not active() or (before, start, end) != snapshot() or not target_still_active():
            return "focus_changed"
    except (AttributeError, NotImplementedError, TypeError, ValueError):
        return "editable_focus_required"

    try:
        # Insert first, so rejecting the insertion cannot erase the selection.
        # Only delete the original range after verifying the exact new content.
        if not editor.insertText(end, value, len(value.encode("utf-8"))):
            return "unknown"
        if not active() or contents() != before[:end] + value + before[end:]:
            return "unknown"
        if start != end:
            if not target_still_active() or not editor.deleteText(start, end):
                return "unknown"
        caret = start + len(value)
        expected = before[:start] + value + before[end:]
        if not active() or contents() != expected or not target_still_active():
            return "unknown"
        if text.caretOffset != caret or text.getNSelections() != 0:
            if not text.setCaretOffset(caret):
                return "unknown"
        if active() and snapshot() == (expected, caret, caret):
            return "verified"
    except Exception:
        pass
    return "unknown"


def main() -> int:
    try:
        import pyatspi
    except (ImportError, ValueError):
        return 2
    try:
        mode = sys.argv[10:]
        pid, left, top, right, bottom, f_left, f_top, f_right, f_bottom = map(int, sys.argv[1:10])
        client = (left, top, right, bottom)
        frame = (f_left, f_top, f_right, f_bottom)
        if len(mode) == 2 and mode[0] in {
            "replace-focused-value", "insert-focused-text", "probe-focused-paste", "probe-focused-identity",
        }:
            from Xlib.display import Display
            from linux_input_focus import active_edit_target

            target = json.loads(mode[1])
            connection = Display()
            try:
                def still_active():
                    actual = active_edit_target(connection)
                    return actual is not None and list(actual[:4]) == target and actual[4:] == (client, frame)

                if not still_active():
                    report = "focus_changed"
                elif mode[0] == "probe-focused-identity":
                    token = focused_editable_token(pyatspi, pid, (client, frame))
                    report = token if still_active() else None
                elif mode[0] == "probe-focused-paste":
                    report = "eligible" if focused_paste_editor(pyatspi, pid, client, frame) and still_active() else "editable_focus_required"
                else:
                    value = sys.stdin.buffer.read(16_385).decode("utf-8")
                    if not value or len(value) > 4096 or "\0" in value:
                        return 1
                    edit = insert_focused_text if mode[0] == "insert-focused-text" else replace_focused_value
                    report = edit(pyatspi, pid, client, frame, value, still_active)
            finally:
                connection.close()
        elif not mode:
            report = read_tree(pyatspi, pid, client, frame)
        else:
            return 1
    except Exception:
        # An app can disappear while AT-SPI is making D-Bus calls.
        return 1
    sys.stdout.write(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
