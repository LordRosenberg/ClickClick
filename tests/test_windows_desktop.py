"""Mocked Windows adapter contracts and a read-only ABI smoke check."""

import asyncio
from contextlib import contextmanager
import ctypes
import io
import sys
import threading
import time

from PIL import Image
import pytest

from driver import windows_desktop as win
from driver.windows_uia import dump_window
from driver.native_desktop import DesktopDispatchError, DesktopDisplay, DesktopDriver, DesktopWindow
from driver.observation_deadline import ObservationStageError
from shared.schemas import Action


def _window(*, pid=30, window_id="100", bounds=(-1900, 50, -1500, 300), instance="1234"):
    return DesktopWindow("editor.exe", pid, window_id, bounds, "Owned fixture", instance)


class _Native:
    def __init__(self, window):
        self.window = window
        self.frames = []
        self.desktops = []
        self.hit = True
        self.focused = True
        self.sent = []
        self.partial = None

    @contextmanager
    def physical_pixels(self):
        yield

    def current_window(self):
        return self.frames.pop(0) if self.frames else self.window

    def same_input_desktop(self):
        return True

    def assert_crop_visible(self, window):
        pass

    def virtual_desktop(self):
        return self.desktops.pop(0) if self.desktops else (-1920, -100, 3840, 1180)

    def assert_hit(self, window, x, y):
        if not self.hit:
            raise DesktopDispatchError("windows_pointer_would_leave_target")

    def assert_focus(self, window):
        if not self.focused:
            raise DesktopDispatchError("windows_keyboard_focus_changed")

    def key_state(self, vk):
        return 0

    def send(self, inputs):
        self.sent.append(inputs)
        if self.partial is not None:
            count, self.partial = self.partial, None
            return count
        return len(inputs)


async def test_windows_display_crosses_windows_and_rejects_stale_actions(monkeypatch):
    class NativeDisplay(_Native):
        unlocked = True
        focus_id = 42
        on_monitor = True

        def same_input_desktop(self):
            return self.unlocked

        def assert_focus(self, window):
            super().assert_focus(window)
            return self.focus_id

        def point_on_monitor(self, x, y):
            return self.on_monitor

    native = NativeDisplay(_window())
    monkeypatch.setattr(native, "virtual_desktop", lambda: (-1920, -100, 800, 600))
    monkeypatch.setattr(win.ImageGrab, "grab", lambda **_: Image.new("RGB", (800, 600)))
    display = DesktopDisplay("windows-login")

    async def unavailable_tree(window):
        return None

    backend = win.WindowsBackend(native=native, display=display, tree_reader=unavailable_tree)
    driver = DesktopDriver(backend, display=display)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    surface = await backend.foreground()
    tree, _ = await driver.get_frame()
    assert tree["package"] == "editor.exe"
    assert tree["children"] == []
    assert tree["_capture"]["capabilities"]["foreground_app_verified"] is True
    assert tree["_capture"]["frame_geometry"] == [800, 600]
    # The second application is permitted by the full display grant even
    # though it does not belong to the current window's process.
    native.hit = False
    click = Action(type="tap_xy", x=300, y=210)
    assert (await driver.act(click)).success
    editor_tree, _ = await driver.get_frame()
    native.window = DesktopWindow("terminal.exe", 52, "200", native.window.bounds, "Terminal", "5678")
    native.focus_id = 100
    with pytest.raises(DesktopDispatchError, match="desktop_input_context_changed"):
        await backend.perform_bound(surface, Action(type="type", text="hello"),
                                    editor_tree["_capture"]["desktop_input_context"])
    stale = await driver.act(click)
    assert not stale.success and stale.detail["next_observation"] == "refresh_focus"
    assert len(native.sent) == 1
    assert (await backend.foreground()).target == surface.target
    assert (await driver.current_foreground_identity())["package"] == "terminal.exe"
    tree, _ = await driver.get_frame()
    assert tree["package"] == "terminal.exe"
    assert (await driver.act(Action(type="type", text="hello"))).success
    await driver.get_frame()
    native.on_monitor = False
    assert not (await driver.act(click)).success
    assert len(native.sent) == 2
    native.unlocked = False
    with pytest.raises(ObservationStageError):
        await driver.get_frame()


async def test_win_screenshot_only_contains_selected_physical_crop(monkeypatch):
    window = _window()
    calls = []

    def grab(**kwargs):
        calls.append(kwargs)
        return Image.new("RGB", (400, 250), (40, 90, 30))

    monkeypatch.setattr(win.ImageGrab, "grab", grab)
    backend = win.WindowsBackend(native=_Native(window))
    png = await backend.screenshot(window)
    assert calls == [{
        "bbox": window.bounds, "all_screens": True, "include_layered_windows": True,
    }]
    with Image.open(io.BytesIO(png)) as image:
        assert image.size == (400, 250)
        assert image.getpixel((0, 0)) == (40, 90, 30)


async def test_win_readiness_checks_input_desktop_independently_of_target():
    native = _Native(None)
    backend = win.WindowsBackend(native=native)
    assert await backend.foreground() is None
    assert await backend.readiness() == {"status": "ready"}


async def test_win_screenshot_drops_pixels_when_foreground_switches(monkeypatch):
    window = _window()
    native = _Native(window)
    native.frames = [window, _window(pid=31, window_id="200")]
    monkeypatch.setattr(win.ImageGrab, "grab", lambda **_: Image.new("RGB", (400, 250)))
    with pytest.raises(DesktopDispatchError, match="foreground_changed"):
        await win.WindowsBackend(native=native).screenshot(window)


async def test_win_stream_samples_fresh_window_pixels_and_stops_after_switch(monkeypatch):
    window = _window()
    native = _Native(window)
    colors = iter(("red", "blue", "green"))
    monkeypatch.setattr(win.ImageGrab, "grab", lambda **_: Image.new("RGB", (400, 250), next(colors)))
    backend = win.WindowsBackend(native=native)
    stream = backend.stream_frames(window)
    before = time.monotonic()
    try:
        first, first_time = await anext(stream)
        second, second_time = await anext(stream)
        assert before <= first_time < second_time <= time.monotonic()
        assert second_time - first_time >= win._STREAM_FRAME_INTERVAL_S - 0.01
        with Image.open(io.BytesIO(first)) as first_image, Image.open(io.BytesIO(second)) as second_image:
            assert first_image.getpixel((0, 0)) == (255, 0, 0)
            assert second_image.getpixel((0, 0)) == (0, 0, 255)
        native.frames = [window, _window(pid=31, window_id="200")]
        with pytest.raises(DesktopDispatchError, match="foreground_changed"):
            await anext(stream)
    finally:
        await stream.aclose()


async def test_win_cancelled_stream_does_not_overlap_native_capture_with_snapshot(monkeypatch):
    window = _window()
    native = _Native(window)
    captures = []
    first_started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()

    def grab(**kwargs):
        captures.append(kwargs)
        if len(captures) == 1:
            loop.call_soon_threadsafe(first_started.set)
            assert resume.wait(timeout=3)
        return Image.new("RGB", (400, 250))

    monkeypatch.setattr(win.ImageGrab, "grab", grab)
    backend = win.WindowsBackend(native=native)
    stream = backend.stream_frames(window)
    reading = asyncio.create_task(anext(stream))
    snapshot = None
    try:
        await asyncio.wait_for(first_started.wait(), timeout=2)
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        snapshot = asyncio.create_task(backend.screenshot(window))
        await asyncio.sleep(0)
        assert len(captures) == 1
    finally:
        resume.set()
        await asyncio.gather(reading, return_exceptions=True)
        await stream.aclose()
    assert snapshot is not None
    assert (await asyncio.wait_for(snapshot, timeout=2)).startswith(b"\x89PNG")
    assert len(captures) == 2


def test_win_crop_refuses_unrelated_window_above_target():
    bounds = {100: _window().bounds, 200: (-1800, 100, -1550, 200)}
    native = win._Win32.__new__(win._Win32)
    native.window = lambda hwnd, _: 200 if hwnd == 100 else None
    native.usable = lambda _: True
    native.pid = lambda hwnd: 30 if hwnd == 100 else 31
    native.ancestor = lambda hwnd, _: hwnd
    native.bounds = bounds.get
    with pytest.raises(DesktopDispatchError, match="crop_is_occluded"):
        native.assert_crop_visible(_window())
    bounds[200] = (0, 0, 90, 60)
    native.assert_crop_visible(_window())


async def test_win_pointer_preserves_negative_monitor_origin():
    window = _window()
    native = _Native(window)
    backend = win.WindowsBackend(native=native)
    await backend.perform(window, Action(type="tap_xy", x=-1850, y=95))
    events, = native.sent
    assert len(events) == 3
    x_pixels = events[0].mouse.x * 3840 // 65536 - 1920
    y_pixels = events[0].mouse.y * 1180 // 65536 - 100
    assert (x_pixels, y_pixels) == (-1850, 95)
    assert [event.mouse.flags for event in events[1:]] == [win._LEFT_DOWN, win._LEFT_UP]


@pytest.mark.parametrize("reason", ["process", "bounds", "hit", "focus", "topology"])
async def test_win_changed_input_context_never_dispatches(reason):
    window = _window()
    native = _Native(window)
    action = Action(type="tap_xy", x=-1850, y=95)
    if reason == "process":
        native.frames = [window, _window(instance="1235")]
    elif reason == "bounds":
        native.frames = [window, _window(bounds=(-1890, 50, -1490, 300))]
    elif reason == "hit":
        native.hit = False
    elif reason == "focus":
        native.focused = False
        action = Action(type="type", text="unsubmitted")
    else:
        native.desktops = [(-1920, -100, 3840, 1180), (-1920, -100, 4096, 1440)]
    with pytest.raises(DesktopDispatchError):
        await win.WindowsBackend(native=native).perform(window, action)
    assert native.sent == []


async def test_win_partial_drag_releases_only_pressed_button_without_retry():
    window = _window()
    native = _Native(window)
    native.partial = 2
    action = Action(type="drag", x=-1850, y=95, x2=-1650, y2=175)
    with pytest.raises(DesktopDispatchError) as raised:
        await win.WindowsBackend(native=native).perform(window, action)
    assert raised.value.uncertain
    assert [len(batch) for batch in native.sent] == [4, 1]
    assert native.sent[-1][0].mouse.flags == win._LEFT_UP


async def test_win_types_unicode_with_utf16_key_pairs():
    window = _window()
    native = _Native(window)
    await win.WindowsBackend(native=native).perform(window, Action(type="type", text="中😀"))
    events, = native.sent
    assert [event.key.scan for event in events] == [0x4E2D, 0x4E2D, 0xD83D, 0xD83D, 0xDE00, 0xDE00]
    assert [event.key.flags for event in events] == [win._KEY_UNICODE, win._KEY_UNICODE | win._KEY_UP] * 3


async def test_win_delete_uses_backspace_like_other_platforms():
    window = _window()
    native = _Native(window)
    await win.WindowsBackend(native=native).perform(window, Action(type="key", key="delete"))
    events, = native.sent
    assert [event.key.vk for event in events] == [0x08, 0x08]
    assert [event.key.flags for event in events] == [0, win._KEY_UP]


async def test_win_partial_key_chord_releases_its_modifiers_on_failure():
    window = _window()
    native = _Native(window)
    native.partial = 3
    action = Action(type="key", key="z", modifiers=["shift", "ctrl"])
    with pytest.raises(DesktopDispatchError) as raised:
        await win.WindowsBackend(native=native).perform(window, action)
    assert raised.value.uncertain
    assert [[event.key.vk for event in batch] for batch in native.sent] == [
        [0x11, 0x10, ord("Z"), ord("Z"), 0x10, 0x11],
        [ord("Z"), 0x10, 0x11],
    ]
    assert all(event.key.flags == win._KEY_UP for event in native.sent[1])


@pytest.mark.parametrize("clipboard_state", ["empty", "occupied", "replaced", "no_editable_focus"])
async def test_win_pastes_multiline_literally_without_submitting_enter(monkeypatch, clipboard_state):
    window = _window()
    native = _Native(window)
    staged = []
    contents = "列1\t列2\nA\tB"

    @contextmanager
    def temporary_clipboard(text):
        if clipboard_state == "occupied":
            raise DesktopDispatchError("windows_literal_clipboard_occupied")
        staged.append(text)
        checks = iter((True, clipboard_state != "replaced"))
        yield lambda: next(checks)

    async def immediately(_duration):
        return None

    async def allow_editor(_window):
        if clipboard_state == "no_editable_focus":
            raise DesktopDispatchError("windows_uia_editable_focus_unavailable")
        return None

    native.temporary_clipboard = temporary_clipboard
    monkeypatch.setattr(win.asyncio, "sleep", immediately)
    monkeypatch.setattr(win, "_probe_uia_paste", allow_editor)
    backend = win.WindowsBackend(native=native)
    action = Action(type="type", text=contents)
    if clipboard_state == "empty":
        await backend.perform(window, action)
    else:
        with pytest.raises(DesktopDispatchError) as raised:
            await backend.perform(window, action)
        assert raised.value.uncertain is (clipboard_state == "replaced")
    if clipboard_state in {"occupied", "no_editable_focus"}:
        assert staged == native.sent == []
        return
    assert staged == [contents]
    events, = native.sent
    assert [event.key.vk for event in events] == [0x11, ord("V"), ord("V"), 0x11]


async def test_uia_worker_is_reaped_when_provider_exceeds_deadline(monkeypatch):
    class Worker:
        returncode = None

        async def communicate(self):
            if self.returncode is not None:
                return b"", None
            await asyncio.Event().wait()

        def kill(self):
            self.returncode = -1

        async def wait(self):
            return self.returncode

    worker = Worker()

    async def spawn(*argv, **kwargs):
        assert argv[-3:] == ("driver.windows_uia", "100", "30")
        return worker

    monkeypatch.setattr(win.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(win, "_UIA_TIMEOUT_S", 0.01)
    assert await win._read_uia(_window()) is None
    assert worker.returncode == -1


def test_uia_worker_cannot_dump_a_hidden_window(monkeypatch):
    class Desktop:
        GetForegroundWindow = staticmethod(lambda: 100)
        IsWindowVisible = staticmethod(lambda _: False)

    monkeypatch.setattr(ctypes, "WinDLL", lambda _: Desktop(), raising=False)
    assert dump_window(100, 30) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ctypes ABI")
def test_win32_native_binding_signatures_and_input_layout():
    api = win._Win32()
    assert api.window_from_point.argtypes == (win._Point,)
    assert ctypes.sizeof(win._Input) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
