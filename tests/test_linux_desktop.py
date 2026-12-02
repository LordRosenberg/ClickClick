"""Focused tests for X11 dispatch guards and optional AT-SPI evidence."""

from contextlib import contextmanager
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from driver.linux_atspi import focused_paste_editor, insert_focused_text, read_tree, replace_focused_value
from driver.linux_clipboard import paste_literal
from driver.linux_desktop import LinuxDesktopBackend, _X11
from driver.native_desktop import DesktopDispatchError, DesktopWindow
from shared.schemas import Action


WINDOW = DesktopWindow("demo", 12, "39", (100, 200, 130, 240), "Test", "9001")


def x11_for_test():
    root = Mock()
    root.query_pointer.return_value.mask = 0
    display = Mock()
    display.screen.return_value.root = root
    display.query_keymap.return_value = bytes(32)
    constants = SimpleNamespace(
        ZPixmap=2, KeyPress=2, KeyRelease=3, ButtonPress=4, ButtonRelease=5,
        MotionNotify=6, Mod2Mask=16,
    )
    keys = SimpleNamespace(string_to_keysym=lambda name: {"Shift_L": 10, "BackSpace": 11}[name])
    display.keysym_to_keycode.side_effect = lambda keysym: keysym
    display.keysym_to_keycodes.side_effect = lambda keysym: {97: [(38, 0)], 33: [(10, 1)]}.get(keysym, [])
    x11 = _X11(display, constants, None, keys, None)
    x11.verify_extensions = Mock()
    x11.verify_pixel_format = Mock()
    x11.require_window = Mock()
    x11.require_focus = Mock()
    x11.require_visible = Mock()
    return x11


@pytest.mark.parametrize("guard", ["require_window", "require_visible", "require_focus"])
def test_x11_rejects_input_when_a_target_guard_fails(guard):
    x11 = x11_for_test()
    getattr(x11, guard).side_effect = DesktopDispatchError(guard)

    with pytest.raises(DesktopDispatchError, match=guard) as info:
        x11.dispatch(WINDOW, Action(type="type", text="a"), float("inf"))

    assert not info.value.uncertain
    x11.display.xtest_fake_input.assert_not_called()
    x11.display.ungrab_server.assert_called_once()


def test_x11_validates_whole_ascii_text_before_dispatch_and_handles_shift():
    x11 = x11_for_test()
    with pytest.raises(DesktopDispatchError, match="invalid_literal_text"):
        x11.dispatch(WINDOW, Action(type="type", text="a\0"), float("inf"))
    with pytest.raises(DesktopDispatchError, match="keyboard_mapping"):
        x11.dispatch(WINDOW, Action(type="type", text="az"), float("inf"))
    with pytest.raises(DesktopDispatchError, match="start_expired"):
        x11.dispatch(WINDOW, Action(type="type", text="a!"), 0)
    x11.display.xtest_fake_input.assert_not_called()

    x11.display.keysym_to_keycode.return_value = 50
    x11.display.keysym_to_keycode.side_effect = None
    x11.dispatch(WINDOW, Action(type="type", text="a!"), float("inf"))
    assert [call.args for call in x11.display.xtest_fake_input.call_args_list] == [
        (2, 38), (3, 38), (2, 50), (2, 10), (3, 10), (3, 50),
    ]


@pytest.mark.parametrize("status, uncertain, settled", [
    ("clipboard_occupied", False, False),
    ("paste_unknown", True, True),
    ("paste_dispatch_uncertain", True, False),
])
def test_x11_multiline_paste_does_not_fall_back_to_typing(monkeypatch, status, uncertain, settled):
    x11 = x11_for_test()
    paste = Mock(return_value=status)
    monkeypatch.setattr("driver.linux_desktop.paste_literal", paste)
    text = "列1\t列2\nA\tB"
    with pytest.raises(DesktopDispatchError, match=status) as raised:
        x11.dispatch(WINDOW, Action(type="type", text=text), float("inf"))
    assert raised.value.uncertain is uncertain
    assert raised.value.input_settled is settled
    assert paste.call_args.args[:2] == (x11.display, text)
    x11.display.xtest_fake_input.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected_focus,insert", [
    ("linux_clipboard_occupied", 41, True),
    ("linux_clipboard_occupied", 42, False),
    ("linux_paste_unknown", 41, False),
])
async def test_linux_uses_native_insertion_only_after_a_confirmed_occupied_clipboard(
    monkeypatch, error, expected_focus, insert,
):
    backend = LinuxDesktopBackend()
    target = (39, 41, WINDOW.pid, WINDOW.process_instance, WINDOW.bounds, WINDOW.bounds)
    monkeypatch.setattr(backend, "_active_edit_target", Mock(return_value=target))
    monkeypatch.setattr(backend, "_perform", Mock(side_effect=DesktopDispatchError(
        error, uncertain=error == "linux_paste_unknown",
    )))
    worker = AsyncMock(return_value="verified")
    monkeypatch.setattr(backend, "_focused_worker", worker)
    action = Action(type="type", text="汉字🙂")
    if insert:
        await backend.perform(WINDOW, action, expected_focus=expected_focus)
        worker.assert_awaited_once_with(WINDOW, target, action.text, mode="insert-focused-text")
    else:
        with pytest.raises(DesktopDispatchError):
            await backend.perform(WINDOW, action, expected_focus=expected_focus)
        worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_linux_edit_input_checks_same_window_editor_when_available(monkeypatch):
    backend = LinuxDesktopBackend()
    focus = AsyncMock(return_value="a" * 64)
    dispatch = AsyncMock()
    monkeypatch.setattr(backend, "_editable_focus", focus)
    monkeypatch.setattr(backend, "_x11_focus", AsyncMock(return_value="41"))
    monkeypatch.setattr(backend, "perform", dispatch)
    binding = await backend.input_context(WINDOW)
    assert binding == f"41:{'a' * 64}"

    focus.return_value = "b" * 64
    text = Action(type="type", text="stale")
    with pytest.raises(DesktopDispatchError, match="desktop_input_context_changed"):
        await backend.perform_bound(WINDOW, text, binding)
    dispatch.assert_not_awaited()

    focus.return_value = None
    screenshot_only_binding = await backend.input_context(WINDOW)
    await backend.perform_bound(WINDOW, text, screenshot_only_binding)
    dispatch.assert_awaited_once_with(WINDOW, text, expected_focus=41)


@pytest.mark.parametrize("state", ["empty", "occupied", "preflight_rejected", "chord_error"])
def test_temporary_clipboard_serves_only_the_focused_x_client(monkeypatch, state):
    x = SimpleNamespace(NONE=0, CurrentTime=0, CopyFromParent=0, InputOnly=2,
                        SelectionClear=29, SelectionRequest=30)
    owner, other_app, focused, requestor, root, connection = (Mock() for _ in range(6))
    atoms = {"CLIPBOARD": 100, "TARGETS": 101, "UTF8_STRING": 102,
             "text/plain;charset=utf-8": 103, "text/plain": 104}
    notify = Mock(side_effect=lambda **kwargs: kwargs)
    monkeypatch.setitem(sys.modules, "Xlib", SimpleNamespace(
        X=x, Xatom=SimpleNamespace(ATOM=4, STRING=31), protocol=SimpleNamespace(
            event=SimpleNamespace(SelectionNotify=notify),
        ),
    ))
    monkeypatch.setattr("select.select", lambda *args: ([], [], []))
    focused.id, requestor.id, other_app.id = 0x500021, 0x500020, 0x600010
    connection.display.info.resource_id_mask = 0xFFFFF
    connection.screen.return_value.root = root
    connection.intern_atom.side_effect = atoms.__getitem__
    connection.get_input_focus.return_value.focus = focused
    root.create_window.return_value = owner
    connection.get_selection_owner.side_effect = [other_app] if state == "occupied" else [x.NONE, owner]
    events = [
        SimpleNamespace(type=30, requestor=other_app, selection=100, target=102, property=11, time=43),
        SimpleNamespace(type=30, requestor=requestor, selection=100, target=102, property=11, time=44),
    ]
    connection.pending_events.side_effect = lambda: len(events)
    connection.next_event.side_effect = lambda: events.pop(0)
    send = Mock(side_effect=OSError("connection failed") if state == "chord_error" else None)
    prepare = Mock(return_value=None if state == "preflight_rejected" else send)
    content = "列1\t列2\nA\tB"
    assert paste_literal(connection, content, prepare) == {
        "occupied": "clipboard_occupied", "empty": "paste_dispatched", "preflight_rejected": "paste_input_rejected",
        "chord_error": "paste_dispatch_uncertain",
    }[state]
    if state == "chord_error":
        owner.destroy.assert_called_once()
        send.assert_called_once_with()
        return
    if state != "empty":
        root.create_window.assert_not_called()
        send.assert_not_called()
        return
    other_app.change_property.assert_not_called()
    assert other_app.send_event.call_args.args[0]["property"] == x.NONE
    requestor.change_property.assert_called_once_with(11, 102, 8, content.encode("utf-8"))
    owner.destroy.assert_called_once()
    prepare.assert_called_once_with(focused)
    focused.get_wm_class.assert_not_called()
    send.assert_called_once_with()


def test_x11_partial_dispatch_releases_possible_down_key_and_reports_unknown():
    x11 = x11_for_test()
    x11.display.xtest_fake_input.side_effect = [None, OSError("disconnected"), None]

    with pytest.raises(DesktopDispatchError, match="outcome_unknown") as info:
        x11.dispatch(WINDOW, Action(type="type", text="a"), float("inf"))

    assert info.value.uncertain
    assert [call.args for call in x11.display.xtest_fake_input.call_args_list] == [(2, 38), (3, 38), (3, 38)]


def test_x11_acquires_only_target_pixels_while_it_holds_the_server_grab():
    x11 = x11_for_test()
    events = []

    @contextmanager
    def grab():
        events.append("grab")
        try:
            yield
        finally:
            events.append("ungrab")

    pixels = b"\0" * (30 * 40 * 4)
    x11.server_grab = grab
    x11.require_window.side_effect = lambda window: events.append("identity")
    x11.require_visible.side_effect = lambda window: events.append("visibility")
    x11.root.get_image.side_effect = lambda *args: events.append("pixels") or SimpleNamespace(data=pixels)

    assert x11.read_pixels(WINDOW)[:2] == (pixels, (30, 40))
    assert events == ["grab", "identity", "visibility", "pixels", "ungrab"]
    x11.root.get_image.assert_called_once_with(100, 200, 30, 40, 2, 0xFFFFFFFF)


@pytest.mark.parametrize("display, session", [(":3", "wayland"), ("external:0", "x11"), ("", "x11")])
async def test_linux_backend_requires_a_local_xorg_session(monkeypatch, display, session):
    monkeypatch.setattr("driver.linux_desktop.sys.platform", "linux")
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.setenv("XDG_SESSION_TYPE", session)
    assert await LinuxDesktopBackend().readiness() == {
        "status": "needs_setup", "reason": "linux_local_xorg_session_required",
    }


def tree_node(role, name, *, pid=0, bounds=WINDOW.bounds, children=()):
    left, top, right, bottom = bounds
    node = Mock()
    node.name = name
    node.childCount = len(children)
    node.getChildAtIndex.side_effect = children.__getitem__
    node.getRoleName.return_value = role
    node.getState.return_value.contains.side_effect = lambda flag: flag in {"VISIBLE", "SHOWING"}
    node.get_process_id.return_value = pid
    node.queryComponent.return_value.getExtents.return_value = SimpleNamespace(
        x=left, y=top, width=right - left, height=bottom - top,
    )
    node.queryAction.side_effect = NotImplementedError
    node.queryText.side_effect = NotImplementedError
    return node


def test_atspi_tree_binds_pid_and_exact_geometry_and_excludes_password_children():
    password = tree_node("password text", "secret", children=(tree_node("text", "secret child"),))
    target = tree_node("frame", "target", children=(password, tree_node("label", "visible label")))
    wrong_window = tree_node("frame", "wrong window", bounds=(120, 220, 160, 280))
    desktop = tree_node("desktop", "", children=(
        tree_node("app", "foreign", pid=13, children=(tree_node("frame", "wrong owner"),)),
        tree_node("app", "target", pid=WINDOW.pid, children=(wrong_window, target)),
    ))
    flags = ("VISIBLE", "SHOWING", "ENABLED", "FOCUSABLE", "FOCUSED", "SELECTED", "CHECKED", "CHECKABLE", "EDITABLE")
    api = SimpleNamespace(
        Registry=SimpleNamespace(getDesktop=lambda _index: desktop), XY_SCREEN=0,
        **{f"STATE_{name}": name for name in flags},
    )

    roots = read_tree(api, WINDOW.pid, WINDOW.bounds)

    assert len(roots) == 1 and roots[0]["text"] == "target"
    private, label = roots[0]["children"]
    assert private["password"] and private["children"] == [] and "text" not in private
    assert label["text"] == "visible label"
    password.queryText.assert_not_called()
    assert read_tree(api, WINDOW.pid, (0, 0, 1, 1)) == []


@pytest.mark.parametrize("role, readback_matches, status", [
    ("entry", True, "verified"),
    ("entry", False, "unknown"),
    ("password text", True, "editable_focus_required"),
])
def test_atspi_replaces_the_active_field_once_and_requires_exact_readback(role, readback_matches, status):
    edited = "新值\n下一行"
    field = tree_node(role, "editable", pid=WINDOW.pid)
    field.getState.return_value.contains.side_effect = lambda _flag: True
    field.queryText.side_effect = None
    value = field.queryText.return_value
    value.characterCount = 3
    value.getText.side_effect = ["o", edited if readback_matches else "old"]
    field.queryEditableText.return_value.setTextContents.return_value = True
    target = tree_node("frame", "target", bounds=(100, 185, 130, 240), children=(field,))
    target.getState.return_value.contains.side_effect = lambda _flag: True
    app = tree_node("app", "target", pid=WINDOW.pid, children=(target,))
    desktop = tree_node("desktop", "", children=(app,))
    flags = ("ACTIVE", "VISIBLE", "SHOWING", "FOCUSED", "ENABLED", "EDITABLE")
    api = SimpleNamespace(
        Registry=SimpleNamespace(getDesktop=lambda _index: desktop), XY_SCREEN=0,
        **{f"STATE_{name}": name for name in flags},
    )

    assert replace_focused_value(api, WINDOW.pid, WINDOW.bounds, (96, 180, 134, 244), edited) == status
    if role == "entry":
        field.queryEditableText.return_value.setTextContents.assert_called_once_with(edited)
    else:
        field.queryEditableText.assert_not_called()


@pytest.mark.parametrize("editable", [True, False])
def test_atspi_virtual_focused_grid_is_paste_only_and_never_enumerates_cells(editable):
    grid = tree_node("table", "Sheet1", pid=WINDOW.pid)
    grid.childCount = 1_073_741_824
    grid.getState.return_value.contains.side_effect = lambda flag: (
        flag in {"SHOWING", "VISIBLE", "FOCUSED", "ENABLED", "MANAGES_DESCENDANTS"}
        or (flag == "EDITABLE" and editable)
    )
    wrapper = tree_node("root pane", "", children=(grid,))
    wrapper.getState.return_value.contains.side_effect = lambda _flag: True
    target = tree_node("frame", "", children=(wrapper,))
    target.getState.return_value.contains.side_effect = lambda _flag: True
    app = tree_node("app", "target", pid=WINDOW.pid, children=(target,))
    desktop = tree_node("desktop", "", children=(app,))
    flags = ("ACTIVE", "VISIBLE", "SHOWING", "FOCUSED", "ENABLED", "EDITABLE", "MANAGES_DESCENDANTS")
    api = SimpleNamespace(
        Registry=SimpleNamespace(getDesktop=lambda _index: desktop), XY_SCREEN=0,
        **{f"STATE_{name}": name for name in flags},
    )
    assert focused_paste_editor(api, WINDOW.pid, WINDOW.bounds, WINDOW.bounds) is editable
    assert replace_focused_value(api, WINDOW.pid, WINDOW.bounds, WINDOW.bounds, "value") == "editable_focus_required"
    grid.getChildAtIndex.assert_not_called()


def test_atspi_draw_document_ignores_static_shapes_and_requires_a_live_caret():
    paragraph = tree_node("paragraph", "", pid=WINDOW.pid)
    paragraph.getState.return_value.contains.side_effect = lambda _flag: True
    paragraph.queryText.side_effect = None
    paragraph.queryText.return_value = SimpleNamespace(caretOffset=0, characterCount=0)
    shape = tree_node("panel", "", children=(paragraph,))
    doc = tree_node("document frame", "", pid=WINDOW.pid, children=(shape,))
    doc.childCount = 800
    doc.getState.return_value.contains.side_effect = lambda _flag: True
    doc.querySelection.return_value.nSelectedChildren = 1
    doc.querySelection.return_value.getSelectedChild.return_value = shape
    shape.get_parent.return_value = doc
    window = tree_node("frame", "", children=(doc,))
    window.getState.return_value.contains.side_effect = lambda _flag: True
    app = tree_node("app", "", pid=WINDOW.pid, children=(window,))
    desktop = tree_node("desktop", "", children=(app,))
    flags = ("ACTIVE", "VISIBLE", "SHOWING", "FOCUSED", "ENABLED", "EDITABLE")
    api = SimpleNamespace(Registry=SimpleNamespace(getDesktop=lambda _index: desktop), XY_SCREEN=0,
                          **{f"STATE_{name}": name for name in flags})

    assert focused_paste_editor(api, WINDOW.pid, WINDOW.bounds, WINDOW.bounds)
    paragraph.queryText.return_value.caretOffset = -1
    assert not focused_paste_editor(api, WINDOW.pid, WINDOW.bounds, WINDOW.bounds)
    doc.getChildAtIndex.assert_not_called()


@pytest.mark.parametrize("selected, lose_focus, corrupt_insert", [
    (False, False, False),
    (True, False, False),
    (True, True, False),
    (True, False, True),
])
def test_atspi_insertion_preserves_surrounding_text_and_does_not_retry(
    monkeypatch, selected, lose_focus, corrupt_insert,
):
    value = "多语言🙂"

    class Text:
        content = "甲旧内容尾"
        caretOffset = 1
        selection = (1, 4) if selected else None
        deletions = []
        inserts = []

        @property
        def characterCount(self):
            return len(self.content)

        def getText(self, start, end):
            return self.content[start:end]

        def getNSelections(self):
            return int(self.selection is not None)

        def getSelection(self, index):
            assert index == 0
            return self.selection

        def insertText(self, offset, literal, byte_length):
            self.inserts.append((offset, literal, byte_length))
            self.content = self.content[:offset] + (literal[:1] if corrupt_insert else literal) + self.content[offset:]
            return True

        def deleteText(self, start, end):
            self.deletions.append((start, end))
            self.content = self.content[:start] + self.content[end:]
            return True

        def setCaretOffset(self, offset):
            self.caretOffset = offset
            self.selection = None
            return True

    text = Text()
    field = SimpleNamespace(queryText=lambda: text, queryEditableText=lambda: text)
    monkeypatch.setattr("driver.linux_atspi.focused_editable", lambda *_args: field)

    status = insert_focused_text(None, WINDOW.pid, WINDOW.bounds, WINDOW.bounds, value,
                                 lambda: not (lose_focus and text.inserts))
    assert text.inserts == [(4 if selected else 1, value, len(value.encode("utf-8")))]
    if lose_focus or corrupt_insert:
        assert status == "unknown" and text.deletions == [] and "旧内容" in text.content
    else:
        assert status == "verified"
        assert text.deletions == ([(1, 4)] if selected else [])
        assert text.content == "甲" + value + ("尾" if selected else "旧内容尾")
        assert text.caretOffset == 1 + len(value) and text.selection is None
