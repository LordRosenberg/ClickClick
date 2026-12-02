"""Verify implicit task selection with mixed device inventories."""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from tests.test_task_pause import app  # noqa: F401 - pytest fixture


ANDROID = {"key": "android-1", "serial": "android-1"}
IPHONE = {"key": "hub/ios:AAAA", "serial": "ios:AAAA", "platform": "ios"}


@pytest.fixture
def mixed_assistant(app, monkeypatch):
    settings = app.state.settings
    settings.models_json = '{"test":{"provider":"openai","api_key":"test-secret"}}'
    settings.default_model = "test"
    settings.manager_model = ""
    settings.executor_model = ""
    pool = app.state.driver_pool
    devices = [ANDROID, IPHONE]
    readiness = {}

    async def inventory():
        return list(devices)

    async def run_task(_):
        return None

    monkeypatch.setattr(pool, "inventory", inventory)
    monkeypatch.setattr(pool, "environment_status", readiness.get)
    monkeypatch.setattr(app.state.orchestrator, "run_task", run_task)
    return app, devices, readiness


async def submit(client, request_key, device_ids=None):
    body = {"instruction": "goal", "request_key": request_key}
    if device_ids is not None:
        body["device_ids"] = device_ids
    return await client.post("/api/assistant/tasks", json=body)


@pytest.mark.parametrize("iphone_readiness", [
    None,
    {"status": "degraded", "serial": "ios:AAAA"},
    {"status": "unknown", "reason": "ios_readiness_expired"},
    {"status": "ready", "serial": "ios:BBBB"},
    {"status": "start_required", "serial": "ios:AAAA", "managed_runtime_configured": False},
])
async def test_unprepared_iphone_does_not_break_android_auto_selection(mixed_assistant, iphone_readiness):
    app, _, readiness = mixed_assistant
    readiness[IPHONE["key"]] = iphone_readiness
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://console") as client:
        response = await submit(client, "android-auto")
    assert response.status_code == 200, response.text
    assert response.json()["tasks"][0]["device_id"] == ANDROID["key"]


@pytest.mark.parametrize("iphone_readiness", [
    {"status": "ready", "serial": "ios:AAAA"},
    {"status": "start_required", "serial": "ios:AAAA", "managed_runtime_configured": True},
])
async def test_prepared_iphone_is_selected_when_only_eligible(mixed_assistant, iphone_readiness):
    app, devices, readiness = mixed_assistant
    devices[:] = [IPHONE]
    readiness[IPHONE["key"]] = iphone_readiness
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://console") as client:
        response = await submit(client, "ios-auto")
    assert response.status_code == 200, response.text
    assert response.json()["tasks"][0]["device_id"] == IPHONE["key"]


async def test_both_platforms_eligible_requires_explicit_selection(mixed_assistant):
    app, devices, readiness = mixed_assistant
    readiness[IPHONE["key"]] = {"status": "ready", "serial": "ios:AAAA"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://console") as client:
        ambiguous = await submit(client, "mixed")
        assert ambiguous.status_code == 409
        assert ambiguous.json()["detail"] == "select device_ids explicitly using get_status"
        explicit = await submit(client, "mixed", [IPHONE["key"]])
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["tasks"][0]["device_id"] == IPHONE["key"]
        devices.clear()
        readiness.clear()
        replay = await submit(client, "mixed")
        assert replay.status_code == 200, replay.text
        assert replay.json()["replayed"] is True
        assert replay.json()["tasks"][0]["task_id"] == explicit.json()["tasks"][0]["task_id"]


async def test_explicit_ios_discovery_does_not_hold_android_admission_lock(mixed_assistant, monkeypatch):
    app, _, _ = mixed_assistant
    entered = asyncio.Event()
    release = asyncio.Event()
    waits = []

    async def ios_inventory(*, wait):
        waits.append(wait)
        entered.set()
        await release.wait()
        return [IPHONE]

    monkeypatch.setattr(app.state.driver_pool, "ios_inventory", ios_inventory, raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://console") as client:
        ios = asyncio.create_task(submit(client, "ios-explicit", [IPHONE["key"]]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            android = await asyncio.wait_for(submit(client, "android-explicit", [ANDROID["key"]]), timeout=1)
            assert android.status_code == 200, android.text
        finally:
            release.set()
            ios_response = await ios
        assert ios_response.status_code == 200, ios_response.text
        replay = await submit(client, "ios-explicit", [IPHONE["key"]])
        assert replay.status_code == 200, replay.text
        assert replay.json()["replayed"] is True
    assert waits == [True]
