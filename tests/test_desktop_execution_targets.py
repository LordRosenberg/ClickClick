from io import BytesIO
import os

from httpx import ASGITransport
from PIL import Image
import pytest

from agent.driver_client import DriverClient
from driver.cua_desktop import CuaDesktopBackend, CuaDesktopDriver, ToolReply
from driver.native_desktop import DesktopDriver
from driver.observation_deadline import ObservationDeadline
from driver.pool import DriverPool
from driver.rpc_server import create_driver_app
from shared.config import Settings
from shared.schemas import Action, TaskStatus
from test_native_desktop_driver import NativeFake
from tests.test_task_pause import app


class CuaFixture:
    def __init__(self):
        self.calls = []
        self.generation = object()
        self.fail_action = False
        self.effect = {"effect": "confirmed", "verified": True}
        self.window_id = 7
        self.coordinate_metadata = {"coordinate_frame": "window"}
        self.app_name = "Editor"
        self.additional_elements = []
        png = BytesIO()
        Image.new("RGB", (200, 100)).save(png, format="PNG")
        self.screenshot = png.getvalue()

    async def call(self, name, args):
        self.calls.append((name, args))
        if name == "list_windows":
            return ToolReply({"windows": [{
                "pid": os.getpid(), "window_id": self.window_id, "app_name": self.app_name,
                "title": "Draft", "bounds": {"x": 91, "y": 87, "width": 100, "height": 50},
            }]})
        if name == "get_window_state":
            return ToolReply({
                "pid": os.getpid(), "window_id": self.window_id, **self.coordinate_metadata,
                "screenshot_width": 200, "screenshot_height": 100,
                "snapshot_id": "s0001", "capture_id": "c0001", "ui_tree_revision": 3,
                "elements": [
                    {"element_index": 1, "label": "Save", "role": "button",
                     "frame": {"x": 900, "y": 600, "w": 10, "h": 5},
                     "screenshot_frame": {"x": 40, "y": 20, "w": 50, "h": 20}, "actions": ["press"]},
                    {"element_index": 2, "label": "secret", "role": "Edit", "is_password": True,
                     "screenshot_frame": {"x": 10, "y": 10, "w": 20, "h": 20}},
                    *self.additional_elements,
                ],
            }, self.screenshot)
        if self.fail_action:
            self.generation = object()
            raise TimeoutError
        return ToolReply(self.effect)

    async def close(self):
        self.generation = object()


def build_cua(tmp_path, tools, platform="windows"):
    driver = CuaDesktopDriver(
        CuaDesktopBackend(platform, tools, "Editor", "Draft"), target_app="Editor", target_title="Draft",
        resource_lock_path=tmp_path / "shared-input.lock",
    )
    driver.serial += ":cua"
    return driver


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "coordinate_metadata"), [
    ("windows", {"coordinate_frame": "window"}),
    ("linux", {"coordinate_frame": "window", "screenshot_frame_valid": True}),
    ("macos", {"screenshot_frame_valid": True}),
])
async def test_cua_snapshot_geometry_and_exact_background_dispatch(tmp_path, platform, coordinate_metadata):
    tools = CuaFixture()
    tools.coordinate_metadata = coordinate_metadata
    if platform == "windows":
        tools.app_name = "Editor.exe"
    driver = build_cua(tmp_path, tools, platform)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    tree, _ = await driver.get_frame()
    assert await driver.screenshot()
    assert tree["children"][0]["bounds"] == [40, 20, 90, 40]
    assert not tree["children"][1]["text"]
    assert not tree["_capture"]["capabilities"]["foreground_app_verified"]
    clicked = await driver.act(Action(type="tap_xy", x=65, y=30))
    assert clicked.success
    name, args = tools.calls[-1]
    assert name == "click"
    assert args["target"] == {"kind": "window", "pid": os.getpid(), "window_id": 7}
    assert (args["capture_id"], args["ui_tree_revision"], args["delivery_mode"], args["x"], args["y"]) == (
        "c0001", 3, "background", 65, 30,
    )
    await driver.end_task_session("task")


@pytest.mark.asyncio
async def test_cua_lost_reply_does_not_replay_or_reuse_prior_capture(tmp_path):
    tools = CuaFixture()
    driver = build_cua(tmp_path, tools)
    await driver.begin_task_session("task")
    await driver.get_frame()
    action = Action(type="tap_xy", x=65, y=30)
    tools.fail_action = True
    unknown = await driver.act(action)
    assert not unknown.success and unknown.detail["execution_result"] == "unknown"
    assert not (await driver.act(action)).success
    assert [name for name, _ in tools.calls].count("click") == 1
    tools.fail_action = False
    await driver.get_frame()
    tools.generation = object()
    assert not (await driver.act(action)).success
    assert [name for name, _ in tools.calls].count("click") == 1
    await driver.end_task_session("task")


@pytest.mark.asyncio
async def test_cua_refusal_does_not_escalate_and_native_shares_host_lease(tmp_path):
    tools = CuaFixture()
    cua = build_cua(tmp_path, tools)
    native = DesktopDriver(NativeFake(), target_app="notepad.exe", resource_lock_path=tmp_path / "shared-input.lock")
    assert (await cua.begin_task_session("background"))["status"] == "ready"
    assert (await native.begin_task_session("foreground"))["reason"] == "desktop_input_resource_busy"
    tools.effect = {"effect": "refused", "code": "background_unavailable",
                    "escalation": {"recommended": "foreground"}}
    await cua.get_frame()
    refused = await cua.act(Action(type="tap_xy", x=65, y=30))
    assert not refused.success and refused.message == "cua_background_action_refused:background_unavailable"
    assert [name for name, _ in tools.calls].count("click") == 1
    await cua.end_task_session("background")
    assert (await native.begin_task_session("foreground"))["status"] == "ready"
    await native.end_task_session("foreground")


@pytest.mark.asyncio
async def test_windows_cua_targets_the_selected_edit_without_cua_click_or_type(tmp_path):
    from driver.windows_background_edit import EditSelection

    tools = CuaFixture()
    tools.additional_elements = [{
        "element_index": 3, "label": "Editor", "role": "Edit",
        "frame": {"x": 141, "y": 107, "w": 35, "h": 10},
        "screenshot_frame": {"x": 100, "y": 40, "w": 70, "h": 20},
    }]
    driver = build_cua(tmp_path, tools)
    edit_calls = []
    selection = EditSelection(80, (141, 107, 176, 117), 4)

    class EditAPI:
        def select(self, window, x, y):
            edit_calls.append((window.window_id, x, y))
            return selection

        def insert(self, window, selected, text):
            edit_calls.append((window.window_id, selected, text))
            return EditSelection(80, selection.bounds, 4 + len(text))

    driver.backend._edit_driver = EditAPI()
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    await driver.get_frame()
    assert (await driver.act(Action(type="tap_xy", x=120, y=50))).success
    await driver.get_frame()
    assert (await driver.act(Action(type="type", text="中文"))).success
    assert edit_calls == [("7", 151, 112), ("7", selection, "中文")]
    assert all(name not in {"click", "type_text"} for name, _ in tools.calls)

    tools.generation = object()
    await driver.get_frame()
    refused = await driver.act(Action(type="type", text="重复"))
    assert not refused.success and refused.message == "windows_background_input_context_changed"
    assert len(edit_calls) == 2
    assert all(name not in {"click", "type_text"} for name, _ in tools.calls)
    await driver.end_task_session("task")


@pytest.mark.asyncio
async def test_exported_native_route_checks_enrollment_and_current_task(tmp_path, monkeypatch):
    monkeypatch.setattr("driver.desktop_target.desktop_host_platform", lambda: "windows")
    monkeypatch.setattr("driver.windows_desktop.WindowsBackend", NativeFake)
    settings = Settings(
        _env_file=None, data_dir=tmp_path, platform="windows", desktop_device_id="win-vm",
        desktop_control_enabled=True, desktop_export_enabled=True, desktop_target_app="notepad.exe",
    )
    pool = DriverPool(settings, force_local=True)
    app = create_driver_app(pool=pool)
    transport = ASGITransport(app=app)
    serial = "desktop:windows"
    client = DriverClient("http://guest", serial=serial, desktop_id="win-vm", transport=transport)
    assert [row["serial"] for row in await client.list_devices()] == [serial]
    wrong = DriverClient("http://guest", serial=serial, desktop_id="other-vm", transport=transport)
    with pytest.raises(RuntimeError, match="does not match"):
        await wrong.begin_task_session("wrong")
    with pytest.raises(RuntimeError, match="current task"):
        await client.get_frame()
    assert (await client.begin_task_session("right"))["status"] == "ready"
    assert (await client.get_frame())[1]
    _, image, metadata = await client.capture_deadline_frame(ObservationDeadline("test", 3000))
    assert image and metadata["host_capture_in_request"] is True
    assert (await client.act(Action(type="tap_xy", x=20, y=20))).success
    assert (await client.end_task_session("right"))["status"] == "released"
    with pytest.raises(RuntimeError, match="current task"):
        await client.get_frame()



@pytest.mark.asyncio
async def test_task_admission_reserves_both_routes_but_allows_another_device(app):
    import asyncio
    from httpx import AsyncClient

    pool = app.state.driver_pool
    app.state.settings.desktop_device_id = "office"
    phone, native, background = "phone", "desktop:windows", "desktop:windows:cua"

    async def inventory():
        return [{"serial": key, "key": key, "state": "device"} for key in (phone, native, background)]

    release = asyncio.Event()

    async def run(_):
        await release.wait()

    pool.inventory = inventory
    app.state.orchestrator.run_task = run
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://console") as client:
        try:
            duplicate = await client.post("/api/tasks", json={
                "instruction": "Read", "device_serials": [native, background],
            })
            assert duplicate.status_code == 409
            assert app.state.db.busy_serials() == {}
            independent = await client.post("/api/tasks", json={
                "instruction": "Read", "device_serials": [native, phone],
            })
            assert independent.status_code == 200
            keys = {task["device_serial"] for task in independent.json()["tasks"]}
            assert keys == {native, phone}
            devices = {row["key"]: row for row in (await client.get("/api/devices")).json()}
            assert devices[background]["busy_task_id"] == devices[native]["busy_task_id"]
            assert devices[phone]["busy_task_id"] != devices[native]["busy_task_id"]
            blocked = await client.post("/api/tasks", json={
                "instruction": "Read", "device_serials": [background],
            })
            assert blocked.status_code == 409
            owner = devices[native]["busy_task_id"]
            for status in (TaskStatus.PAUSED, TaskStatus.RECOVERING):
                app.state.db.update_task(owner, status=status)
                listed = {row["key"]: row for row in (await client.get("/api/devices")).json()}
                assert listed[background]["busy_task_id"] == owner
            app.state.db.update_task(owner, status=TaskStatus.CANCELLED)
            listed = {row["key"]: row for row in (await client.get("/api/devices")).json()}
            assert not listed[background]["busy"]
        finally:
            release.set()
            await asyncio.gather(*app.state.running_tasks.values(), return_exceptions=True)



@pytest.mark.asyncio
async def test_cua_transport_keeps_x11_and_bus_environment(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    mcp = pytest.importorskip("mcp")
    import mcp.client.stdio
    from driver.cua_desktop import CuaTools

    monkeypatch.setenv("DISPLAY", ":87")
    monkeypatch.setenv("XAUTHORITY", "/tmp/clickclick-xauth")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/tmp/clickclick-bus")
    monkeypatch.setenv("CLICKCLICK_TEST_UNRELATED_VARIABLE", "do-not-export")
    observed = {}

    @asynccontextmanager
    async def open_stdio(params):
        observed.update(params.env)
        yield (None, None)

    @asynccontextmanager
    async def open_session(*_):
        async def initialize():
            return None

        async def call_tool(name, arguments):
            assert name == "list_windows"
            return SimpleNamespace(structuredContent={"windows": []}, content=[], isError=False)

        yield SimpleNamespace(initialize=initialize, call_tool=call_tool)

    monkeypatch.setattr(mcp.client.stdio, "stdio_client", open_stdio)
    monkeypatch.setattr(mcp, "ClientSession", open_session)
    tools = CuaTools(tmp_path / "cua-driver")
    try:
        assert (await tools.call("list_windows", {})).data == {"windows": []}
        assert observed["DISPLAY"] == ":87"
        assert observed["XAUTHORITY"] == "/tmp/clickclick-xauth"
        assert observed["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/tmp/clickclick-bus"
        assert "CLICKCLICK_TEST_UNRELATED_VARIABLE" not in observed
    finally:
        await tools.close()
