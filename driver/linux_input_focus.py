"""Verify an X11 keyboard target independently of AT-SPI."""


def requires_editable_focus(action):
    return action.type in {"type", "replace_text"} or (
        action.type == "key" and action.key_chord in {"delete", "ctrl+v", "ctrl+x", "ctrl+z", "ctrl+shift+z"}
    )


def x11_editable_focus_token(focused_editable_token):
    import pyatspi
    from Xlib.display import Display

    connection = Display()
    try:
        target = active_edit_target(connection)
        if target is not None:
            token = focused_editable_token(pyatspi, target[2], target[4:])
            if token is not None and active_edit_target(connection) == target:
                return token
        return None
    finally:
        connection.close()


def read_x11_foreground_tree(read_tree):
    import pyatspi
    from Xlib.display import Display

    connection = Display()
    try:
        target = active_edit_target(connection)
        if target is not None:
            nodes = read_tree(pyatspi, target[2], *target[4:])
            if active_edit_target(connection) == target:
                return nodes
        return None
    finally:
        connection.close()


def x11_input_context():
    """Return the identity and geometry of the active window and keyboard focus."""
    import hashlib
    from contextlib import suppress
    from pathlib import Path
    from Xlib import Xatom
    from Xlib.display import Display
    from Xlib.ext import res

    connection = Display()
    try:
        connection.grab_server()
        root = connection.screen().root
        atom = connection.intern_atom("_NET_ACTIVE_WINDOW", only_if_exists=True)
        if not atom:
            return None
        active = root.get_property(atom, Xatom.WINDOW, 0, 1)
        active_id = int(active.value[0]) if active is not None and len(active.value) else 0
        focus = connection.get_input_focus().focus
        focus_id = focus.id if hasattr(focus, "id") else int(focus)
        owner = None
        bounds = None
        if active_id:
            window = connection.create_resource_object("window", active_id)
            geometry = window.get_geometry()
            local = root.translate_coords(window, 0, 0)
            bounds = (local.x, local.y, geometry.width, geometry.height)
            if connection.has_extension("X-Resource"):
                with suppress(Exception):
                    mask = res.LocalClientPIDMask
                    reply = connection.res_query_client_ids([{"client": active_id, "mask": mask}])
                    pid = next(item.value[0] for item in reply.ids if item.spec.mask == mask and len(item.value) == 1)
                    started = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]
                    owner = (pid, started)
        return hashlib.sha256(repr((active_id, owner, bounds, focus_id)).encode()).hexdigest()
    finally:
        connection.ungrab_server()
        connection.close()


def active_edit_target(connection):
    from pathlib import Path
    from Xlib import X, Xatom
    from Xlib.ext import res

    root = connection.screen().root
    connection.grab_server()
    try:
        active_atom = connection.intern_atom("_NET_ACTIVE_WINDOW", only_if_exists=True)
        active = root.get_property(active_atom, Xatom.WINDOW, 0, 1) if active_atom else None
        if active is None or active.format != 32 or len(active.value) != 1 or not active.value[0]:
            return None
        window = connection.create_resource_object("window", int(active.value[0]))
        focus = connection.get_input_focus().focus
        if not hasattr(focus, "query_tree") or window.get_attributes().map_state != X.IsViewable:
            return None
        ancestor = focus
        for _ in range(32):
            if ancestor == window:
                break
            if not hasattr(ancestor, "query_tree") or ancestor == root:
                return None
            ancestor = ancestor.query_tree().parent
        else:
            return None

        def owner(handle):
            mask = res.LocalClientPIDMask
            reply = connection.res_query_client_ids([{"client": handle.id, "mask": mask}])
            candidates = [item.value[0] for item in reply.ids if item.spec.mask == mask and len(item.value) == 1]
            return candidates[0] if len(candidates) == 1 and candidates[0] > 0 else None

        pid = owner(window)
        if pid is None or owner(focus) != pid:
            return None
        instance = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]
        if not instance.isdigit():
            return None

        top = window
        for _ in range(32):
            parent = top.query_tree().parent
            if parent == root:
                break
            if not hasattr(parent, "query_tree"):
                return None
            top = parent
        else:
            return None

        def bounds(handle, include_border=False):
            position = root.translate_coords(handle, 0, 0)
            geometry = handle.get_geometry()
            if not position.same_screen:
                return None
            border = geometry.border_width if include_border else 0
            return (position.x - border, position.y - border, position.x + geometry.width + border,
                    position.y + geometry.height + border)

        client = bounds(window)
        frame = bounds(top, include_border=True)
        if client is None or frame is None:
            return None
        return window.id, focus.id, pid, instance, client, frame
    except Exception:
        return None
    finally:
        connection.ungrab_server()
        connection.flush()


def guest_focused_input(mode, focused_paste_editor, replace_focused_value, insert_focused_text, expected_context=None):
    import sys
    try:
        import pyatspi
        from Xlib.display import Display
        connection = Display()
    except Exception:
        return "editable_focus_unavailable"
    try:
        if not connection.has_extension("X-Resource"):
            return "editable_focus_unavailable"
        version = connection.res_query_version()
        if (version.server_major, version.server_minor) < (1, 2):
            return "editable_focus_unavailable"
        target = active_edit_target(connection)
        if target is None:
            return "editable_focus_required"
        if expected_context is not None and x11_input_context() != expected_context:
            return "focus_changed"
        _, _, pid, _, client_bounds, frame_bounds = target
        if mode == "paste":
            if focused_paste_editor(pyatspi, pid, client_bounds, frame_bounds) and active_edit_target(connection) == target:
                return f"eligible:{target[0]}:{target[1]}"
            return "editable_focus_required"
        value = sys.stdin.buffer.read(16_385).decode("utf-8")
        if not value or len(value) > 4096 or "\0" in value:
            return "invalid_literal_text"
        edit = insert_focused_text if mode == "insert" else replace_focused_value
        return edit(
            pyatspi, pid, client_bounds, frame_bounds, value,
            target_still_active=lambda: active_edit_target(connection) == target,
        )
    finally:
        connection.close()
