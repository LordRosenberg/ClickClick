"""Offline checks for iOS configuration, binding and readiness integration."""

import json
from types import SimpleNamespace

import pytest

from desktop.files import write_json
from desktop.install import installed_environment
from driver.factory import _ios_wda_endpoints, get_driver
from driver.pool import IOS_READINESS_MAX_AGE_S, DriverPool
from shared.config import Settings


def test_installed_service_loads_ios_settings_from_durable_home(tmp_path, monkeypatch):
    home = tmp_path / "install"
    payload = home / "versions" / "1.0.0"
    monkeypatch.setattr("desktop.install.installed", lambda _: (payload, None, None))
    monkeypatch.setenv("CLICKCLICK_IOS_WDA_URLS_JSON", '{"BBBB":"http://127.0.0.1:8100"}')
    monkeypatch.setenv("CLICKCLICK_DRIVER_URL", "http://inherited.example")
    write_json(home / "data" / "ios.json", {
        "enabled": False,
        "go_ios_path": str(home / "ios.exe"),
        "wda_urls": {"AAAA": "http://127.0.0.1:8100"},
        "wda_bundle_id": "com.example.WebDriverAgent",
        "wda_runner_id": "com.example.WebDriverAgentRunner.xctrunner",
        "wda_xctest": "WebDriverAgentRunner.xctest",
        "driver_url": "http://unrelated.example",
    })

    env, workspace = installed_environment(home)

    assert workspace == payload / "app"
    assert env["CLICKCLICK_DRIVER_URL"] == ""
    assert env["CLICKCLICK_IOS_ENABLED"] == "false"
    assert env["CLICKCLICK_IOS_GO_IOS_PATH"] == str(home / "ios.exe")
    assert json.loads(env["CLICKCLICK_IOS_WDA_URLS_JSON"]) == {"AAAA": "http://127.0.0.1:8100"}
    assert env["CLICKCLICK_IOS_WDA_BUNDLE_ID"] == "com.example.WebDriverAgent"
    assert env["CLICKCLICK_IOS_WDA_RUNNER_ID"] == "com.example.WebDriverAgentRunner.xctrunner"
    assert env["CLICKCLICK_IOS_WDA_XCTEST"] == "WebDriverAgentRunner.xctest"
    assert "CLICKCLICK_IOS_DRIVER_URL" not in env


@pytest.mark.parametrize("address", [
    "http://127.0.0.1:8100/",
    "http://localhost:8100",
    "http://[::1]:8100",
])
def test_same_forwarded_port_cannot_bind_two_iphones(address):
    settings = json.dumps({"AAAA": "http://127.0.0.1:8100", "BBBB": address})
    with pytest.raises(ValueError, match="distinct WDA forwarding port"):
        _ios_wda_endpoints(settings)


def test_wda_endpoint_mapping_is_canonical_and_udid_case_insensitive():
    raw = json.dumps({"AAAA": "http://localhost:8100/", "BBBB": "http://[::1]:8101"})
    assert _ios_wda_endpoints(raw) == {
        "aaaa": "http://127.0.0.1:8100",
        "bbbb": "http://[::1]:8101",
    }
    with pytest.raises(ValueError, match="duplicate iPhone UDID"):
        _ios_wda_endpoints('{"AAAA":"http://127.0.0.1:8100","aaaa":"http://127.0.0.1:8101"}')


def test_ios_factory_requires_prefixed_device_binding():
    settings = Settings(_env_file=None, platform="ios", driver_url="", use_fixture_driver=False)
    with pytest.raises(ValueError, match="ios:<udid>"):
        get_driver(settings, serial="AAAA")


@pytest.mark.asyncio
async def test_remote_ios_readiness_does_not_depend_on_android_collector(monkeypatch):
    import httpx

    from agent.driver_client import DriverClient
    from driver.rpc_server import create_driver_app

    class Phone:
        async def reconcile_environment(self):
            return {"serial": "ios:AAAA", "status": "degraded", "reason": "WDA not ready"}

    transport = httpx.ASGITransport(app=create_driver_app(driver=Phone()))
    monkeypatch.setattr("agent.driver_client.DriverClient", lambda url, **kwargs: DriverClient(
        url, transport=transport, **kwargs,
    ))
    pool = DriverPool(Settings(
        _env_file=None, use_fixture_driver=False, driver_url="",
        driver_urls_json='[{"id":"lab","url":"http://driver"}]',
        accessibility_collector_enabled=False,
    ))

    result = await pool.ensure_environment("lab/ios:AAAA")

    assert result["status"] == "degraded"
    assert result["platform"] == "ios"
    assert result["device_ready"] is False
    assert "collector_ready" not in result


@pytest.mark.asyncio
async def test_idle_ios_readiness_expires_and_is_probed_again(monkeypatch):
    now = 100.0
    monkeypatch.setattr("driver.pool.time", SimpleNamespace(monotonic=lambda: now))
    pool = DriverPool(Settings(_env_file=None))
    serial = "ios:AAAA"

    class Phone:
        probes = 0

        async def reconcile_environment(self):
            self.probes += 1
            return {"serial": serial, "status": "ready" if self.probes == 1 else "degraded"}

    async def inventory():
        return [{"key": serial}]

    phone = Phone()
    monkeypatch.setattr(pool, "get", lambda _: phone)
    monkeypatch.setattr(pool, "inventory", inventory)

    assert (await pool.reconcile_environments())[serial]["device_ready"] is True
    now += IOS_READINESS_MAX_AGE_S - 1
    assert (await pool.reconcile_environments())[serial]["status"] == "ready"
    assert phone.probes == 1
    now += 1
    expired = pool.environment_status(serial)
    assert expired["reason"] == "ios_readiness_expired"
    assert expired["device_ready"] is False
    assert (await pool.reconcile_environments())[serial]["status"] == "degraded"
    assert phone.probes == 2


@pytest.mark.parametrize("reported", [None, "ios:BBBB"])
def test_ios_ready_result_requires_selected_device_identity(reported):
    result = DriverPool(Settings(_env_file=None)).record_environment_result(
        "lab/ios:AAAA", {"serial": reported, "status": "ready"},
    )

    assert result["reason"] == "ios_readiness_identity_unverified"
    assert result["device_ready"] is False


def test_managed_ios_preflight_is_distinct_from_live_readiness():
    result = DriverPool(Settings(_env_file=None)).record_environment_result(
        "lab/ios:AAAA", {"serial": "ios:aaaa", "status": "start_required"},
    )

    assert result["status"] == "start_required"
    assert result["device_ready"] is False


@pytest.mark.asyncio
async def test_ios_manual_readiness_refresh_updates_assistant_status(tmp_path, monkeypatch):
    import httpx

    from control_api.main import create_app

    monkeypatch.setattr("control_api.main.get_settings", lambda: Settings(
        _env_file=None, data_dir=tmp_path, driver_url="", use_fixture_driver=False,
    ))
    app = create_app()
    pool = app.state.driver_pool
    serial = "ios:AAAA"

    class Phone:
        async def reconcile_environment(self):
            return {"serial": serial, "status": "start_required"}

    async def inventory():
        return [{"key": serial, "serial": serial, "platform": "ios"}]

    monkeypatch.setattr(pool, "inventory", inventory)
    monkeypatch.setattr(pool, "get", lambda _: Phone())
    pool.record_environment_result(serial, {"serial": serial, "status": "degraded"})
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://console",
        ) as client:
            refreshed = await client.post(f"/api/devices/{serial}/initialize")
            status = await client.get("/api/assistant/status")

        assert refreshed.status_code == status.status_code == 200
        device = status.json()["devices"][0]
        assert device["platform"] == "ios"
        assert device["environment"] == refreshed.json()
        assert refreshed.json()["status"] == "start_required"
        assert refreshed.json()["device_ready"] is False
    finally:
        app.state.db.close()
