import asyncio
import plistlib
import socket
import struct

import pytest

from driver.usbmux_forward import USBMuxForward


_HEADER = struct.Struct("<IIII")


def _device(udid, device_id, connection_type="USB"):
    return {
        "DeviceID": device_id,
        "Properties": {"SerialNumber": udid, "ConnectionType": connection_type},
    }


async def _read_message(reader):
    length, version, kind, tag = _HEADER.unpack(await reader.readexactly(_HEADER.size))
    assert (version, kind) == (1, 8)
    return tag, plistlib.loads(await reader.readexactly(length - _HEADER.size))


async def _write_message(writer, tag, message):
    body = plistlib.dumps(message)
    writer.write(_HEADER.pack(_HEADER.size + len(body), 1, 8, tag) + body)
    await writer.drain()


@pytest.fixture
async def mux():
    class FakeMux:
        devices = []
        result = 0
        connects = []

        async def serve(self, reader, writer):
            try:
                tag, request = await _read_message(reader)
                assert request["MessageType"] == "ListDevices"
                await _write_message(writer, tag, {"DeviceList": self.devices})
                tag, request = await _read_message(reader)
                assert request["MessageType"] == "Connect"
                self.connects.append((request["DeviceID"], socket.ntohs(request["PortNumber"])))
                await _write_message(writer, tag, {"MessageType": "Result", "Number": self.result})
                if self.result == 0:
                    while data := await reader.read(1024):
                        writer.write(data.upper())
                        await writer.drain()
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        async def open(self):
            return await asyncio.open_connection("127.0.0.1", self.port)

    fake = FakeMux()
    server = await asyncio.start_server(fake.serve, "127.0.0.1", 0)
    fake.port = server.sockets[0].getsockname()[1]
    async with server:
        yield fake


@pytest.mark.parametrize("device_port", [8100, 9100])
async def test_loopback_listener_uses_fresh_usb_device_id_and_closes_active_client(mux, device_port):
    mux.devices = [_device("BBBB", 1), _device("AAAA", 2)]
    relay = USBMuxForward("AAAA", device_port=device_port, open_mux=mux.open)
    port = await relay.start()
    client_writer = None
    try:
        assert [sock.getsockname() for sock in relay._server.sockets] == [("127.0.0.1", port)]
        # Reconnection updates the target ID and assigns the old ID to a different iPhone.
        mux.devices = [_device("BBBB", 2), _device("AAAA", 3)]
        reader, client_writer = await asyncio.open_connection("127.0.0.1", port)
        client_writer.write(b"ping")
        await client_writer.drain()
        assert await asyncio.wait_for(reader.readexactly(4), 2) == b"PING"
        assert mux.connects == [(3, device_port)]
        await relay.close()
        assert await asyncio.wait_for(reader.read(), 2) == b""
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
    finally:
        await relay.close()
        if client_writer is not None:
            client_writer.close()
            await client_writer.wait_closed()


@pytest.mark.parametrize("devices", [
    [_device("BBBB", 2), _device("AAAA", 3, "Network")],
    [_device("AAAA", 2), _device("AAAA", 3)],
])
async def test_missing_or_ambiguous_usb_target_cannot_start_listener(mux, devices):
    mux.devices = devices
    relay = USBMuxForward("AAAA", open_mux=mux.open)
    with pytest.raises(RuntimeError, match="uniquely connected by USB"):
        await relay.start()
    assert relay._server is None
    assert not mux.connects


async def test_requested_port_collision_fails_instead_of_opening_another_listener(mux):
    mux.devices = [_device("AAAA", 2)]
    relay = USBMuxForward("AAAA", open_mux=mux.open)
    with pytest.raises(OSError):
        await relay.start(port=mux.port)
    assert relay._server is None


async def test_forward_closes_if_target_disappears_or_device_refuses_connect(mux):
    mux.devices = [_device("AAAA", 2)]
    relay = USBMuxForward("AAAA", open_mux=mux.open)
    port = await relay.start()
    try:
        mux.devices = [_device("BBBB", 2)]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            assert await asyncio.wait_for(reader.read(), 2) == b""
            assert not mux.connects
        finally:
            writer.close()
            await writer.wait_closed()
        mux.devices = [_device("AAAA", 3)]
        mux.result = 3
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            assert await asyncio.wait_for(reader.read(), 2) == b""
            assert mux.connects == [(3, 8100)]
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await relay.close()
