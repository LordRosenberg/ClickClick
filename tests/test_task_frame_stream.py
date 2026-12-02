"""Cross-platform sequence and passive preview using a task-owned frame source."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
import time

import pytest

from agent.action_observation import ActionObservationTransaction
from agent.read_tools import TemporalObservationRequest, _fallback_temporal, _stream_temporal
from control_api.preview import TaskPreview, preview_projection
from driver.frame_stream import active_task_frame_stream, start_task_frame_stream
from driver.observation_deadline import ObservationDeadline
from driver.pool import DriverPool
from perception.observation import ObservationBuilder
from shared.config import Settings
from shared.recovery_context import DurableDriver
from shared.schemas import Action
from test_native_desktop_driver import NativeFake, driver_for


async def wait_for_frame(stream, task_id="task"):
    async with asyncio.timeout(2):
        while (frame := stream.peek_preview(task_id)["frame"]) is None:
            await asyncio.sleep(0.005)
    return frame


@pytest.mark.parametrize("platform", ["windows", "macos", "ios", "linux"])
async def test_sequence_uses_one_source_and_only_the_ending_frame_is_actionable(platform):
    class Backend(NativeFake):
        capture_count = 0

        async def screenshot(self, window):
            self.capture_count += 1
            return await super().screenshot(window)

        async def stream_frames(self, window):
            image = await super().screenshot(window)
            while True:
                yield image, time.monotonic()
                await asyncio.sleep(0.015)

    backend = Backend()
    backend.platform = platform
    driver = driver_for(backend)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    stream = start_task_frame_stream(driver, "task")
    assert stream is not None
    builder = ObservationBuilder()
    try:
        await wait_for_frame(stream)
        result = await _stream_temporal(
            driver, builder, TemporalObservationRequest(frames=3, duration_ms=100),
            ObservationDeadline("sequence", 2000),
        )
        assert result is not None and result.temporal_complete
        assert result.provider == f"{platform}_window_stream"
        assert len(result.frames) == 3 and backend.capture_count == 1
        assert [frame.actionable for frame in result.frames] == [False, False, True]
        assert all(frame.ui.platform == platform for frame in result.frames)
        assert len({frame.captured_monotonic_ms for frame in result.frames}) == 3
        assert result.frames[0].clean_png == result.frames[1].clean_png
    finally:
        await stream.close()
        await driver.end_task_session("task")
    assert active_task_frame_stream(driver) is None


@pytest.mark.parametrize("geometry_changes", [False, True])
async def test_snapshot_fallback_distinguishes_new_image_from_new_source(geometry_changes):
    class Backend(NativeFake):
        reads = 0

        async def foreground(self):
            # Five reads per accepted desktop observation. The third sample
            # begins in the new geometry after the first two were accepted.
            self.reads += 1
            if geometry_changes and self.reads == 12:
                self.window = replace(self.window, bounds=(-90, 40, 10, 90))
            return self.window

    backend = Backend()
    driver = driver_for(backend)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    result = await _fallback_temporal(
        driver, ObservationBuilder(), TemporalObservationRequest(frames=3, duration_ms=20), None,
        ObservationDeadline("sequence", 2000),
    )
    assert result.temporal_complete is not geometry_changes
    assert len(result.frames) == (1 if geometry_changes else 3)
    assert result.ending is result.frames[-1]
    if not geometry_changes:
        assert len({frame.capture_meta["generation"] for frame in result.frames}) == 3
        assert len({frame.capture_meta["sequence_source"] for frame in result.frames}) == 1


async def test_passive_preview_is_task_bound_and_fenced_during_actions(monkeypatch):
    class Backend(NativeFake):
        async def stream_frames(self, window):
            image = await self.screenshot(window)
            while True:
                yield image, time.monotonic()
                await asyncio.sleep(0.015)

    monkeypatch.setattr("driver.desktop_target.desktop_host_platform", lambda: "windows")
    settings = Settings(_env_file=None, driver_url="", driver_urls_json="",
                        desktop_control_enabled=True, desktop_target_app="notepad.exe")
    pool = DriverPool(settings)
    backend = Backend()
    driver = driver_for(backend)
    pool._drivers[driver.serial] = driver
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    stream = start_task_frame_stream(DurableDriver(driver, None, None), "task")
    running = asyncio.Event()
    worker = asyncio.create_task(running.wait())
    app = SimpleNamespace(state=SimpleNamespace(running_tasks={"task": worker}))
    db = SimpleNamespace(task_preview_identity=lambda task_id: {
        "status": "running", "device_serial": driver.serial,
    })
    task = SimpleNamespace(id="task", device_serial=driver.serial)
    service = TaskPreview(app, db, pool)
    transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
    try:
        first = await wait_for_frame(stream)
        assert preview_projection(task, settings=settings, pool=pool, enabled=True,
                                  base_url="http://localhost")["preview_support"]["status"] == "supported"
        assert service.snapshot("task")[1] is first
        assert service.snapshot("other")[1] is None
        before = await transaction.observe_current(attach_image=True)
        backend.block_input = True
        action = asyncio.create_task(transaction.act_and_observe(Action(type="tap_xy", x=10, y=20), before))
        await asyncio.wait_for(backend.input_started.wait(), 2)
        assert service.snapshot("task")[0]["reason"] == "post_action_frame_pending"
        backend.input_release.set()
        result, after = await action
        assert result.success and after.accepted
        newest = await wait_for_frame(stream)
        assert newest.timestamp * 1000 > after.captured_monotonic_ms
        assert service.snapshot("task")[1] is newest
    finally:
        backend.input_release.set()
        running.set()
        await worker
        await stream.close()
        await driver.end_task_session("task")
    assert service.snapshot("task")[1] is None


async def test_new_pixel_provider_uses_typed_capture_evidence_without_a_harness_allowlist(monkeypatch):
    backend = NativeFake()
    backend.no_tree = True
    driver = driver_for(backend)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    capture = driver.capture_deadline_frame

    async def native_capture(deadline):
        raw, image, facts = await capture(deadline)
        assert facts["pixels_capture_complete"] is True
        facts["pixel_provider"] = "new_platform_capture"
        return raw, image, facts

    monkeypatch.setattr(driver, "capture_deadline_frame", native_capture)
    transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
    current = await transaction.observe_current(attach_image=True)
    assert current.accepted and current.actionable and not current.index_actionable
