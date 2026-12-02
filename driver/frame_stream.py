"""Frame geometry, bounded history, and task-owned frame publication."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from io import BytesIO
import math
import time
from typing import Literal, Protocol
from uuid import uuid4

from PIL import Image

from driver.observation_deadline import ObservationDeadline


class SerialDesktopCapture:
    """Keep a cancelled read from overlapping the next native capture."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._job: asyncio.Task[tuple[bytes, float]] | None = None

    async def run(self, capture: Callable[[], tuple[bytes, float]]) -> tuple[bytes, float]:
        async with self._lock:
            # Cancelling a consumer cannot stop a native call in its worker.
            if self._job is not None:
                await asyncio.wait((self._job,))
            job = asyncio.create_task(asyncio.to_thread(capture))
            self._job = job
            job.add_done_callback(self._finished)
            return await asyncio.shield(job)

    def _finished(self, job: asyncio.Task[tuple[bytes, float]]) -> None:
        if self._job is job:
            self._job = None
        if not job.cancelled():
            job.exception()


async def paced_desktop_frames(
    capture: Callable[[], Awaitable[tuple[bytes, float]]],
    *,
    interval_s: float,
) -> AsyncGenerator[tuple[bytes, float], None]:
    """Sample a native screenshot source without rewriting its acquisition time."""
    while True:
        frame = await capture()
        yield frame
        await asyncio.sleep(max(0.0, frame[1] + interval_s - time.monotonic()))


@dataclass(frozen=True)
class FrameGeometry:
    """Immutable mapping between decoded stream pixels and driver coordinates."""
    stream_width: int
    stream_height: int
    device_width: int
    device_height: int
    rotation: int = 0
    crop_left: int = 0
    crop_top: int = 0
    crop_width: int | None = None
    crop_height: int | None = None
    timestamp: float = 0.0
    generation: int = 0

    def frame_to_device(self, x: float, y: float) -> tuple[float, float]:
        w = self.crop_width or self.stream_width
        h = self.crop_height or self.stream_height
        x, y = x + self.crop_left, y + self.crop_top
        r = self.rotation % 360
        if r == 90:
            x, y, w, h = self.stream_height - y, x, h, w
        elif r == 180:
            x, y = self.stream_width - x, self.stream_height - y
        elif r == 270:
            x, y, w, h = y, self.stream_width - x, h, w
        return x * self.device_width / w, y * self.device_height / h

    def device_to_frame(self, x: float, y: float) -> tuple[float, float]:
        # Invert affine transform by testing the rotated logical dimensions.
        r = self.rotation % 360
        w = self.crop_width or self.stream_width
        h = self.crop_height or self.stream_height
        if r in (90, 270):
            x, y = x * h / self.device_width, y * w / self.device_height
        else:
            x, y = x * w / self.device_width, y * h / self.device_height
        if r == 90:
            x, y = y, self.stream_height - x
        elif r == 180:
            x, y = self.stream_width - x, self.stream_height - y
        elif r == 270:
            x, y = self.stream_width - y, x
        return x - self.crop_left, y - self.crop_top


@dataclass(frozen=True)
class FrameHandle:
    data: bytes
    timestamp: float
    generation: int
    geometry: FrameGeometry
    frame_id: int = 0


@dataclass(frozen=True)
class TemporalResult:
    status: str
    frames: tuple[FrameHandle, ...] = ()
    available_from: float | None = None
    available_to: float | None = None
    detail: str = ""
    provider: str = ""
    source_identity: str = ""


@dataclass
class FrameRing:
    retention_seconds: float = 5.0
    max_bytes: int = 16 * 1024 * 1024
    _frames: deque[FrameHandle] = field(default_factory=deque, init=False)
    _bytes: int = field(default=0, init=False)
    _next_ids: dict[int, int] = field(default_factory=dict, init=False, repr=False)

    def append(self, frame: FrameHandle) -> FrameHandle:
        next_id = self._next_ids.get(frame.generation, 0) + 1
        self._next_ids[frame.generation] = next_id
        frame = replace(frame, frame_id=next_id)
        self._frames.append(frame)
        self._bytes += len(frame.data)
        self._trim(frame.timestamp)
        return frame

    def clear(self) -> None:
        """Discard retained pixels without reusing generation-local frame ids."""
        self._frames.clear()
        self._bytes = 0

    def reset_epoch(self) -> None:
        self.clear()
        self._next_ids.clear()

    def _trim(self, now: float) -> None:
        while self._frames and (self._bytes > self.max_bytes or now - self._frames[0].timestamp > self.retention_seconds):
            self._bytes -= len(self._frames.popleft().data)

    @property
    def bounds(self) -> tuple[float | None, float | None]:
        return (self._frames[0].timestamp, self._frames[-1].timestamp) if self._frames else (None, None)

    def latest(self, *, generation: int, after_id: int = -1) -> FrameHandle | None:
        return next(
            (
                frame
                for frame in reversed(self._frames)
                if frame.generation == generation and frame.frame_id > after_id
            ),
            None,
        )

    def query(
        self, start: float, end: float, count: int = 3, *, generation: int | None = None,
        single_sample: Literal["earliest", "latest"] = "latest",
    ) -> TemporalResult:
        lo, hi = self.bounds
        if not self._frames:
            return TemporalResult("unavailable", available_from=lo, available_to=hi, detail="decoder has no frames")
        selected = [f for f in self._frames if start <= f.timestamp <= end and (generation is None or f.generation == generation)]
        generations = {f.generation for f in selected}
        if len(generations) > 1:
            return TemporalResult("partial", tuple(selected[:count]), lo, hi, "generation discontinuity")
        if len(selected) < count:
            return TemporalResult("partial", tuple(selected), lo, hi, "history expired or insufficient samples")
        if count == 1:
            selected = [selected[0 if single_sample == "earliest" else -1]]
        else:
            # evenly select ordered samples without duplicate indices
            selected = [selected[round(i * (len(selected)-1) / (count-1))] for i in range(count)]
        return TemporalResult("ok", tuple(selected), lo, hi)


class NativeFrameSource(Protocol):
    async def stream_frame_identity(self) -> str: ...

    def stream_frames(self, *, expected_source: str = "") -> AsyncGenerator[tuple[bytes, float], None]: ...


_TASK_STREAMS: dict[int, TaskFrameStream] = {}
_SOURCE_TIMEOUT_S = 6.0
_MAX_RECEIVE_AGE_S = 2.0
_PREVIEW_MAX_AGE_S = 0.75
_RETRY_S = 0.25
_MAX_FRAME_BYTES = 8 * 1024 * 1024
_MAX_PIXELS = 16_777_216


class TaskFrameStream:
    """One producer for a bound task. Preview only reads already-published pixels."""

    def __init__(self, driver: NativeFrameSource, task_id: str, provider: str):
        self.driver = driver
        self.task_id = task_id
        self.provider = provider
        self.run_epoch = uuid4().hex
        self.source_identity = ""
        self.generation = 0
        self.ring = FrameRing()
        self._awaiting_observation = False
        self._preview_after = time.monotonic()
        self._preview_source = ""
        self._worker = asyncio.create_task(self._run(), name=f"observe-frames-{task_id}")

    def _reset(self) -> None:
        self.generation += 1
        self.ring.reset_epoch()
        self.source_identity = ""

    async def _run(self) -> None:
        while True:
            try:
                async with asyncio.timeout(_SOURCE_TIMEOUT_S):
                    identity = await self.driver.stream_frame_identity()
                if isinstance(identity, str) and identity:
                    async with aclosing(self.driver.stream_frames(expected_source=identity)) as frames:
                        self.source_identity = identity
                        while True:
                            async with asyncio.timeout(_SOURCE_TIMEOUT_S):
                                frame = await anext(frames, None)
                            if frame is None:
                                break
                            self._publish(*frame)
            except (OSError, RuntimeError, TypeError, ValueError, TimeoutError):
                # Streaming is supplemental, with bounded retries and single-frame fallback.
                pass
            finally:
                self._reset()
            await asyncio.sleep(_RETRY_S)

    def _publish(self, data: bytes, timestamp: float) -> None:
        if not isinstance(data, bytes) or not data or len(data) > _MAX_FRAME_BYTES:
            return
        now = time.monotonic()
        if not math.isfinite(timestamp) or not now - _MAX_RECEIVE_AGE_S <= timestamp <= now:
            return
        try:
            with Image.open(BytesIO(data), formats=("PNG",)) as image:
                width, height = image.size
                if width * height > _MAX_PIXELS:
                    return
                image.verify()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            return
        previous = self.ring.latest(generation=self.generation)
        if previous is not None:
            if timestamp <= previous.timestamp:
                return
            if (width, height) != (previous.geometry.stream_width, previous.geometry.stream_height):
                self.generation += 1
                self.ring.reset_epoch()
        geometry = FrameGeometry(width, height, width, height, timestamp=timestamp, generation=self.generation)
        self.ring.append(FrameHandle(data, timestamp, self.generation, geometry))

    async def sample(self, start: float, end: float, count: int, deadline: ObservationDeadline) -> TemporalResult:
        # Keep some of the deadline available for the independent ending observation or fallback.
        sample_delay = max(0.0, end - time.monotonic())
        if sample_delay > deadline.remaining_seconds("temporal_sample") / 2:
            return TemporalResult("unavailable", provider=self.provider)
        started = time.monotonic()
        while (delay := end - time.monotonic()) > 0:
            await asyncio.sleep(max(delay, time.get_clock_info("monotonic").resolution))
        # The independent ending observation already supplies the latest frame.
        result = self.ring.query(start, end, count, generation=self.generation, single_sample="earliest")
        deadline.record("temporal_sample", started, budget_s=sample_delay, outcome=result.status)
        return replace(result, provider=self.provider, source_identity=self.source_identity)

    def begin_action(self) -> None:
        self._awaiting_observation = True
        self._preview_after = time.monotonic()

    def note_observation(self, *, source_identity: str, timestamp: float) -> None:
        if (
            self._awaiting_observation and source_identity and math.isfinite(timestamp)
            # On Windows the accepted post-action capture may share a clock tick
            # with dispatch. Preview still requires a subsequent frame.
            and self._preview_after <= timestamp <= time.monotonic() + 0.000001
        ):
            self._awaiting_observation = False
            self._preview_after = timestamp
            self._preview_source = source_identity

    def peek_preview(self, task_id: str) -> dict:
        frame = None
        reason = "owner_unavailable"
        if self.task_id == task_id:
            if self._awaiting_observation:
                reason = "post_action_frame_pending"
            else:
                reason = "no_published_frame"
                candidate = self.ring.latest(generation=self.generation)
                if (
                    candidate is not None and candidate.timestamp > self._preview_after
                    and time.monotonic() - candidate.timestamp <= _PREVIEW_MAX_AGE_S
                    and (not self._preview_source or self._preview_source == self.source_identity)
                ):
                    frame, reason = candidate, ""
        return {"frame": frame, "reason": reason, "run_epoch": self.run_epoch}

    async def close(self) -> None:
        key = _device_key(self.driver)
        if _TASK_STREAMS.get(key) is self:
            del _TASK_STREAMS[key]
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)


def _device_key(driver) -> int:
    return id(getattr(driver, "frame_stream_device", driver))


def active_task_frame_stream(driver) -> TaskFrameStream | None:
    return _TASK_STREAMS.get(_device_key(driver))


def start_task_frame_stream(driver, task_id: str) -> TaskFrameStream | None:
    if not (
        getattr(driver, "continuous_frame_available", False)
        and callable(getattr(driver, "stream_frame_identity", None))
        and callable(getattr(driver, "stream_frames", None))
    ):
        return None
    if active_task_frame_stream(driver) is not None:
        return None
    provider = getattr(driver, "continuous_frame_provider", "native_stream")
    stream = TaskFrameStream(driver, task_id, provider)
    _TASK_STREAMS[_device_key(driver)] = stream
    return stream
