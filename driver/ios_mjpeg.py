"""Read WDA's loopback multipart screen stream as bounded PNG frames."""

from __future__ import annotations

import asyncio
import io
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from email.message import Message

import httpx
from PIL import Image, ImageOps

from driver.wda import canonical_wda_endpoint


_MAX_FRAME_BYTES = 16 * 1024 * 1024
_MAX_PIXELS = 12_000_000
_MAX_HEADER_BYTES = 4_096
_MAX_HEADER_LINES = 16
_MAX_READ_BUFFER = _MAX_FRAME_BYTES + 128 * 1024
_FRAME_TIMEOUT_S = 6


class MJPEGError(RuntimeError):
    """The optional WDA screen stream is unavailable or malformed."""


class _MultipartStream:
    def __init__(self, body: AsyncIterator[bytes]):
        self._body = body
        self._buffer = bytearray()

    async def _extend(self) -> None:
        try:
            chunk = await anext(self._body)
        except StopAsyncIteration:
            raise MJPEGError("WDA MJPEG stream ended inside a frame") from None
        if len(chunk) + len(self._buffer) > _MAX_READ_BUFFER:
            raise MJPEGError("WDA MJPEG buffer exceeds size limit")
        self._buffer.extend(chunk)

    async def line(self) -> bytes:
        while (end := self._buffer.find(b"\n")) < 0:
            if len(self._buffer) >= _MAX_HEADER_BYTES:
                raise MJPEGError("WDA MJPEG header exceeds size limit")
            await self._extend()
        if end >= _MAX_HEADER_BYTES:
            raise MJPEGError("WDA MJPEG header exceeds size limit")
        line = bytes(self._buffer[:end + 1]).rstrip(b"\r\n")
        del self._buffer[:end + 1]
        return line

    async def jpeg(self, markers: set[bytes]) -> bytes | None:
        marker = await self.line()
        # WDA sends two CRLFs after the JPEG body.
        for _ in range(2):
            if marker != b"":
                break
            marker = await self.line()
        if marker not in markers:
            if any(marker == boundary + b"--" for boundary in markers):
                return None
            raise MJPEGError("WDA MJPEG boundary is invalid")

        headers: dict[bytes, bytes] = {}
        for _ in range(_MAX_HEADER_LINES):
            line = await self.line()
            if not line:
                break
            name, sep, value = line.partition(b":")
            name = name.lower()
            if not sep or not name or name in headers:
                raise MJPEGError("WDA MJPEG frame headers are invalid")
            headers[name] = value.strip()
        else:
            raise MJPEGError("WDA MJPEG has too many frame headers")
        length = headers.get(b"content-length", b"")
        if (
            headers.get(b"content-type", b"").lower() != b"image/jpeg"
            or not 1 <= len(length) <= 9 or not length.isdigit()
            or not 0 < int(length) <= _MAX_FRAME_BYTES
        ):
            raise MJPEGError("WDA MJPEG frame type or size is invalid")
        size = int(length)
        while len(self._buffer) < size:
            await self._extend()
        frame = bytes(self._buffer[:size])
        del self._buffer[:size]
        return frame


def _boundary_markers(content_type: str) -> set[bytes]:
    fields = Message()
    fields["Content-Type"] = content_type
    if fields.get_content_type() != "multipart/x-mixed-replace":
        raise MJPEGError("WDA did not return a MJPEG stream")
    boundary = fields.get_boundary()
    if not boundary or not 1 <= len(boundary) <= 70 or any(not 33 <= ord(c) <= 126 for c in boundary):
        raise MJPEGError("WDA MJPEG stream has no valid boundary")
    boundary = boundary.encode("ascii")
    markers = {b"--" + boundary}
    if boundary.startswith(b"--"):
        # WebDriverAgent declares '--BoundaryString' and sends it verbatim.
        markers.add(boundary)
    return markers


def _to_png(jpeg: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(jpeg), formats=("JPEG",)) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise MJPEGError("WDA MJPEG decoded image exceeds size limit")
            with ImageOps.exif_transpose(image) as oriented, io.BytesIO() as output:
                oriented.save(output, format="PNG", compress_level=1)
                return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise MJPEGError("WDA MJPEG frame could not be decoded") from exc


async def mjpeg_packets(url: str, *, transport=None) -> AsyncIterator[tuple[bytes, float]]:
    """Yield JPEG packets and host receipt times without decoding or waiting for WDA checks."""
    endpoint = canonical_wda_endpoint(url)
    try:
        async with httpx.AsyncClient(timeout=4, trust_env=False, transport=transport) as client:
            async with client.stream("GET", endpoint + "/") as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise MJPEGError("WDA MJPEG response encoding is unsupported")
                markers = _boundary_markers(response.headers.get("content-type", ""))
                stream = _MultipartStream(response.aiter_raw())
                while True:
                    async with asyncio.timeout(_FRAME_TIMEOUT_S):
                        jpeg = await stream.jpeg(markers)
                        received = time.monotonic()
                        if jpeg is None:
                            return
                    yield jpeg, received
    except (httpx.HTTPError, TimeoutError) as exc:
        raise MJPEGError(f"WDA MJPEG connection failed: {type(exc).__name__}") from exc


async def decode_mjpeg_frame(jpeg: bytes) -> bytes:
    return await asyncio.to_thread(_to_png, jpeg)


async def mjpeg_frames(url: str, *, transport=None) -> AsyncIterator[tuple[bytes, float]]:
    """Yield decoded frames for the explicit CLI connection check."""
    async with aclosing(mjpeg_packets(url, transport=transport)) as packets:
        async for jpeg, received in packets:
            yield await decode_mjpeg_frame(jpeg), received
