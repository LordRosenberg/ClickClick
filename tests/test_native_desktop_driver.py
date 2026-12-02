"""Exercise the real observation/action transaction with a fake desktop."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from io import BytesIO
import json
import sys

import pytest
from PIL import Image

from agent.action_observation import ActionObservationTransaction
from agent.read_tools import make_observe_screen_handler
from agent.tool_registry import AgentRole, ToolExecutionContext, ToolStatus
from driver.native_desktop import DesktopDispatchError, DesktopDisplay, DesktopDriver, DesktopWindow, replace_through_worker
from driver.observation_deadline import ObservationDeadline, ObservationStageError
from perception.observation import ObservationBuilder
from shared.schemas import Action


class NativeFake:
    platform = "windows"

    def __init__(self):
        self.window = DesktopWindow("notepad.exe", 25, "100", (-100, 40, 0, 90), "Notes", "process-25")
        self.dispatched: list[tuple[DesktopWindow, Action]] = []
        self.no_tree = False
        self.tree_blocked = False
        self.dispatch_error = None
        self.input_started = asyncio.Event()
        self.input_release = asyncio.Event()
        self.block_input = False

    async def readiness(self):
        return {"status": "ready"}

    async def foreground(self):
        return self.window

    async def screenshot(self, window):
        output = BytesIO()
        Image.new("RGB", (200, 100), "white").save(output, format="PNG")
        return output.getvalue()

    async def accessibility(self, window):
        if self.tree_blocked:
            await asyncio.Event().wait()
        if self.no_tree:
            return None
        return [
            {"class": "Button", "text": "More", "bounds": [-90, 45, -60, 60], "clickable": True},
            {
                "class": "AXSecureTextField", "text": "private-value", "desc": "private-label",
                "bounds": [-50, 52, -35, 65], "editable": True, "focused": True,
                "children": [{"class": "Text", "text": "private-child", "bounds": [-50, 52, -35, 65]}],
            },
        ]

    async def perform(self, window, action):
        if self.block_input:
            self.input_started.set()
            await self.input_release.wait()
        if self.dispatch_error is not None:
            raise self.dispatch_error
        self.dispatched.append((window, action))


def driver_for(backend, **kwargs):
    return DesktopDriver(backend, target_app="notepad.exe", focus_timeout_s=0.03, **kwargs)


async def test_display_scope_keeps_lease_across_apps_and_requires_fresh_focus():
    class DisplayBackend(NativeFake):
        focus = "editor"

        async def input_context(self, window):
            return self.focus

        async def perform_bound(self, window, action, input_context):
            if input_context != self.focus:
                raise DesktopDispatchError("desktop_input_context_changed")
            await self.perform(window, action)

    display = DesktopDisplay("remote-session")
    backend = DisplayBackend()
    backend.window = display.surface((0, 0, 200, 100))
    driver = DesktopDriver(backend, display=display, focus_timeout_s=0.03)
    assert (await driver.begin_task_session("task"))["status"] == "ready"
    assert driver.capabilities["desktop_scope"] == "display"
    assert driver.capabilities["foreground_app_verified"] is False
    await driver.get_frame()
    backend.focus = "terminal"
    click = Action(type="tap_xy", x=32, y=24)
    stale = await driver.act(click)
    assert not stale.success and stale.detail["next_observation"] == "refresh_focus"
    assert backend.dispatched == []
    await driver.get_frame()
    assert (await driver.act(click)).success
    assert backend.dispatched == [(backend.window, click)]
    backend.window = DesktopDisplay("another-session").surface(backend.window.bounds)
    with pytest.raises(ObservationStageError):
        await driver.get_frame()


async def test_accessibility_replace_worker_passes_unicode_only_through_stdin():
    value = "替换\t✅\n"
    code = (
        "import sys; "
        f"print('\\\"verified\\\"' if sys.stdin.buffer.read() == {value.encode('utf-8')!r} else '\\\"unknown\\\"')"
    )
    result = await replace_through_worker([sys.executable, "-c", code], value, platform="test")
    assert result == "verified"


async def test_desktop_observation_transaction_tree_and_retina_coordinate_mapping():
    backend = NativeFake()
    driver = driver_for(backend, target_title="Notes")
    status = await driver.begin_task_session("task")
    assert status["status"] == "ready" and status["serial"] == "desktop:windows"
    transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
    first = await transaction.observe_current(attach_image=True)
    assert first.accepted and first.index_actionable
    assert first.ui.app_id == "notepad.exe" and first.ui.platform == "windows"
    more = next(node for node in first.ui.elements if node.text == "More")
    assert more.bounds == [20, 10, 80, 40]

    result, after = await transaction.act_and_observe(Action(type="tap", index=more.index), first)
    assert result.success and after.accepted
    expected = Action(type="tap_xy", index=more.index, x=-75, y=52.5)
    assert backend.dispatched == [(backend.window, expected)]


async def test_desktop_scroll_anchor_reuses_frame_mapping_and_unanchored_scroll_keeps_center():
    backend = NativeFake()
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    await driver.get_frame()
    assert (await driver.act(Action(type="scroll", direction="down", x=30, y=20))).success
    await driver.get_frame()
    assert (await driver.act(Action(type="scroll", direction="down"))).success
    assert [(action.x, action.y) for _, action in backend.dispatched] == [(-85, 50), (-50, 65)]


async def test_desktop_detail_uses_native_pixels_and_exposes_current_tile_coordinates():
    class NativeDetailBackend(NativeFake):
        async def native_screenshot(self, window):
            output = BytesIO()
            Image.new("RGB", (400, 200), "white").save(output, format="PNG")
            return output.getvalue()

    backend = NativeDetailBackend()
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    builder = ObservationBuilder()
    first = await ActionObservationTransaction(driver, builder).observe_current(attach_image=True)
    assert first.capture_meta["pixels_native_resolution"] is False
    context = ToolExecutionContext(AgentRole.EXECUTOR, "detail", {"active_package": first})
    observe = make_observe_screen_handler(driver=driver, builder=builder, artifacts=None, baseline_package=first)

    detail = await observe({"mode": "detail", "region": [.25, .25, .5, .5]}, context)

    assert detail.status == ToolStatus.SUCCEEDED
    assert detail.data["frame_geometry"] == [400, 200]
    current = context.state["active_package"]
    assert current.capture_meta["pixels_native_resolution"] is True
    assert current.observation_id != first.observation_id
    tile = detail.replacement_attachments[-1]
    assert tile.image_size == (100, 50) and tile.observation_id != current.observation_id
    assert tile.crop_box == (100, 50, 200, 100) and tile.actionable_coordinate_reference
    registry = context.state["observation_registry"]
    basis = registry.detail_basis(tile.observation_id, current.observation_id)
    assert basis.transform.transform_point(30, 20) == (130, 70)
    assert registry.detail_basis(tile.observation_id, first.observation_id) is None
    assert (await driver.act(Action(type="tap_xy", x=200, y=100))).success
    assert backend.dispatched[-1][1] == Action(type="tap_xy", x=-50, y=65)


async def test_owned_dialog_requires_a_fresh_frame_and_same_process_identity():
    backend = NativeFake()
    driver = driver_for(backend)
    root = backend.window
    await driver.begin_task_session("task")
    await driver.get_frame()
    backend.window = replace(root, window_id="101", owner_window_id=root.window_id)
    action = Action(type="tap_xy", x=30, y=20)
    assert not (await driver.act(action)).success
    assert backend.dispatched == []
    await driver.get_frame()
    assert (await driver.act(action)).success
    backend.window = replace(backend.window, process_instance="new-process")
    with pytest.raises(ObservationStageError):
        await driver.get_frame()


async def test_desktop_maps_all_held_drag_waypoints_into_native_coordinates():
    backend = NativeFake()
    backend.drag_waypoints = True
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    await driver.get_frame()
    action = Action(type="drag", x=10, y=12, x2=100, y2=50, waypoints=[(20, 32), (40, 60)])
    assert (await driver.act(action)).success
    assert backend.dispatched[-1][1].waypoints == [(-90, 56), (-80, 70)]


async def test_desktop_secure_node_values_never_escape_into_the_raw_tree():
    backend = NativeFake()
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    tree, image = await driver.get_frame()
    assert image and "private-" not in json.dumps(tree)
    assert tree["children"][1]["password"] is True
    assert tree["children"][1]["children"][0]["password"] is True


@pytest.mark.parametrize("would_block", [False, True])
async def test_desktop_image_only_stays_actionable_when_accessibility_is_unavailable(monkeypatch, would_block):
    monkeypatch.setattr("driver.native_desktop._TREE_TIMEOUT_S", 0.01)
    backend = NativeFake()
    backend.no_tree = not would_block
    backend.tree_blocked = would_block
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
    pack = await transaction.observe_current(attach_image=True, deadline_ms=1000)
    assert pack.accepted and pack.actionable and not pack.index_actionable
    assert pack.mode.value == "image-only"
    result = await driver.act(Action(type="tap_xy", x=10, y=20))
    assert result.success and len(backend.dispatched) == 1


@pytest.mark.parametrize("change", ["window_id", "bounds", "process_instance"])
async def test_desktop_never_dispatches_against_a_stale_window_or_geometry(change):
    backend = NativeFake()
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    await driver.get_frame()
    changes = {"window_id": "new", "bounds": (0, 0, 100, 50), "process_instance": "new-process"}
    backend.window = replace(backend.window, **{change: changes[change]})
    result = await driver.act(Action(type="tap_xy", x=100, y=50))
    assert not result.success and backend.dispatched == []


async def test_desktop_binding_survives_session_release_and_new_driver(tmp_path):
    backend = NativeFake()
    first = driver_for(backend, binding_dir=tmp_path)
    assert (await first.begin_task_session("a-task"))["status"] == "ready"
    assert (await first.begin_task_session("other-task"))["status"] == "failed"
    assert (await first.end_task_session("a-task"))["status"] == "released"

    old_window = backend.window
    backend.window = replace(old_window, window_id="same-app-different-window")
    reopened = driver_for(backend, binding_dir=tmp_path)
    assert (await reopened.begin_task_session("a-task"))["status"] == "failed"
    backend.window = replace(old_window, title="Renamed document", bounds=(0, 0, 100, 50))
    assert (await reopened.begin_task_session("a-task"))["status"] == "ready"
    assert backend.dispatched == []


async def test_desktop_must_see_the_configured_app_and_optional_title():
    backend = NativeFake()
    driver = driver_for(backend, target_title="Authorized document")
    assert (await driver.begin_task_session("task"))["status"] == "failed"
    backend.window = replace(backend.window, title="Authorized document", app_id="other-app.exe")
    assert (await driver.begin_task_session("task"))["status"] == "failed"
    with pytest.raises(ObservationStageError):
        await driver.capture_deadline_frame(ObservationDeadline("test", 100))
    assert not (await driver.act(Action(type="key", key="enter"))).success
    assert backend.dispatched == []


async def test_desktop_readiness_hides_other_foreground_app_and_task_waits_for_target():
    backend = NativeFake()
    target_window = backend.window
    backend.window = replace(target_window, app_id="private-app.exe", title="Private document")
    driver = DesktopDriver(backend, target_app=target_window.app_id, focus_timeout_s=2)
    status = await driver.readiness()
    assert status["status"] == "degraded" and status["ok"] is False
    assert status["reason"] == "desktop_target_not_foreground"
    assert "private" not in json.dumps(status).casefold()

    first_probe = asyncio.Event()
    get_foreground = backend.foreground

    async def probe():
        first_probe.set()
        return await get_foreground()

    backend.foreground = probe
    beginning = asyncio.create_task(driver.begin_task_session("task"))
    await asyncio.wait_for(first_probe.wait(), 1)
    assert not beginning.done()
    backend.window = target_window
    assert (await beginning)["status"] == "ready"
    assert (await driver.readiness())["ok"] is True


async def test_desktop_rechecks_placement_after_an_empty_accessibility_capture():
    backend = NativeFake()
    driver = driver_for(backend)
    await driver.begin_task_session("task")

    async def moved_during_tree(window):
        backend.window = replace(window, bounds=(0, 0, 100, 50))
        return None

    backend.accessibility = moved_during_tree
    with pytest.raises(ObservationStageError, match="desktop_capture_unavailable"):
        await driver.get_frame()
    result = await driver.act(Action(type="tap_xy", x=80, y=30))
    assert result.message == "desktop_fresh_frame_required" and not backend.dispatched


@pytest.mark.parametrize("uncertain", [False, True])
async def test_desktop_native_failure_classifies_unknown_and_retires_frame(uncertain):
    backend = NativeFake()
    backend.dispatch_error = DesktopDispatchError("fake_failure", uncertain=uncertain)
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    await driver.get_frame()
    action = Action(type="tap_xy", x=100, y=50)
    result = await driver.act(action)
    assert not result.success and (result.detail.get("dispatch_unknown") is True) == uncertain
    assert (await driver.act(action)).message == "desktop_fresh_frame_required"


async def test_late_desktop_acknowledgement_is_collected_without_another_dispatch(monkeypatch):
    monkeypatch.setattr("driver.native_desktop._INPUT_TIMEOUT_S", 0)
    backend = NativeFake()
    backend.block_input = True
    driver = driver_for(backend)
    await driver.begin_task_session("task")
    await driver.get_frame()
    pending = asyncio.create_task(driver.act(Action(type="tap_xy", x=100, y=50)))
    await backend.input_started.wait()
    await asyncio.sleep(0.02)
    assert not pending.done()
    backend.input_release.set()
    assert (await pending).success
    assert len(backend.dispatched) == 1


async def test_settled_unknown_desktop_action_uses_fresh_observation_and_keeps_task_running(tmp_path, monkeypatch):
    from agent.runtime import create_orchestrator
    from agent.traces import TraceWriter
    from shared.artifacts import ArtifactStore
    from shared.config import Settings
    from shared.db import Database
    from shared.llm_gateway import GatewayResponse, ToolCall
    from shared.recovery_store import RecoveryStore
    from shared.schemas import TaskStatus

    class SettledUnknown(NativeFake):
        def __init__(self):
            super().__init__()
            self.captures = 0

        async def screenshot(self, window):
            self.captures += 1
            return await super().screenshot(window)

        async def perform(self, window, action):
            await super().perform(window, action)
            raise DesktopDispatchError("effect_unconfirmed", uncertain=True, input_settled=True)

    backend = SettledUnknown()
    driver = driver_for(backend)
    settings = Settings(_env_file=None, data_dir=tmp_path, default_model="test", agent_architecture="plan_executor")
    db = Database(settings.db_path)
    artifacts = ArtifactStore(settings.artifacts_dir)
    runtime = create_orchestrator(db, TraceWriter(db, artifacts), settings=settings, driver=driver, artifacts=artifacts)
    observed = []

    def reply(name, args):
        return GatewayResponse(
            content="", model="test", stop_reason="tool_calls",
            tool_calls=[ToolCall(id="call", name=name, arguments=json.dumps(args))],
        )

    async def complete(model, messages, *, tools, **kwargs):
        kwargs["attempt_meter"]("model_call_started", {"round": 1})
        names = {tool["function"]["name"] for tool in tools}
        if "submit_planner_decision" in names:
            if backend.dispatched:
                return reply("submit_planner_decision", {"decision": "complete", "reason": "Checked current window"})
            return reply("submit_planner_decision", {
                "decision": "execute", "reason": "Open the menu", "plan": {"current_stage": {"goal": "Handle the menu"}},
            })
        update = next(json.loads(message["content"])["runtime_update"] for message in reversed(messages)
                      if isinstance(message.get("content"), str) and message["content"].startswith('{"runtime_update"'))
        observed.append(update["current_observation_id"])
        args = {"decision": "finish", "summary": "Checked the current window", "observation_id": observed[-1]}
        if not backend.dispatched:
            args.update(decision="act", action={"type": "tap_xy", "x": 70, "y": 34})
        else:
            assert '"effect_outcome": "unknown"' in "\n".join(
                message["content"] for message in messages if isinstance(message.get("content"), str)
            )
        return reply("submit_executor_step", args)

    monkeypatch.setattr("agent.session.complete", complete)
    try:
        task_id = await runtime.start_task("Handle the menu", device_serial=driver.serial)
        task = db.get_task(task_id)
        assert task.status is TaskStatus.SUCCEEDED
        assert len(backend.dispatched) == task.state.revisable.execution_count == 1
        assert backend.captures >= 2 and len(set(observed)) == 2
        operations = RecoveryStore(db, artifacts).operations(task_id)
        assert operations[0]["status"] == "committed"
        receipt = json.loads(operations[0]["result_json"])
        assert receipt["detail"]["desktop_input_settled"] is True
        assert receipt["detail"]["dispatch_unknown"] is True
        assert "execution_result" not in receipt["detail"]
    finally:
        db.close()


async def test_desktop_cancelled_dispatch_keeps_other_leases_fenced_until_native_work_ends():
    backend = NativeFake()
    backend.block_input = True
    driver = driver_for(backend)
    await driver.begin_task_session("first")
    await driver.get_frame()
    operation = asyncio.create_task(driver.act(Action(type="tap_xy", x=100, y=50)))
    await asyncio.wait_for(backend.input_started.wait(), 2.0)
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert (await driver.end_task_session("first"))["status"] == "release_pending"
    assert (await driver.begin_task_session("second"))["status"] == "failed"
    backend.input_release.set()
    await asyncio.sleep(0)
    assert (await driver.begin_task_session("second"))["status"] == "ready"
    assert len(backend.dispatched) == 1
