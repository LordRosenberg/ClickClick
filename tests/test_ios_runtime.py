"""Offline contracts only: synthetic accessibility facts and mock WDA/processes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from agent.action_observation import ActionObservationTransaction
from agent.decision_context import render_executor_observation_v2, render_planner_observation_v2
from agent.session import ExecutorActionCapabilities, executor_action_variants_schema
from driver.android import AndroidDriver
from driver.factory import get_driver
from driver.go_ios import GoIOSBridge
from driver.ios import IOSDriver
from driver.ios_tree import decode_tree, native_bool
from driver.mobile import resolve_xy, scroll_coords, viewport
from driver.pool import DriverPool
from driver.wda import WDAClient, WDAError
from perception.normalizer import normalize_a11y_tree
from perception.observation import ObservationBuilder
from shared.config import Settings
from shared.schemas import Action, CanonicalUI, EffectOutcome, UIElement


def source():
    return {
        "type": "Application",
        "rect": {"x": 0, "y": 0, "width": 200, "height": 400},
        "children": [
            {
                "type": "Button",
                "label": "Open",
                "rawIdentifier": "open",
                "isEnabled": "1",
                "isVisible": "1",
                "rect": {"x": 10, "y": 20, "width": 80, "height": 40},
            },
            {
                "type": "TextField",
                "value": "initial",
                "isEnabled": "1",
                "isVisible": "1",
                "rect": {"x": 20, "y": 100, "width": 160, "height": 40},
            },
        ],
    }


class Phone:
    def __init__(self):
        self.calls = []
        self.tree = source()
        self.fail_tree = False
        self.lose_value = False
        self.orientation_changed = False
        self.orientation_reads = 0
        output = BytesIO()
        Image.new("RGB", (600, 1200), "white").save(output, format="PNG")
        self.png = output.getvalue()

    def handle(self, request):
        self.calls.append((request.method, request.url.path, json.loads(request.content or b"{}")))
        path = request.url.path
        value = None
        if path == "/status":
            value = {"ready": True}
        elif path == "/wda/locked":
            value = False
        elif path == "/session":
            value = {"sessionId": "session-a", "capabilities": {}}
        elif path.endswith("/wda/activeAppInfo"):
            value = {"bundleId": "com.example.phone", "pid": 42}
        elif path.endswith("/window/size"):
            value = {"width": 200, "height": 400}
        elif path.endswith("/orientation"):
            self.orientation_reads += 1
            value = (
                "LANDSCAPE"
                if self.orientation_changed and self.orientation_reads % 2 == 0
                else "PORTRAIT"
            )
        elif path.endswith("/source"):
            if self.fail_tree:
                return httpx.Response(200, json={"value": {"error": "unknown error"}})
            assert request.url.params["format"] == "json"
            value = self.tree
        elif path.endswith("/screenshot"):
            value = base64.b64encode(self.png).decode()
        elif path.endswith("/element/active"):
            value = {"element-6066-11e4-a52e-4f735466cecf": "active-field"}
        elif path.endswith("/element/active-field/rect"):
            value = self.tree["children"][1]["rect"]
        elif path.endswith("/element/active-field/name"):
            value = "XCUIElementTypeTextField"
        elif path.endswith("/value") and self.lose_value:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json={"value": value})

    def driver(self, udid="0000-AAAA"):
        return IOSDriver(
            udid,
            client=WDAClient("http://127.0.0.1:8100", transport=httpx.MockTransport(self.handle)),
        )


@pytest.mark.parametrize(
    "value,expected", [("0", False), ("1", True), (False, False), (None, None)]
)
def test_native_boolean_facts(value, expected):
    assert native_bool(value) is expected


def test_shared_android_geometry_and_index_parity():
    ui = CanonicalUI(elements=[UIElement(index=4, bounds=[10, 20, 110, 60])])
    android = AndroidDriver(serial="offline")
    android.set_last_ui(ui)
    android._last_frame_geometry = (600, 1200)
    assert (
        android._resolve_xy(Action(type="tap", index=4))
        == resolve_xy(Action(type="tap", index=4), ui)
        == (60, 40)
    )
    assert android._scroll_viewport() == viewport((600, 1200), ui)
    for direction in ("up", "down", "left", "right"):
        assert android._scroll_coords(direction) == scroll_coords(direction, (600, 1200))
    assert resolve_xy(Action(type="tap", index=9), ui) == (None, None)
    assert scroll_coords("down", None) is None


def test_decoder_retina_states_password_and_no_invented_identity():
    raw = source()
    raw["children"][1].update(type="SecureTextField", value="secret", isFocused="0")
    tree = decode_tree(raw, pixels=(600, 1200), points=(200, 400))
    ui = normalize_a11y_tree(tree, platform="ios")
    assert ui.platform == "ios" and ui.app_id == ""
    assert ui.elements[0].bounds == [30, 60, 270, 180]
    field = ui.elements[1]
    assert field.text == "" and field.states["password"] is True
    assert field.states["focused"] is False
    assert field.node_handle == ""


async def test_status_is_read_only_and_session_created_once_concurrently():
    phone = Phone()
    driver = phone.driver()
    assert (await driver.readiness())["status"] == "ready"
    assert all(c[0] == "GET" for c in phone.calls)
    await asyncio.gather(driver.client.ensure_session(), driver.client.ensure_session())
    assert len([c for c in phone.calls if c[:2] == ("POST", "/session")]) == 1
    await driver.client.close()


async def test_transaction_reuses_common_package_role_inputs_and_point_dispatch():
    phone = Phone()
    driver = phone.driver()
    transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
    before = await transaction.observe_current()
    assert before.ui.platform == "ios"
    assert before.accepted and not before.index_actionable
    assert before.capture_meta["tree_ownership_status"] == "missing"
    assert before.capture_meta["pixel_provider"] == "wda_screenshot"
    assert "Open" in render_executor_observation_v2(before)
    assert '"platform":"ios"' in render_planner_observation_v2(before).replace(" ", "")
    assert before.interaction_state.focused_editable is not None
    result, after = await transaction.act_and_observe(Action(type="tap_xy", x=150, y=300), before)
    assert result.success and result.receipt.effect_outcome == EffectOutcome.UNKNOWN
    tap = [c for c in phone.calls if c[1].endswith("/wda/tap")]
    assert len(tap) == 1 and tap[0][2] == {"x": 50, "y": 100}
    assert after.observation_id != before.observation_id
    await driver.client.close()


async def test_tree_failure_produces_shared_image_only_package():
    phone = Phone()
    phone.fail_tree = True
    driver = phone.driver()
    transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
    package = await transaction.observe_current()
    assert package.accepted and package.mode.value == "image-only"
    assert package.clean_png and not package.index_actionable
    await driver.client.close()


async def test_orientation_transition_disables_point_actions():
    phone = Phone()
    phone.orientation_changed = True
    driver = phone.driver()
    tree, _ = await driver.get_frame()
    assert tree["_capture"]["coordinate_compatible"] is False
    result = await driver.act(Action(type="tap_xy", x=20, y=20))
    assert not result.success and not result.detail["phases"]
    await driver.client.close()


async def test_indexed_replacement_is_unavailable_with_stock_wda_observations():
    phone = Phone()
    driver = phone.driver()
    async with driver.client.http:
        capabilities = ExecutorActionCapabilities.from_metadata(driver.capabilities)
        schema = executor_action_variants_schema(capabilities)
        replacement = next(
            variant for variant in schema["anyOf"]
            if variant["properties"]["type"]["enum"] == ["replace_text"]
        )
        assert "index" not in replacement["properties"]

        await driver.get_frame()
        prior_calls = len(phone.calls)
        result = await driver.act(Action(type="replace_text", index=1, text="填入"))
        assert not result.success and not result.receipt.dispatch_succeeded
        assert len(phone.calls) == prior_calls


@pytest.mark.parametrize("kind", ["type", "replace_text"])
async def test_focused_text_actions_only_write_the_active_native_editable(kind):
    phone = Phone()
    driver = phone.driver()
    async with driver.client.http:
        await driver.get_frame()
        result = await driver.act(Action(type=kind, text="填入"))
        assert result.success and result.receipt.dispatch_succeeded
        writes = [
            (path.rsplit("/", 1)[-1], data)
            for method, path, data in phone.calls
            if method == "POST" and "/element/active-field/" in path
        ]
        expected = [("value", {"value": ["填", "入"]})]
        if kind == "replace_text":
            expected.insert(0, ("clear", {}))
        assert writes == expected


async def test_partial_replace_response_loss_is_not_retried_and_invalidates_basis():
    phone = Phone()
    phone.lose_value = True
    driver = phone.driver()
    await driver.get_frame()
    result = await driver.act(Action(type="replace_text", text="hello"))
    assert not result.success and result.detail["dispatch_unknown"]
    assert result.detail["phases"][-2:] == [
        "/element/active-field/clear:acknowledged",
        "/element/active-field/value:sent",
    ]
    assert len([c for c in phone.calls if c[1].endswith("/value")]) == 1
    assert driver._points is None and driver._last_ui is None
    await driver.client.close()


@pytest.mark.parametrize(
    "action",
    [
        Action(type="back"),
        Action(type="key", key="menu"),
        Action(type="drag", x=1, y=2, x2=3, y2=4, hold_before_move=True),
    ],
)
async def test_unsupported_actions_never_dispatch(action):
    phone = Phone()
    driver = phone.driver()
    result = await driver.act(action)
    assert not result.success and phone.calls == []
    await driver.client.close()


async def test_lost_mutation_response_and_cancellation_do_not_replay():
    count = 0

    async def handle(request):
        nonlocal count
        count += 1
        if request.url.path == "/status":
            return httpx.Response(200, json={"value": {"ready": True}})
        if request.url.path == "/session":
            return httpx.Response(200, json={"value": {"sessionId": "s"}})
        raise httpx.ReadTimeout("lost", request=request)

    client = WDAClient("http://localhost:8100", transport=httpx.MockTransport(handle))
    with pytest.raises(WDAError) as error:
        await client.request("POST", "/wda/tap", {"x": 1, "y": 2})
    assert error.value.uncertain and count == 3
    client.session_id = ""
    await client.close()


async def test_external_session_is_not_replaced():
    calls = []

    def handle(request):
        calls.append(request.method)
        return httpx.Response(200, json={"sessionId": "external", "value": {"ready": True}})

    client = WDAClient("http://127.0.0.1:8100", transport=httpx.MockTransport(handle))
    with pytest.raises(WDAError, match="external session"):
        await client.ensure_session()
    assert calls == ["GET"]
    await client.close()


async def test_shared_transaction_preserves_uncertain_partial_replace():
    phone = Phone()
    driver = phone.driver()
    transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
    before = await transaction.observe_current()
    phone.lose_value = True
    result, after = await transaction.act_and_observe(
        Action(type="replace_text", text="中文"), before
    )
    assert result.receipt.effect_outcome == EffectOutcome.UNKNOWN
    assert not result.receipt.dispatch_succeeded
    assert after.accepted
    assert len([c for c in phone.calls if c[1].endswith("/value")]) == 1
    await driver.client.close()


async def test_cancelled_native_dispatch_discards_geometry_without_replay():
    phone = Phone()
    driver = phone.driver()
    await driver.get_frame()
    entered = asyncio.Event()

    async def blocked(request):
        if request.url.path.endswith("/wda/tap"):
            entered.set()
            await asyncio.Event().wait()
        return phone.handle(request)

    driver.client.http = httpx.AsyncClient(
        base_url="http://127.0.0.1:8100", transport=httpx.MockTransport(blocked)
    )
    action_task = asyncio.create_task(driver.act(Action(type="tap_xy", x=30, y=60)))
    await entered.wait()
    action_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await action_task
    assert driver._points is None and driver._last_ui is None
    driver.client.session_id = ""
    await driver.client.close()


@pytest.mark.parametrize(
    "action,endpoint",
    [
        (Action(type="double_tap", x=30, y=60), "/wda/doubleTap"),
        (Action(type="long_press", x=30, y=60), "/wda/touchAndHold"),
        (Action(type="scroll", direction="down"), "/wda/pressAndDragWithVelocity"),
        (Action(type="drag", x=30, y=60, x2=120, y2=180), "/wda/pressAndDragWithVelocity"),
        (Action(type="type", text="中文🙂"), "/element/active-field/value"),
        (Action(type="home"), "/wda/homescreen"),
    ],
)
async def test_common_action_dispatches_one_native_command(action, endpoint):
    phone = Phone()
    driver = phone.driver()
    await driver.get_frame()
    phone.calls.clear()
    result = await driver.act(action)
    mutations = [c for c in phone.calls if c[0] == "POST"]
    assert result.success and len(mutations) == 1 and mutations[0][1].endswith(endpoint)
    if action.type == "type":
        assert "".join(mutations[0][2]["value"]) == "中文🙂"
    if action.type == "scroll":
        assert mutations[0][2]["fromY"] > mutations[0][2]["toY"]
        assert mutations[0][2]["pressDuration"] == 0
    await driver.client.close()


class Process:
    def __init__(self, output=b"{}", *, block=False):
        self.returncode = None
        self.output = output
        self.block = block
        self.terminated = False

    async def communicate(self):
        if self.block:
            await asyncio.Event().wait()
        self.returncode = 0
        return self.output, b""

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.returncode = -1

    async def wait(self):
        return self.returncode


async def test_go_ios_udid_owned_processes_and_timeout_cleanup(tmp_path, monkeypatch):
    executable = tmp_path / "ios.exe"
    executable.write_bytes(b"fake")
    calls, processes, relay_events = [], [], []

    class Relay:
        def __init__(self, udid, *, device_port=8100):
            self.device_port = device_port
            relay_events.append(("bind", udid, device_port))

        async def start(self):
            relay_events.append(("start", self.device_port))
            return 41100 if self.device_port == 8100 else 41900

        async def close(self):
            relay_events.append(("close", self.device_port))

    async def spawn(*args, **kwargs):
        calls.append(args)
        assert kwargs["env"]["GO_IOS_AGENT_HOST"] == "127.0.0.1"
        assert "GO_IOS_PPROF" not in kwargs["env"]
        assert "USBMUXD_SOCKET_ADDRESS" not in kwargs["env"]
        process = Process(
            json.dumps([{"udid": "AAAA"}]).encode() if args[1:3] == ("tunnel", "ls") else b"{}"
        )
        processes.append(process)
        return process

    monkeypatch.setattr("driver.go_ios._tunnel_info_port", lambda: 41101)
    monkeypatch.setenv("GO_IOS_AGENT_HOST", "0.0.0.0")
    monkeypatch.setenv("GO_IOS_PPROF", "0.0.0.0:6060")
    monkeypatch.setenv("USBMUXD_SOCKET_ADDRESS", "tcp://10.0.0.1:27015")
    bridge = GoIOSBridge(str(executable), spawn=spawn, relay_factory=Relay)
    url = await bridge.start(
        "AAAA",
        bundle_id="com.runner",
        runner_id="com.runner.xctrunner",
        xctest="WebDriverAgentRunner.xctest",
        pair_records=tmp_path / "records",
    )
    assert url == "http://127.0.0.1:41100"
    assert len(bridge.owned) == 2
    assert [call[1] for call in calls] == ["tunnel", "tunnel", "runwda"]
    assert all(
        {"--udid=AAAA", "--tunnel-info-port=41101", "--tunnel-info-host=127.0.0.1"}.issubset(call)
        for call in calls
    )
    with pytest.raises(RuntimeError, match="MJPEG runtime is unavailable"):
        await bridge.mjpeg_endpoint("BBBB")
    assert await bridge.mjpeg_endpoint("AAAA") == "http://127.0.0.1:41900"
    assert await bridge.mjpeg_endpoint("AAAA") == "http://127.0.0.1:41900"
    await bridge.close()
    with pytest.raises(RuntimeError, match="MJPEG runtime is unavailable"):
        await bridge.mjpeg_endpoint("AAAA")
    assert relay_events == [
        ("bind", "AAAA", 8100), ("start", 8100), ("bind", "AAAA", 9100), ("start", 9100),
        ("close", 9100), ("close", 8100),
    ]
    assert all(p.terminated for p in processes if p.output == b"{}")
    blocked = Process(block=True)

    async def spawn_block(*args, **kwargs):
        return blocked

    bridge.spawn = spawn_block
    with pytest.raises(asyncio.TimeoutError):
        await bridge.run(["list"], timeout=0.01)
    assert blocked.terminated


async def test_mixed_pool_keys_resolvers_and_android_isolation(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        driver_url="",
        driver_urls_json="",
        data_dir=tmp_path,
        ios_wda_urls_json='{"AAAA":"http://127.0.0.1:8100"}',
    )

    async def androids():
        return [{"serial": "android-1", "state": "device"}]

    async def iphones(self):
        return ["AAAA"]

    async def apps(self, udid):
        return ["com.apple.Preferences"]

    async def labels(self, udid):
        return {"com.apple.Preferences": ["系统设置"]}

    monkeypatch.setattr("driver.adb.describe_devices_async", androids)
    monkeypatch.setattr(GoIOSBridge, "devices", iphones)
    monkeypatch.setattr(GoIOSBridge, "apps", apps)
    monkeypatch.setattr(GoIOSBridge, "app_labels", labels)
    pool = DriverPool(settings)
    assert [d["key"] for d in await pool.inventory()] == ["android-1", "ios:AAAA"]
    ios = pool.get("ios:AAAA")
    assert ios is pool.get("ios:AAAA") and isinstance(ios, IOSDriver)
    assert pool.lock_for("android-1") is not pool.lock_for("ios:AAAA")
    assert (await ios.resolve_installed_app("设置"))["package"] == "com.apple.Preferences"
    assert await ios.record_installed_app_selection("my settings", "com.apple.Preferences")
    assert (tmp_path / "app_aliases_ios_cache.json").exists()
    assert not (tmp_path / "app_aliases_cache.json").exists()
    assert await ios.validate_installed_app("com.apple.Preferences")
    assert not await ios.validate_installed_app("com.unknown")
    found = await ios.search_installed_apps("系统设置")
    assert found[0]["package"] == "com.apple.Preferences"
    assert isinstance(get_driver(settings, serial="ios:AAAA"), IOSDriver)
    await ios.client.close()


async def test_missing_adb_does_not_hide_iphone_and_readiness_does_not_install(monkeypatch):
    async def no_adb():
        raise FileNotFoundError("adb missing")

    async def iphones(self):
        return ["AAAA"]

    monkeypatch.setattr("driver.adb.describe_devices_async", no_adb)
    monkeypatch.setattr(GoIOSBridge, "devices", iphones)
    settings = Settings(
        _env_file=None, driver_url="", driver_urls_json="", accessibility_collector_enabled=False
    )
    pool = DriverPool(settings)
    assert [d["key"] for d in await pool.inventory()] == ["ios:AAAA"]
    phone = Phone()
    driver = phone.driver(udid="AAAA")
    pool._drivers["ios:AAAA"] = driver
    result = await pool.ensure_environment("ios:AAAA")
    assert result["device_ready"] and result["platform"] == "ios"
    assert all(c[0] == "GET" for c in phone.calls)
    await driver.client.close()


async def test_ios_rpc_capture_and_action_preserve_common_transport():
    from agent.driver_client import DriverClient
    from driver.observation_deadline import ObservationDeadline
    from driver.rpc_server import create_driver_app

    phone = Phone()
    driver = phone.driver()
    remote = DriverClient(
        "http://driver.test", transport=httpx.ASGITransport(app=create_driver_app(driver))
    )
    tree, pixels, metadata = await remote.capture_deadline_frame(
        ObservationDeadline("current", 2000)
    )
    assert metadata["platform"] == "ios" and pixels == phone.png
    assert tree["_capture"]["complete"]
    result = await remote.act(Action(type="tap_xy", x=30, y=60))
    assert result.success
    await driver.client.close()


@pytest.mark.parametrize("host", ["win32", "darwin"])
async def test_go_ios_uses_common_host_process_options(tmp_path, monkeypatch, host):
    from driver import processes

    monkeypatch.setattr(processes, "platform", host)
    monkeypatch.setattr(processes.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    executable = tmp_path / "ios"
    executable.write_bytes(b"fake")
    options = []

    async def spawn(*args, **kwargs):
        options.append(kwargs)
        return Process(b'{"deviceList": []}')

    assert await GoIOSBridge(str(executable), spawn=spawn).devices() == []
    assert ("creationflags" in options[0]) == (host == "win32")


def test_optional_packaged_go_ios_requires_digest_and_version(tmp_path):
    from scripts.build_desktop import ios_asset

    binary = tmp_path / "ios"
    binary.write_bytes(b"test executable")
    (tmp_path / "LICENSE").write_text("Synthetic upstream license fixture", encoding="utf-8")
    with pytest.raises(ValueError):
        ios_asset(tmp_path / "payload", binary, "test-version", "wrong")
    result = ios_asset(
        tmp_path / "payload",
        binary,
        "test-version",
        hashlib.sha256(binary.read_bytes()).hexdigest(),
    )
    assert result["version"] == "test-version"
    assert len(list((tmp_path / "payload/tools/go-ios").iterdir())) == 1


async def test_go_ios_apps_uses_json_not_human_list_output(tmp_path):
    executable = tmp_path / "ios"
    executable.write_bytes(b"fake")
    calls = []

    async def spawn(*args, **kwargs):
        calls.append(args)
        return Process(
            json.dumps([{"CFBundleIdentifier": "com.test", "CFBundleDisplayName": "测试"}]).encode()
        )

    labels = await GoIOSBridge(str(executable), spawn=spawn).app_labels("AAAA")
    assert labels == {"com.test": ["测试"]}
    assert calls[0][1:] == ("apps", "--all", "--udid=AAAA")


async def test_setup_doctor_is_read_only_and_install_requires_explicit_command(
    tmp_path, monkeypatch
):
    from driver import ios_setup

    executable = tmp_path / "ios"
    executable.write_bytes(b"fake")
    calls = []

    class Bridge:
        def __init__(self, executable):
            self.executable = executable

        async def run(self, args, **kwargs):
            calls.append((args, kwargs))
            if args == ["info"]:
                return {"ProductVersion": "latest-stable-fixture"}
            return {"version": "fixture"}

        async def devices(self):
            return ["AAAA"]

    monkeypatch.setattr(ios_setup, "GoIOSBridge", Bridge)
    result = await ios_setup.execute(
        SimpleNamespace(command="doctor", go_ios=str(executable), udid="AAAA")
    )
    assert result["physical_acceptance"] == "pending"
    assert result["device_info"]["versions"]["ProductVersion"] == "latest-stable-fixture"
    assert [call[0] for call in calls] == [
        ["version"],
        ["info"],
        ["devmode", "get"],
        ["apps", "--all"],
    ]
    calls.clear()
    signed = tmp_path / "signed.ipa"
    signed.write_bytes(b"fixture")
    await ios_setup.execute(
        SimpleNamespace(
            command="install-runner", go_ios=str(executable), udid="AAAA", signed_runner=str(signed)
        )
    )
    assert calls == [(["install", f"--path={signed}"], {"udid": "AAAA", "timeout": 120})]


async def test_console_setup_keeps_android_authorization_and_lists_iphone(monkeypatch):
    from desktop import devices

    async def adb_rows(*args, **kwargs):
        return b"List of devices attached\nandroid unauthorized\n"

    async def ios_rows(self):
        return ["AAAA"]

    monkeypatch.setattr("driver.adb._run_async", adb_rows)
    monkeypatch.setattr(GoIOSBridge, "devices", ios_rows)
    monkeypatch.setattr(devices, "get_settings", lambda: Settings(_env_file=None))
    result = await devices.inventory()
    assert [d["serial"] for d in result["devices"]] == ["android", "ios:AAAA"]
    assert result["devices"][0]["online"] is False
    assert result["guides"]["ios"]


async def test_locked_iphone_needs_operator_without_unlock_command():
    phone = Phone()

    async def handle(request):
        if request.url.path == "/wda/locked":
            return httpx.Response(200, json={"value": True})
        return phone.handle(request)

    driver = IOSDriver(
        "AAAA", client=WDAClient("http://localhost:8100", transport=httpx.MockTransport(handle))
    )
    assert (await driver.begin_task_session("task"))["status"] == "failed"
    assert all(c[0] == "GET" for c in phone.calls)
    assert driver._task == ""
    await driver.client.close()


def test_sparse_tree_unknown_focus_and_malformed_geometry_stay_explicit():
    raw = source()
    raw["children"] = []
    assert decode_tree(raw, pixels=(600, 1200), points=(200, 400))["children"] == []
    tree = decode_tree(source(), pixels=(600, 1200), points=(200, 400))
    assert "focused" not in tree["children"][1]
    raw["rect"]["width"] = float("nan")
    with pytest.raises(ValueError, match="rectangle"):
        decode_tree(raw, pixels=(600, 1200), points=(200, 400))


async def test_task_release_keeps_attached_runner_and_invalidates_old_basis():
    phone = Phone()
    driver = phone.driver()
    assert (await driver.begin_task_session("task-a"))["status"] == "ready"
    await driver.get_frame()
    generation = driver._generation
    assert (await driver.end_task_session("task-b"))["status"] == "not_owner"
    assert driver.client.session_id
    assert (await driver.end_task_session("task-a"))["status"] == "released"
    assert driver._generation > generation and driver._points is None
    assert driver.client is not None and not driver.bridge.owned
    calls = len(phone.calls)
    assert not (await driver.act(Action(type="tap_xy", x=20, y=20))).success
    assert len(phone.calls) == calls
    await driver.client.close()


async def test_optional_missing_go_ios_preserves_android_inventory(monkeypatch):
    async def android_rows():
        return [{"serial": "android-only", "state": "device"}]

    async def missing(self):
        raise FileNotFoundError("no optional binary")

    monkeypatch.setattr("driver.adb.describe_devices_async", android_rows)
    monkeypatch.setattr(GoIOSBridge, "devices", missing)
    pool = DriverPool(Settings(_env_file=None, driver_url="", driver_urls_json=""))
    assert [row["key"] for row in await pool.inventory()] == ["android-only"]


@pytest.mark.parametrize("payload", [42, {"deviceList": 42}, {"deviceList": "ABCD"}])
async def test_malformed_go_ios_list_preserves_android_inventory(monkeypatch, payload):
    from desktop import devices

    async def android_rows():
        return [{"serial": "android-only", "state": "device"}]

    async def adb_output(*args, **kwargs):
        return b"List of devices attached\nandroid-only device\n"

    async def malformed_output(self, arguments):
        assert arguments == ["list"]
        return payload

    settings = Settings(_env_file=None, platform="android", ios_enabled=True, driver_url="", driver_urls_json="")
    monkeypatch.setattr("driver.adb.describe_devices_async", android_rows)
    monkeypatch.setattr("driver.adb._run_async", adb_output)
    monkeypatch.setattr(GoIOSBridge, "run", malformed_output)
    monkeypatch.setattr(devices, "get_settings", lambda: settings)

    assert [row["key"] for row in await DriverPool(settings).inventory()] == ["android-only"]
    assert [row["serial"] for row in (await devices.inventory())["devices"]] == ["android-only"]


async def test_go_ios_list_ignores_malformed_rows(monkeypatch):
    async def output(self, arguments):
        return {"deviceList": ["AAAA", {"UDID": "bbbb-1234"}, 123, {"udid": ["CCCC"]}, "!", None]}

    monkeypatch.setattr(GoIOSBridge, "run", output)
    assert await GoIOSBridge().devices() == ["AAAA", "bbbb-1234"]


def test_ios_preview_is_unsupported_even_in_mixed_android_pool():
    from control_api.preview import preview_projection

    task = SimpleNamespace(id="task-ios", device_serial="ios:AAAA")
    projection = preview_projection(
        task,
        settings=Settings(_env_file=None),
        pool=SimpleNamespace(mode="android"),
        enabled=True,
        base_url="http://127.0.0.1:8080",
    )
    assert projection["preview_url"] is None
    assert projection["preview_support"]["reason"] == "unsupported_platform"


def test_equivalent_native_facts_use_identical_common_tree_and_image_processing():
    phone = Phone()
    packages = []
    for platform, provider in [("android", "adb_screencap"), ("ios", "wda_screenshot")]:
        tree = decode_tree(source(), pixels=(600, 1200), points=(200, 400))
        tree["_capture"] = {
            "platform": platform,
            "complete": True,
            "coordinate_compatible": True,
            "frame_geometry": [600, 1200],
            "pixel_provider": provider,
            "tree_index_eligible": False,
        }
        packages.append(
            ObservationBuilder().build(
                (tree, phone.png), app_id="com.example.phone", will_send_image=True
            )
        )
    android, ios = packages
    assert android.text_for_llm == ios.text_for_llm
    assert android.annotated_png == ios.annotated_png
    assert android.image_for_llm == ios.image_for_llm
    assert android.ui.model_dump(exclude={"platform"}) == ios.ui.model_dump(exclude={"platform"})


@pytest.mark.parametrize("installed", [True, False])
async def test_launch_uses_shared_resolver_and_only_installed_bundle(tmp_path, installed):
    from shared.app_resolver import NameResolver

    phone = Phone()
    driver = phone.driver()

    async def packages(serial):
        return ["com.apple.Preferences"] if installed else []

    seed = tmp_path / "aliases.json"
    seed.write_text('{"com.apple.Preferences":{"aliases":["设置"]}}', encoding="utf-8")
    driver._resolver = NameResolver(
        list_packages=packages, seed_path=seed, cache_path=tmp_path / "cache.json"
    )
    result = await driver.act(Action(type="launch", app="设置"))
    dispatches = [call for call in phone.calls if call[1].endswith("/wda/apps/launch")]
    assert result.success is installed
    assert len(dispatches) == int(installed)
    if installed:
        assert result.detail["resolved_package"] == "com.apple.Preferences"
        assert dispatches[0][2] == {"bundleId": "com.apple.Preferences"}
    await driver.client.close()
