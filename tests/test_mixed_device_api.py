"""Mixed device controls through the normal Console HTTP routes."""

import asyncio

from httpx import ASGITransport, AsyncClient

from control_api.mcp_http import local_token
from driver.go_ios import GoIOSBridge
from tests.test_task_pause import app


async def test_console_ios_submission_waits_without_holding_android_admission(app):
    waiting = asyncio.Event()
    discovered = asyncio.Event()
    finish_tasks = asyncio.Event()
    pool = app.state.driver_pool
    android = {"serial": "android-1", "key": "android-1", "state": "device"}
    iphone = {"serial": "ios:ABCD", "key": "ios:ABCD", "platform": "ios", "state": "device"}

    async def scan_ios(*, wait=False):
        assert wait
        waiting.set()
        await discovered.wait()
        return [iphone]

    async def inventory():
        return [android, iphone] if discovered.is_set() else [android]

    async def run_task(_):
        await finish_tasks.wait()

    pool.ios_inventory = scan_ios
    pool.inventory = inventory
    app.state.orchestrator.run_task = run_task

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pending_iphone = asyncio.create_task(client.post("/api/tasks", json={
            "instruction": "iPhone task", "device_serials": ["ios:ABCD"], "request_key": "iphone",
        }))
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            response = await asyncio.wait_for(client.post("/api/tasks", json={
                "instruction": "Android task", "device_serials": ["android-1"], "request_key": "android",
            }), 5)
            assert response.status_code == 200
            assert response.json()["tasks"][0]["device_serial"] == "android-1"
            assert not pending_iphone.done()
            discovered.set()
            response = await asyncio.wait_for(pending_iphone, 5)
            assert response.status_code == 200
            assert response.json()["tasks"][0]["device_serial"] == "ios:ABCD"
            assert set(app.state.db.busy_serials()) == {"android-1", "ios:ABCD"}
        finally:
            discovered.set()
            finish_tasks.set()
            await asyncio.gather(pending_iphone, *app.state.running_tasks.values(), return_exceptions=True)


async def test_setup_lists_android_during_iphone_scan_and_both_afterwards(app, monkeypatch):
    settings = app.state.settings
    settings.use_fixture_driver = False
    settings.ios_enabled = True
    settings.platform = "android"
    settings.driver_url = ""
    settings.driver_urls_json = ""
    pool = app.state.driver_pool
    finish_scan = asyncio.Event()
    android_serial = "192.168.1.51:5555"

    async def android_output():
        return f"List of devices attached\n{android_serial} device\nother-android unauthorized\n".encode()

    async def adb_connect(args, *, timeout):
        assert args == ["adb", "connect", android_serial]
        return b"connected"

    async def find_iphone(self):
        await finish_scan.wait()
        return ["ABCD"]

    monkeypatch.setattr("desktop.devices._adb_inventory_output", android_output)
    monkeypatch.setattr("driver.adb.adb_bin", lambda: "adb")
    monkeypatch.setattr("driver.adb._run_async", adb_connect)
    monkeypatch.setattr(GoIOSBridge, "devices", find_iphone)
    headers = {"Authorization": f"Bearer {local_token(settings)}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=f"http://127.0.0.1:{settings.api_port}", headers=headers,
    ) as client:
        try:
            response = await asyncio.wait_for(client.get("/api/setup/devices"), 5)
            assert response.status_code == 200
            assert [row["serial"] for row in response.json()["devices"]] == [android_serial, "other-android"]
            response = await asyncio.wait_for(
                client.post("/api/setup/connect", json={"endpoint": android_serial}), 5,
            )
            assert response.status_code == 200 and response.json()["connected"]
            finish_scan.set()
            await pool.ios_inventory(wait=True)
            response = await client.get("/api/setup/devices")
            assert [row["serial"] for row in response.json()["devices"]] == [
                android_serial, "other-android", "ios:ABCD",
            ]
        finally:
            finish_scan.set()
            await pool.stop_inventory()
