"""Offline RPC tests for fenced iPhone session lifecycle requests."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from agent.driver_client import DriverClient
from driver.execution_journal import ExecutionJournal
from driver.rpc_server import create_driver_app


class Phone:
    serial = "ios:AAAA"

    def __init__(self):
        self.lifecycle = asyncio.Lock()
        self.end_waiting = asyncio.Event()
        self.session = None

    async def begin_task_session(self, task_id, *, assert_owner=None):
        async with self.lifecycle:
            if assert_owner is not None:
                assert_owner()
            self.session = task_id
            return {"status": "ready", "serial": self.serial}

    async def end_task_session(self, task_id, *, assert_owner=None):
        self.end_waiting.set()
        async with self.lifecycle:
            if assert_owner is not None:
                assert_owner()
            self.session = None
            return {"status": "released"}


@pytest.fixture
def rpc(tmp_path, monkeypatch):
    opened = []

    def track_journal(path):
        journal = ExecutionJournal(path)
        opened.append(journal)
        return journal

    monkeypatch.setattr("driver.execution_journal.ExecutionJournal", track_journal)

    def client(driver, *, serial=None):
        pool = SimpleNamespace(
            _settings=SimpleNamespace(data_dir=tmp_path),
            get=lambda _: driver,
        )
        transport = httpx.ASGITransport(app=create_driver_app(pool=pool))
        return DriverClient("http://hub", serial=serial or driver.serial, transport=transport)

    yield client
    for journal in opened:
        journal.conn.close()


def session_owner(epoch, *, task_id="task", device_key="lab/ios:AAAA"):
    return {"device_key": device_key, "task_id": task_id, "epoch": epoch, "device_fence": epoch}


@pytest.mark.asyncio
async def test_stale_ios_end_cannot_release_new_epoch_for_same_task(rpc):
    phone = Phone()
    client = rpc(phone)

    assert (await client.recovery_capabilities())["ios_session_fencing"] is True
    assert (await client.fence_device("lab/ios:AAAA", 1, "task", 1))["quiescent"]
    assert (await client.begin_task_session("task", owner=session_owner(1)))["status"] == "ready"
    assert (await client.fence_device("lab/ios:AAAA", 2, "task", 2))["quiescent"]
    assert (await client.begin_task_session("task", owner=session_owner(2)))["status"] == "ready"

    stale = await client.end_task_session("task", owner=session_owner(1))
    assert "stale device input authority" in stale["reason"]
    assert phone.session == "task"
    assert (await client.end_task_session("task", owner=session_owner(2)))["status"] == "released"
    assert phone.session is None


@pytest.mark.asyncio
async def test_legacy_ios_end_queued_before_fence_cannot_release_owned_session(rpc):
    phone = Phone()
    client = rpc(phone)
    assert (await client.begin_task_session("task"))["status"] == "ready"

    async with phone.lifecycle:
        release = asyncio.create_task(client.end_task_session("task"))
        await asyncio.wait_for(phone.end_waiting.wait(), 1)
        assert (await client.fence_device("lab/ios:AAAA", 1, "task", 1))["quiescent"]

    stale = await release
    assert "requires its durable owner" in stale["reason"]
    assert phone.session == "task"
    assert (await client.end_task_session("task", owner=session_owner(1)))["status"] == "released"


@pytest.mark.asyncio
async def test_ios_owner_must_match_requested_task_and_routed_device(rpc):
    phone = Phone()
    client = rpc(phone)
    assert (await client.fence_device("lab/ios:AAAA", 1, "task", 1))["quiescent"]
    with pytest.raises(RuntimeError, match="does not match the routed task and device"):
        await client.begin_task_session("task", owner=session_owner(1, device_key="lab/ios:BBBB"))
    with pytest.raises(RuntimeError, match="does not match the routed task and device"):
        await client.begin_task_session("other-task", owner=session_owner(1))
    mismatched = rpc(phone, serial="ios:BBBB")
    with pytest.raises(RuntimeError, match="does not match the routed iPhone"):
        await mismatched.begin_task_session("task", owner=session_owner(1, device_key="lab/ios:BBBB"))
    assert phone.session is None


@pytest.mark.asyncio
async def test_android_legacy_lifecycle_still_accepts_plain_task_id(rpc):
    class Android:
        serial = "android-1"

        async def begin_task_session(self, task_id):
            return {"status": "active", "task_id": task_id}

        async def end_task_session(self, task_id):
            return {"status": "released", "task_id": task_id}

    client = rpc(Android())
    assert "ios_session_fencing" not in await client.recovery_capabilities()
    assert await client.begin_task_session("task") == {"status": "active", "task_id": "task"}
    assert await client.end_task_session("task") == {"status": "released", "task_id": "task"}
