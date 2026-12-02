"""Mocked native bridge coverage. Real screen/input permission checks need macOS."""

import asyncio
import base64
import json
from dataclasses import asdict
from io import BytesIO

import pytest
from PIL import Image

from driver.macos_desktop import MacOSDesktopBackend
from driver.native_desktop import DesktopDispatchError, DesktopWindow
from shared.schemas import Action


def window():
    return DesktopWindow(
        app_id="com.example.editor", pid=324, window_id="1475",
        bounds=(-240.0, 40.0, 560.0, 620.0), title="Editor", process_instance="111177.25",
    )


class NativeStub:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []
        self.processes = []

    async def spawn(self, executable, command, **kwargs):
        del kwargs
        process = StubProcess(self.replies[command], self.calls, executable, command)
        self.processes.append(process)
        return process


class StubProcess:
    def __init__(self, reply, calls, executable, command):
        self.reply = reply
        self.calls = calls
        self.executable = executable
        self.command = command
        self.returncode = None

    async def communicate(self, body=None):
        if self.returncode is not None:
            return b"", b""
        self.calls.append((self.executable, self.command, json.loads(body)))
        if self.reply is asyncio.TimeoutError:
            raise asyncio.TimeoutError
        self.returncode = 0
        return json.dumps(self.reply).encode(), b""

    def kill(self):
        self.returncode = -9


def backend(tmp_path, replies):
    path = tmp_path / "ClickClickDesktop"
    path.write_bytes(b"fake executable")
    stub = NativeStub(replies)
    return MacOSDesktopBackend(path, spawn=stub.spawn), stub


@pytest.mark.asyncio
async def test_macos_permission_preflight_does_not_request_permission(tmp_path):
    permissions = {"screen_recording": True, "accessibility": False}
    adapter, native = backend(tmp_path, {
        "readiness": {"ok": True, "result": permissions},
        "request-access": {"ok": True, "result": {**permissions, "accessibility": True}},
    })
    assert (await adapter.readiness())["status"] == "needs_setup"
    assert [row[1] for row in native.calls] == ["readiness"]
    assert (await adapter.request_permissions())["status"] == "ready"
    assert [row[1] for row in native.calls] == ["readiness", "request-access"]


@pytest.mark.asyncio
async def test_macos_window_screenshot_and_tree_keep_the_same_bound_identity(tmp_path):
    target = window()
    stream = BytesIO()
    Image.new("RGB", (1600, 1160)).save(stream, format="PNG")
    image = stream.getvalue()
    node = {"class": "AXButton", "bounds": [-20, 50, 60, 80], "text": "Open"}
    adapter, native = backend(tmp_path, {
        "foreground": {"ok": True, "result": asdict(target)},
        "screenshot": {"ok": True, "result": base64.b64encode(image).decode("ascii")},
        "screenshot-native": {"ok": True, "result": base64.b64encode(image).decode("ascii")},
        "tree": {"ok": True, "result": [node]},
    })
    assert await adapter.foreground() == target
    assert await adapter.screenshot(target) == image
    assert await adapter.native_screenshot(target) == image
    assert await adapter.accessibility(target) == [node]
    # Native screen points remain signed and unscaled at the bridge boundary.
    expected = {**asdict(target), "bounds": list(target.bounds)}
    assert [row[1:] for row in native.calls[1:]] == [
        (command, {"window": expected}) for command in ("screenshot", "screenshot-native", "tree")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "uncertain"),
    [
        ({"ok": False, "error": "target_obscured"}, False),
        ({"ok": False, "error": "user_input_held"}, False),
        ({"ok": False, "error": "window_changed"}, False),
        ({"ok": False, "error": "dispatch_interrupted"}, True),
        ({"ok": True, "result": None}, True),
        (asyncio.TimeoutError, True),
    ],
)
async def test_macos_uncertain_inputs_are_never_replayed(tmp_path, response, uncertain):
    adapter, native = backend(tmp_path, {"perform": response})
    with pytest.raises(DesktopDispatchError) as caught:
        await adapter.perform(window(), Action(type="type", text="你好"))
    assert caught.value.uncertain is uncertain
    assert caught.value.input_settled is (
        isinstance(response, dict) and response.get("error") == "dispatch_interrupted"
    )
    assert len(native.calls) == 1
    assert native.calls[0][1] == "perform"
    assert native.calls[0][2]["action"]["text"] == "你好"


@pytest.mark.asyncio
async def test_macos_bridge_preserves_literal_text_and_canonicalizes_command_chords(tmp_path):
    adapter, native = backend(tmp_path, {"perform": {"ok": True, "result": True}})
    value = "列1\t列2\nA\tB"
    assert adapter.input_text["multiline"] and adapter.input_text["tabs"]
    await adapter.perform(window(), Action(type="type", text=value))
    await adapter.perform(window(), Action(type="key", key="z", modifiers=["meta", "shift"]))
    for _, command, payload in native.calls:
        assert command == "perform"
        assert payload["window"]["window_id"] == "1475"
    assert native.calls[0][2]["action"] == {"type": "type", "text": value}
    assert native.calls[1][2]["action"] == {"type": "key", "key": "z", "modifiers": ["shift", "meta"]}
    assert native.processes[0].returncode is not None


@pytest.mark.asyncio
async def test_macos_invalid_screenshot_and_missing_helper_are_explicit(tmp_path):
    adapter, _ = backend(tmp_path, {"screenshot": {"ok": True, "result": "Zm9v"}})
    with pytest.raises(DesktopDispatchError, match="screenshot"):
        await adapter.screenshot(window())
    unavailable = await MacOSDesktopBackend(tmp_path / "not-installed").readiness()
    assert unavailable["ok"] is False and unavailable["status"] == "unavailable"


class StreamInput:
    def __init__(self):
        self.data = b""
        self.closed = asyncio.Event()

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        self.closed.set()


class StreamProcess:
    def __init__(self, payload=b""):
        self.stdin = StreamInput()
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(payload)
        self.returncode = None
        self.reaped = False

    def kill(self):
        self.returncode = -9
        self.stdout.feed_eof()

    async def communicate(self):
        self.reaped = True
        return await self.stdout.read(), b""


def stream_backend(tmp_path, process):
    path = tmp_path / "ClickClickDesktop"
    path.write_bytes(b"fake executable")

    async def spawn(executable, command, **kwargs):
        assert executable == str(path)
        assert command == "stream"
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        return process

    return MacOSDesktopBackend(path, spawn=spawn)


def framed_png(timestamp):
    image = BytesIO()
    Image.new("RGB", (2, 2)).save(image, format="PNG")
    png = image.getvalue()
    return f"F {len(png)} {timestamp}\n".encode() + png, png


@pytest.mark.asyncio
async def test_macos_stream_yields_native_timestamps_and_reaps_on_close(tmp_path, monkeypatch):
    monkeypatch.setattr("driver.macos_desktop.monotonic", iter((10, 12, 13)).__next__)
    first, png = framed_png(11.0)
    second, _ = framed_png(12.2)
    process = StreamProcess(first + second)
    adapter = stream_backend(tmp_path, process)
    frames = adapter.stream_frames(window())
    assert await anext(frames) == (png, 11.0)
    assert await anext(frames) == (png, 12.2)
    assert json.loads(process.stdin.data)["window"]["window_id"] == "1475"
    await frames.aclose()
    assert process.returncode == -9 and process.reaped


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"F 16777217 11\n", "frame size"),
        (b"E window_changed\n", "window or focus changed"),
        (b"F 8 11\nBADBYTS!", "stream image"),
    ],
)
async def test_macos_stream_rejects_invalid_frames_or_lost_target(tmp_path, monkeypatch, data, reason):
    monkeypatch.setattr("driver.macos_desktop.monotonic", iter((10, 12)).__next__)
    process = StreamProcess(data)
    with pytest.raises(DesktopDispatchError, match=reason):
        await anext(stream_backend(tmp_path, process).stream_frames(window()))
    assert process.returncode == -9 and process.reaped


@pytest.mark.asyncio
async def test_macos_stream_rejects_duplicate_mach_timestamp(tmp_path, monkeypatch):
    monkeypatch.setattr("driver.macos_desktop.monotonic", iter((10, 12, 13)).__next__)
    frame, png = framed_png(11.0)
    process = StreamProcess(frame + frame)
    frames = stream_backend(tmp_path, process).stream_frames(window())
    assert await anext(frames) == (png, 11.0)
    with pytest.raises(DesktopDispatchError, match="timestamp"):
        await anext(frames)
    assert process.returncode == -9 and process.reaped


@pytest.mark.asyncio
async def test_macos_stream_cancel_reaps_helper_while_waiting_on_a_frame(tmp_path):
    process = StreamProcess()
    frames = stream_backend(tmp_path, process).stream_frames(window())
    task = asyncio.create_task(anext(frames))
    await process.stdin.closed.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.returncode == -9 and process.reaped
