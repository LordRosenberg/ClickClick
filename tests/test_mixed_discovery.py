"""Mixed local device discovery must isolate a slow go-ios provider from ADB."""

import asyncio
from types import SimpleNamespace

from driver import pool as pool_module
from driver.go_ios import GoIOSBridge
from driver.pool import DriverPool
from shared.config import Settings


def local_pool(**settings):
    return DriverPool(Settings(
        _env_file=None, driver_url="", driver_urls_json="", use_fixture_driver=False, **settings,
    ))


async def android_devices():
    return [{"serial": "android-only", "state": "device"}]


def keys(rows):
    return [row["key"] for row in rows]


async def test_slow_ios_probe_is_single_flight_and_android_returns_first(monkeypatch):
    release = asyncio.Event()
    calls = 0

    async def iphones(self):
        nonlocal calls
        calls += 1
        await release.wait()
        return ["ABCD"]

    monkeypatch.setattr("driver.adb.describe_devices_async", android_devices)
    monkeypatch.setattr(GoIOSBridge, "devices", iphones)
    pool = local_pool()
    try:
        lists = await asyncio.wait_for(asyncio.gather(*(pool.inventory() for _ in range(4))), 1)
        assert all(keys(rows) == ["android-only"] for rows in lists)
        assert calls == 1

        release.set()
        assert keys(await pool.ios_inventory(wait=True)) == ["ios:ABCD"]
        assert keys(await pool.inventory()) == ["android-only", "ios:ABCD"]
        assert calls == 1
    finally:
        await pool.stop_inventory()


async def test_stale_ios_snapshot_expires_while_refresh_is_pending(monkeypatch):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(pool_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    release = asyncio.Event()
    calls = 0

    async def iphones(self):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ["ABCD"]
        await release.wait()
        raise OSError("USB scan failed")

    monkeypatch.setattr("driver.adb.describe_devices_async", android_devices)
    monkeypatch.setattr(GoIOSBridge, "devices", iphones)
    pool = local_pool()
    try:
        assert keys(await pool.ios_inventory(wait=True)) == ["ios:ABCD"]
        clock.now += pool_module.IOS_DISCOVERY_REFRESH_S
        assert keys(await pool.inventory()) == ["android-only", "ios:ABCD"]
        clock.now += pool_module.IOS_DISCOVERY_MAX_AGE_S
        assert keys(await pool.inventory()) == ["android-only"]
        release.set()
        assert await pool.ios_inventory(wait=True) == []
        assert calls == 2
    finally:
        await pool.stop_inventory()


async def test_disabling_ios_keeps_the_optional_probe_inactive(monkeypatch):
    async def unexpected(self):
        raise AssertionError("disabled iOS discovery started")

    monkeypatch.setattr("driver.adb.describe_devices_async", android_devices)
    monkeypatch.setattr(GoIOSBridge, "devices", unexpected)
    pool = local_pool(ios_enabled=False)
    assert keys(await pool.inventory()) == ["android-only"]
    assert await pool.ios_inventory(wait=True) == []
    assert pool._ios_discovery_task is None


async def test_ios_only_inventory_waits_for_its_scan_with_a_deadline(monkeypatch):
    cancelled = asyncio.Event()

    async def iphones(self):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def unexpected_adb():
        raise AssertionError("iOS-only mode contacted ADB")

    monkeypatch.setattr(pool_module, "IOS_DISCOVERY_TIMEOUT_S", 0.05)
    monkeypatch.setattr("driver.adb.describe_devices_async", unexpected_adb)
    monkeypatch.setattr(GoIOSBridge, "devices", iphones)
    pool = local_pool(platform="ios", ios_enabled=False)
    assert await asyncio.wait_for(pool.inventory(), 1) == []
    assert cancelled.is_set()


async def test_shutdown_cancels_and_reaps_a_pending_ios_probe(monkeypatch):
    cancelled = asyncio.Event()

    async def iphones(self):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr("driver.adb.describe_devices_async", android_devices)
    monkeypatch.setattr(GoIOSBridge, "devices", iphones)
    pool = local_pool()
    assert keys(await pool.inventory()) == ["android-only"]
    await pool.stop_inventory()
    assert cancelled.is_set()
    assert pool._ios_discovery_task is None
