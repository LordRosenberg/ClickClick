"""Check local desktop bindings at the device, task and installation entrypoints."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from desktop import install
from desktop.files import write_json
from driver.go_ios import GoIOSBridge
from driver.pool import DriverPool
from scripts import build_desktop
from shared.config import Settings
from shared.recovery_store import RecoveryStore
from tests.test_task_pause import app
from test_native_desktop_driver import NativeFake


@pytest.mark.parametrize(("platform", "backend_path"), [
    ("windows", "driver.windows_desktop.WindowsBackend"),
    ("macos", "driver.macos_desktop.MacOSDesktopBackend"),
    ("linux", "driver.linux_desktop.LinuxDesktopBackend"),
])
async def test_local_inventory_preserves_mobile_bindings_and_adds_opted_in_desktop(
    tmp_path, monkeypatch, platform, backend_path,
):
    async def android():
        return [{"serial": "android-device", "state": "device"}]

    async def iphone(self):
        return ["ABCD"]

    class Backend(NativeFake):
        unsupported_action_fields = ("drag.duration_ms",)

        def __init__(self, *_):
            super().__init__()
            self.platform = platform

    desktop_id = f"desktop:{platform}"
    monkeypatch.setattr("driver.desktop_target.desktop_host_platform", lambda: platform)
    monkeypatch.setattr("driver.adb.describe_devices_async", android)
    monkeypatch.setattr(GoIOSBridge, "devices", iphone)
    monkeypatch.setattr(backend_path, Backend)
    settings = Settings(
        _env_file=None, data_dir=tmp_path, driver_url="", driver_urls_json="",
        desktop_control_enabled=True, desktop_target_app="notepad.exe",
        accessibility_collector_enabled=False,
    )
    pool = DriverPool(settings)
    try:
        assert [row["key"] for row in await pool.inventory()] == [
            "android-device", "ios:ABCD", desktop_id,
        ]
        driver = pool.get(desktop_id)
        assert pool.peek(desktop_id) is driver
        assert {"drag.duration_ms", "key.duration_ms", "scroll.duration_ms"} <= set(
            driver.capabilities["unsupported"]
        )
        assert pool.lock_for(desktop_id) is not pool.lock_for("android-device")
        with pytest.raises(KeyError):
            pool.get(f"other-host/{desktop_id}")
        status = await pool.ensure_environment(desktop_id)
        assert status["platform"] == platform and status["device_ready"]
        settings.desktop_control_enabled = False
        assert [row["key"] for row in await pool.inventory()] == ["android-device", "ios:ABCD"]
    finally:
        await pool.stop_inventory()


async def test_desktop_needs_explicit_selection_and_uses_native_task_policy(app):
    android_id, desktop_id = "android-1", "desktop:windows"
    pool = app.state.driver_pool

    async def inventory():
        return [
            {"serial": android_id, "key": android_id, "platform": "android", "state": "device"},
            {"serial": desktop_id, "key": desktop_id, "platform": "windows", "state": "device"},
        ]

    unblock = asyncio.Event()

    async def hold(_):
        await unblock.wait()

    pool.inventory = inventory
    app.state.orchestrator.run_task = hold
    settings = app.state.settings
    settings.models_json = '{"test":{"provider":"openai","api_key":"test-key"}}'
    settings.default_model = "test"
    settings.manager_model = ""
    settings.executor_model = ""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        try:
            implicit = await client.post("/api/assistant/tasks", json={
                "instruction": "Read the phone", "request_key": "implicit-mobile",
            })
            assert implicit.status_code == 200
            assert implicit.json()["tasks"][0]["device_id"] == android_id
            desktop = await client.post("/api/assistant/tasks", json={
                "instruction": "Enter text in Notepad", "request_key": "explicit-desktop",
                "device_ids": [desktop_id],
            })
            assert desktop.status_code == 200
            task = desktop.json()["tasks"][0]
            assert task["device_id"] == desktop_id
            assert not task["preview_url"]
            recovery = RecoveryStore(app.state.db).metadata(task["task_id"])
            assert recovery["recovery_policy"] == "disabled"
        finally:
            unblock.set()
            await asyncio.gather(*app.state.running_tasks.values(), return_exceptions=True)


def test_installed_profile_reads_desktop_scope(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    write_json(data / "desktop-target.json", {
        "enabled": True, "scope": "window", "target_app": "com.apple.TextEdit",
        "target_title": "Example", "focus_wait_s": 4,
    })
    monkeypatch.setattr(install, "installed", lambda _: (tmp_path, None, None))
    environment, _ = install.installed_environment(tmp_path)
    assert environment["CLICKCLICK_DESKTOP_CONTROL_ENABLED"] == "true"
    assert environment["CLICKCLICK_DESKTOP_SCOPE"] == "window"
    assert environment["CLICKCLICK_DESKTOP_TARGET_APP"] == "com.apple.TextEdit"
    assert environment["CLICKCLICK_DESKTOP_TARGET_TITLE"] == "Example"
    assert environment["CLICKCLICK_DESKTOP_FOCUS_WAIT_S"] == "4"


def test_windows_factory_selects_display_only_for_explicit_grant(tmp_path, monkeypatch):
    from driver import factory
    from driver.native_desktop import DesktopDisplay
    from shared.config import Settings

    display = DesktopDisplay("windows-session")
    monkeypatch.setattr(factory, "configured_desktop_serial", lambda _: "desktop:windows")
    monkeypatch.setattr("driver.windows_desktop.windows_display", lambda: display)
    class Backend:
        platform = "windows"

        def __init__(self, *, display=None):
            self.display = display

        async def input_context(self, window):
            return "focus"

        async def perform_bound(self, window, action, context):
            pass

    monkeypatch.setattr("driver.windows_desktop.WindowsBackend", Backend)
    config = Settings(_env_file=None, data_dir=tmp_path, desktop_target_app="editor.exe")
    driver = factory._build_desktop_driver(config, serial="desktop:windows")
    assert driver.capabilities["desktop_scope"] == "window"
    config.desktop_scope = "display"
    driver = factory._build_desktop_driver(config, serial="desktop:windows")
    assert driver.capabilities["desktop_scope"] == "display"
    assert driver.display is driver.backend.display is display


def test_macos_installer_builds_the_helper_for_the_host_architecture(tmp_path, monkeypatch):
    monkeypatch.setattr(build_desktop, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(build_desktop, "runtime_architecture", lambda: "aarch64")
    commands = []

    def run(command):
        commands.append(command)
        if command[0] == "xcrun":
            Path(command[-1]).write_bytes(b"helper")

    monkeypatch.setattr(build_desktop, "run", run)
    output = build_desktop.native_desktop_asset(tmp_path)
    assert output["platform"] == "macos"
    assert "arm64-apple-macosx14.0" in commands[0]
    assert commands[1][0] == "codesign"
    assert (tmp_path / "tools/native-desktop/ClickClickDesktop").read_bytes() == b"helper"
