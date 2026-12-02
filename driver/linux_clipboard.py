"""A bounded temporary X11 clipboard for literal desktop input."""


def paste_literal(connection, text, prepare_paste):
    """Return a fixed status describing this one paste attempt.

    This function is also embedded in OSWorld's fixed guest-input program.
    It never claims an existing clipboard selection and serves text only to
    the focused window's X client. No keyboard event represents the text.
    """
    from select import select
    from time import monotonic
    from Xlib import X, Xatom, protocol

    root = connection.screen().root
    clipboard = connection.intern_atom("CLIPBOARD")
    targets = connection.intern_atom("TARGETS")
    formats = {
        connection.intern_atom(name): text.encode("utf-8")
        for name in ("UTF8_STRING", "text/plain;charset=utf-8", "text/plain")
    }
    try:
        formats[Xatom.STRING] = text.encode("latin-1")
    except UnicodeEncodeError:
        pass
    owner = None
    attempted = False
    chord_sent = False
    try:
        connection.grab_server()
        try:
            focused = connection.get_input_focus().focus
            if not hasattr(focused, "query_tree") or focused == root:
                return "paste_focus_unavailable"
            try:
                send_paste = prepare_paste(focused)
            except Exception:
                return "paste_input_rejected"
            if send_paste is None:
                return "paste_input_rejected"
            if connection.get_selection_owner(clipboard) != X.NONE:
                return "clipboard_occupied"
            owner = root.create_window(-1, -1, 1, 1, 0, X.CopyFromParent, X.InputOnly)
            owner.set_selection_owner(clipboard, X.CurrentTime)
            if connection.get_selection_owner(clipboard) != owner:
                return "clipboard_unavailable"
            if connection.get_input_focus().focus != focused:
                return "paste_focus_unavailable"
            attempted = True
            send_paste()
            chord_sent = True
        finally:
            connection.ungrab_server()
            connection.flush()
        client_mask = ~connection.display.info.resource_id_mask
        focused_client = focused.id & client_mask
        deadline = monotonic() + 1.0
        consumed_at = None
        while monotonic() < (consumed_at or deadline):
            if not connection.pending_events():
                remaining = (consumed_at or deadline) - monotonic()
                if remaining <= 0 or not select([connection.fileno()], [], [], remaining)[0]:
                    break
                continue
            event = connection.next_event()
            if event.type == X.SelectionClear:
                return "paste_unknown"
            if event.type != X.SelectionRequest:
                continue
            requestor = event.requestor
            if not hasattr(requestor, "id"):
                requestor = connection.create_resource_object("window", requestor)
            atom = event.property or event.target
            accepted = (
                event.selection == clipboard and requestor.id & client_mask == focused_client
                and connection.get_input_focus().focus == focused
            )
            if accepted and event.target == targets:
                requestor.change_property(atom, Xatom.ATOM, 32, [targets, *formats])
            elif accepted and event.target in formats:
                requestor.change_property(atom, event.target, 8, formats[event.target])
                if consumed_at is None:
                    consumed_at = min(deadline, monotonic() + 0.1)
            else:
                atom = X.NONE
            requestor.send_event(protocol.event.SelectionNotify(
                time=event.time, requestor=requestor, selection=event.selection,
                target=event.target, property=atom,
            ))
            connection.sync()
        return "paste_dispatched" if consumed_at is not None else "paste_unknown"
    except Exception:
        if not attempted:
            return "clipboard_unavailable"
        return "paste_unknown" if chord_sent else "paste_dispatch_uncertain"
    finally:
        if owner is not None:
            owner.destroy()
            connection.flush()


def prepare_x11_paste(connection, focused):
    """Refuse unavailable input before scheduling the single paste chord."""
    from Xlib import X, XK

    modifiers = connection.screen().root.query_pointer().mask
    if modifiers & ((0xFF & ~X.Mod2Mask) | 0x1F00):
        return None
    codes = [connection.keysym_to_keycode(XK.string_to_keysym(name)) for name in ("Control_L", "v")]
    if 0 in codes:
        return None
    keymap = connection.query_keymap()
    if any(keymap[code // 8] & (1 << (code % 8)) for code in codes):
        return None
    if connection.get_input_focus().focus != focused:
        return None
    return lambda: send_x11_paste(connection, codes)


def send_x11_paste(connection, codes):
    """Send just Ctrl+V on the same connection holding the X server grab."""
    from Xlib import X

    pressed = []
    try:
        for code in codes:
            pressed.append(code)
            connection.xtest_fake_input(X.KeyPress, code)
        for code in reversed(codes):
            connection.xtest_fake_input(X.KeyRelease, code)
            pressed.pop()
        connection.sync()
    finally:
        for code in reversed(pressed):
            connection.xtest_fake_input(X.KeyRelease, code)
        connection.flush()
