from __future__ import annotations

import asyncio
import base64
import io
import time
from contextlib import aclosing
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from driver import ios, ios_mjpeg, ios_setup, usbmux_forward
from driver.factory import get_driver
from driver.observation_deadline import ObservationDeadline
from shared.config import Settings


def image_bytes(image_format="PNG"):
    with Image.new("RGB", (12, 24), "white") as im, io.BytesIO() as output:
        im.save(output, format=image_format)
        return output.getvalue()


class _FragmentedStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body
        self.closed = False

    async def __aiter__(self):
        for offset in range(0, len(self.body), 23):
            yield self.body[offset:offset + 23]

    async def aclose(self):
        self.closed = True


def _transport(body):
    stream = _FragmentedStream(body)
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"Content-Type": "multipart/x-mixed-replace; boundary=--BoundaryString"},
        stream=stream, request=request,
    ))
    return transport, stream


async def test_mjpeg_reads_fragmented_wda_stream_and_preserves_equal_frames():
    jpeg = image_bytes("JPEG")
    part = (
        b"--BoundaryString\r\nContent-type: image/jpeg\r\n"
        + f"Content-Length: {len(jpeg)}\r\n\r\n".encode()
        + jpeg + b"\r\n\r\n"
    )
    transport, wire = _transport(part * 2 + b"--BoundaryString--\r\n")
    frames = [frame async for frame in ios_mjpeg.mjpeg_frames("http://127.0.0.1:19100", transport=transport)]
    assert len(frames) == 2 and frames[0][1] <= frames[1][1]
    assert frames[0][0] == frames[1][0]
    with Image.open(io.BytesIO(frames[0][0])) as decoded:
        assert decoded.format == "PNG" and decoded.size == (12, 24)
    assert wire.closed


async def test_mjpeg_rejects_oversize_before_reading_body():
    transport, wire = _transport(
        b"--BoundaryString\r\nContent-type: image/jpeg\r\nContent-Length: 999999999\r\n\r\n"
    )
    with pytest.raises(ios_mjpeg.MJPEGError, match="size is invalid"):
        async for _ in ios_mjpeg.mjpeg_frames("http://127.0.0.1:19100", transport=transport):
            pytest.fail("unexpected frame")
    assert wire.closed


class _Phone:
    session_id = "phone-session-secret"
    reported_session_id = ""
    foreground = ("com.example.one", 55)

    async def ensure_session(self):
        return self.session_id

    async def release_session(self):
        self.session_id = ""

    async def status(self):
        return {"ready": True}

    async def request(self, method, path, **kwargs):
        match path:
            case "/wda/locked":
                return False
            case "/wda/activeAppInfo":
                return {"bundleId": self.foreground[0], "pid": self.foreground[1]}
            case "/window/size":
                return {"width": 6, "height": 12}
            case "/orientation":
                return "PORTRAIT"
            case "/screenshot":
                return base64.b64encode(image_bytes()).decode()
            case "/source?format=json":
                raise ios.WDAError("tree unavailable in fixture")
        pytest.fail(f"unexpected WDA request {method} {path}")


async def test_ios_sequence_identity_stays_stable_across_fresh_snapshots():
    phone = _Phone()
    driver = ios.IOSDriver("ABCD", client=phone)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    try:
        async def capture():
            return (await driver.capture_deadline_frame(ObservationDeadline("one", 2000)))[2]

        before = await capture()
        again = await capture()
        assert before["generation"] != again["generation"]
        assert before["sequence_source"] == again["sequence_source"] == await driver.stream_frame_identity()
        assert phone.session_id not in before["sequence_source"]
        assert before["pixels_capture_complete"] is True and before["complete"] is False
        assert driver.capabilities["screen_detail"] is True
        _, _, native = await driver.capture_native_frame(ObservationDeadline("detail", 2000))
        assert native["pixels_native_resolution"] is True
        assert native["sequence_source"] == before["sequence_source"]

        phone.foreground = ("com.example.two", 56)
        assert (await capture())["sequence_source"] != before["sequence_source"]
    finally:
        await driver.end_task_session("task")


async def test_ios_stream_checks_scope_and_closes_on_context_change(monkeypatch):
    phone = _Phone()
    driver = ios.IOSDriver("ABCD", client=phone, mjpeg_url="http://127.0.0.1:19100")
    closed = asyncio.Event()
    change_foreground = asyncio.Event()
    opened = []

    async def frames(url):
        opened.append(url)
        try:
            yield image_bytes("JPEG"), time.monotonic()
            await change_foreground.wait()
            phone.foreground = ("com.example.two", 56)
            yield image_bytes("JPEG"), time.monotonic()
        finally:
            closed.set()

    monkeypatch.setattr(ios, "mjpeg_packets", frames)
    assert [frame async for frame in driver.stream_frames()] == []
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    try:
        assert [frame async for frame in driver.stream_frames(expected_source="old")] == []
        assert opened == []
        source = await driver.stream_frame_identity()
        async with aclosing(driver.stream_frames(expected_source=source)) as stream:
            assert await asyncio.wait_for(anext(stream, None), 1) is not None
            change_foreground.set()
            assert await asyncio.wait_for(anext(stream, None), 1) is None
        assert opened == ["http://127.0.0.1:19100"] and closed.is_set()
    finally:
        await driver.end_task_session("task")


async def test_ios_end_cancels_a_waiting_stream_read(monkeypatch):
    driver = ios.IOSDriver("ABCD", client=_Phone(), mjpeg_url="http://127.0.0.1:19100")
    waiting = asyncio.Event()
    closed = asyncio.Event()

    async def frames(_url):
        try:
            waiting.set()
            await asyncio.Event().wait()
            yield image_bytes("JPEG"), time.monotonic()
        finally:
            closed.set()

    monkeypatch.setattr(ios, "mjpeg_packets", frames)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    async with aclosing(driver.stream_frames()) as stream:
        result = asyncio.create_task(anext(stream, None))
        await asyncio.wait_for(waiting.wait(), 1)
        assert (await driver.end_task_session("other"))["status"] == "not_owner"
        assert not result.done()
        await driver.end_task_session("task")
        assert await asyncio.wait_for(result, 1) is None and closed.is_set()


async def test_ios_slow_verification_only_keeps_the_latest_buffered_packet(monkeypatch):
    driver = ios.IOSDriver("ABCD", client=_Phone(), mjpeg_url="http://127.0.0.1:19100")
    verifying = asyncio.Event()
    drained = asyncio.Event()
    source_state = driver._frame_state
    calls = 0

    async def frame_state(session):
        nonlocal calls
        calls += 1
        if calls == 2:
            verifying.set()
            await drained.wait()
        return await source_state(session)

    async def frames(_url):
        yield b"first", time.monotonic()
        await verifying.wait()
        yield b"discarded", time.monotonic()
        yield b"latest", time.monotonic()
        drained.set()
        await asyncio.Event().wait()

    async def decode(jpeg):
        return jpeg

    monkeypatch.setattr(driver, "_frame_state", frame_state)
    monkeypatch.setattr(ios, "mjpeg_packets", frames)
    monkeypatch.setattr(ios, "decode_mjpeg_frame", decode)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    try:
        async with aclosing(driver.stream_frames()) as stream:
            first, _ = await asyncio.wait_for(anext(stream), 1)
            second, _ = await asyncio.wait_for(anext(stream), 1)
            assert (first, second) == (b"first", b"latest")
    finally:
        await driver.end_task_session("task")


def test_explicit_mjpeg_config_requires_its_own_wda_device_and_port():
    settings = Settings(
        _env_file=None, driver_url="", platform="ios",
        ios_wda_urls_json='{"AAAA":"http://127.0.0.1:18100"}',
        ios_mjpeg_urls_json='{"BBBB":"http://127.0.0.1:19100"}',
    )
    with pytest.raises(ValueError, match="attached WDA endpoint"):
        get_driver(settings, serial="ios:AAAA")
    settings.ios_mjpeg_urls_json = '{"AAAA":"http://localhost:18100"}'
    with pytest.raises(ValueError, match="distinct loopback ports"):
        get_driver(settings, serial="ios:AAAA")


async def test_operator_mjpeg_forward_targets_requested_device_port(monkeypatch):
    seen = []

    class Relay:
        def __init__(self, udid, *, device_port):
            seen.append((udid, device_port))

        async def start(self, *, port):
            return port

        async def close(self):
            seen.append("closed")

    async def frames(url):
        seen.append(url)
        yield image_bytes(), 1.0

    async def hold(udid, url, *, mjpeg):
        seen.append((udid, url, mjpeg))

    monkeypatch.setattr(usbmux_forward, "USBMuxForward", Relay)
    monkeypatch.setattr(ios_mjpeg, "mjpeg_frames", frames)
    monkeypatch.setattr(ios_setup, "hold_endpoint", hold)
    await ios_setup.execute(SimpleNamespace(command="forward", udid="ABCD", port=19100, mjpeg=True))
    assert seen == [
        ("ABCD", 9100), "http://127.0.0.1:19100", ("ABCD", "http://127.0.0.1:19100", True), "closed",
    ]
