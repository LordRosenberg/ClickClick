"""Forward a single USB device port to an owned IPv4 loopback listener."""

from __future__ import annotations

import asyncio
import os
import plistlib
import socket
import struct
from xml.parsers.expat import ExpatError


_LOOPBACK = "127.0.0.1"
_HEADER = struct.Struct("<IIII")
_PLIST_VERSION = 1
_PLIST_MESSAGE = 8
_MAX_MESSAGE = 1024 * 1024
_MAX_CLIENTS = 16
_HANDSHAKE_TIMEOUT = 5
_STREAM_IDLE_TIMEOUT = 60


async def _open_mux():
    # The mux daemon belongs to the local host, never an environment-selected host.
    if os.name == "nt":
        return await asyncio.open_connection(_LOOPBACK, 27015, family=socket.AF_INET)
    return await asyncio.open_unix_connection("/var/run/usbmuxd")


async def _exchange(reader, writer, tag, message, **fields):
    payload = plistlib.dumps({"MessageType": message, "ProgName": "ClickClick", **fields})
    header = _HEADER.pack(_HEADER.size + len(payload), _PLIST_VERSION, _PLIST_MESSAGE, tag)
    writer.write(header + payload)
    await writer.drain()
    header = await reader.readexactly(_HEADER.size)
    length, version, kind, returned_tag = _HEADER.unpack(header)
    if (
        not _HEADER.size < length <= _MAX_MESSAGE
        or (version, kind, returned_tag) != (_PLIST_VERSION, _PLIST_MESSAGE, tag)
    ):
        raise ValueError("invalid usbmux response header")
    content = await reader.readexactly(length - _HEADER.size)
    try:
        response = plistlib.loads(content)
    except (ValueError, ExpatError) as exc:
        raise ValueError("invalid usbmux response payload") from exc
    if not isinstance(response, dict):
        raise ValueError("invalid usbmux response payload")
    return response


async def _resolve_device(reader, writer, udid):
    reply = await _exchange(reader, writer, 1, "ListDevices")
    devices = reply.get("DeviceList")
    if not isinstance(devices, list):
        raise ValueError("usbmux ListDevices returned no inventory")
    matches = []
    for device in devices:
        properties = device.get("Properties") if isinstance(device, dict) else None
        if (
            isinstance(properties, dict)
            and properties.get("ConnectionType") == "USB"
            and str(properties.get("SerialNumber") or "").casefold() == udid.casefold()
        ):
            matches.append(device.get("DeviceID"))
    if len(matches) != 1 or type(matches[0]) is not int or not 0 < matches[0] <= 0xFFFFFFFF:
        raise ValueError("selected iPhone must be uniquely connected by USB")
    return matches[0]


async def _close_stream(writer):
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 1)
    except (OSError, TimeoutError):
        writer.transport.abort()


async def _copy_stream(reader, writer):
    while data := await asyncio.wait_for(reader.read(65536), _STREAM_IDLE_TIMEOUT):
        writer.write(data)
        await asyncio.wait_for(writer.drain(), _STREAM_IDLE_TIMEOUT)
    # Preserve a client's half-close so the device can still finish sending its response.
    if writer.can_write_eof():
        writer.write_eof()


class USBMuxForward:
    def __init__(self, udid: str, *, device_port: int = 8100, open_mux=None):
        if type(device_port) is not int or not 0 < device_port <= 65535:
            raise ValueError("invalid USB destination port")
        self.udid = udid
        self._device_port = device_port
        self._open_mux = open_mux or _open_mux
        self._server = None
        self._clients: dict[asyncio.Task, asyncio.StreamWriter] = {}

    async def check_device(self, *, timeout: float = _HANDSHAKE_TIMEOUT):
        writer = None
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await self._open_mux()
                await _resolve_device(reader, writer, self.udid)
        except (OSError, ValueError, EOFError, TimeoutError) as exc:
            raise RuntimeError(f"USB forward is unavailable: {exc}") from exc
        finally:
            if writer is not None:
                await _close_stream(writer)

    async def start(self, *, port: int = 0) -> int:
        if self._server is not None:
            raise RuntimeError("USB forward already started")
        await self.check_device()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "nt":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((_LOOPBACK, port))
            bound_port = listener.getsockname()[1]
            listener.setblocking(False)
            self._server = await asyncio.start_server(
                self._accept, sock=listener, backlog=_MAX_CLIENTS,
            )
        except BaseException:
            listener.close()
            raise
        return bound_port

    def _accept(self, reader, writer):
        if self._server is None or len(self._clients) >= _MAX_CLIENTS:
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._clients.pop)

    async def _serve(self, reader, writer):
        device_writer = None
        try:
            async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
                device_reader, device_writer = await self._open_mux()
                # Device IDs are daemon-local and can change on reconnect. Resolve for each
                # client and use the same mux connection for lookup and port attachment.
                device_id = await _resolve_device(device_reader, device_writer, self.udid)
                result = await _exchange(
                    device_reader, device_writer, 2, "Connect",
                    DeviceID=device_id, PortNumber=socket.htons(self._device_port),
                )
                number = result.get("Number")
                if result.get("MessageType") != "Result" or type(number) is not int or number != 0:
                    return
            copies = [
                asyncio.create_task(_copy_stream(reader, device_writer)),
                asyncio.create_task(_copy_stream(device_reader, writer)),
            ]
            try:
                await asyncio.gather(*copies)
            finally:
                for task in copies:
                    task.cancel()
                await asyncio.gather(*copies, return_exceptions=True)
        except (OSError, ValueError, EOFError, TimeoutError):
            # A client sees a closed connection and can use the regular WDA error path.
            pass
        finally:
            writers = [writer, device_writer] if device_writer is not None else [writer]
            await asyncio.gather(*(_close_stream(stream) for stream in writers))

    async def close(self):
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        clients = dict(self._clients)
        for client, writer in clients.items():
            # Also covers a task cancelled before its coroutine starts.
            writer.close()
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        await asyncio.wait_for(server.wait_closed(), 2)
