import pytest

from agent.driver_client import DriverClient
from driver import adb
from driver.android import AndroidDriver
from driver.pool import DriverPool
from shared.config import Settings


@pytest.mark.asyncio
async def test_mixed_inventory_isolates_failed_hub_and_keeps_phone_routes(monkeypatch):
    async def local_android():
        return [{"serial": "phone", "state": "device"}]

    async def hub_inventory(self):
        if self.base_url == "http://offline":
            raise TimeoutError
        return [{"serial": "phone", "state": "device"}]

    monkeypatch.setattr(adb, "describe_devices_async", local_android)
    monkeypatch.setattr(DriverClient, "list_devices", hub_inventory)
    settings = Settings(
        _env_file=None, ios_enabled=False, platform="android", desktop_control_enabled=False,
        driver_url="", driver_include_local=True,
        driver_urls_json='[{"id":"unavailable","url":"http://offline"},{"id":"lab","url":"http://lab"}]',
    )
    pool = DriverPool(settings)
    assert [row["key"] for row in await pool.inventory()] == ["phone", "lab/phone"]
    assert isinstance(pool.get("phone"), AndroidDriver)
    remote = pool.get("lab/phone")
    assert remote.serial == "phone"
    assert remote.base_url == "http://lab"
    assert pool.lock_for("phone") is not pool.lock_for("lab/phone")


@pytest.mark.asyncio
async def test_remote_only_does_not_probe_local_devices(monkeypatch):
    async def unexpected_adb():
        pytest.fail("Remote-only mode must not enumerate local phones.")

    async def hub_inventory(self):
        return [{"serial": "phone", "state": "device"}]

    monkeypatch.setattr(adb, "describe_devices_async", unexpected_adb)
    monkeypatch.setattr(DriverClient, "list_devices", hub_inventory)
    pool = DriverPool(Settings(
        _env_file=None, platform="android", desktop_control_enabled=False,
        driver_url="http://lab", driver_urls_json="", driver_include_local=False,
    ))
    assert [row["key"] for row in await pool.inventory()] == ["default/phone"]
    assert pool.get("phone") is pool.get("default/phone")
