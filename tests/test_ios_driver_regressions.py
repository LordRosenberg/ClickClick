"""Stateful WDA protocol regressions exercised without a connected device."""

import asyncio

import httpx
import pytest

from agent.action_observation import ActionObservationTransaction, observation_acceptance_reason
from driver.ios import IOSDriver
from driver.observation_deadline import ObservationDeadline, ObservationStageError
from driver.wda import WDAClient
from perception.observation import ObservationBuilder
from shared.schemas import Action, EffectOutcome
from test_ios_runtime import Phone


def test_image_only_with_explicitly_invalid_input_geometry_cannot_drive_action():
    capture = {
        "platform": "ios",
        "coordinate_input_compatible": False,
        "pixel_provider": "wda_screenshot",
        "frame_geometry": [600, 1200],
    }
    package = ObservationBuilder().build(
        ({"_capture": capture}, Phone().png), app_id="com.example.phone", will_send_image=True,
    )
    assert package.clean_png and not package.actionable and not package.index_actionable
    assert observation_acceptance_reason(package) == "coordinate_input_incompatible"


async def test_new_lease_waits_for_previous_lease_release(monkeypatch):
    driver = Phone().driver()
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def release():
        entered.set()
        await finish.wait()

    async with driver.client.http:
        monkeypatch.setattr(driver.client, "release_session", release)
        assert (await driver.begin_task_session("task"))["status"] == "ready"
        closing = asyncio.create_task(driver.end_task_session("task"))
        await entered.wait()
        opening = asyncio.create_task(driver.begin_task_session("task"))
        await asyncio.sleep(0)
        assert not opening.done()
        finish.set()
        assert (await closing)["status"] == "released"
        assert (await opening)["status"] == "ready"
        assert driver._task == "task"


TAP = Action(type="tap_xy", x=150, y=300)


class StatefulPhone(Phone):
    def __init__(self):
        super().__init__()
        self.active_session = None
        self.created = 0
        self.bundle_id = "com.example.phone"
        self.pid = 42
        self.orientation = "PORTRAIT"
        self.geometry = {"width": 200, "height": 400}
        self.optional_hang = ""
        self.geometry_fails_after_tap = False
        self.lose_session_on_tap = False
        self.change_focus_on_clear = False
        self.future_focused_element = "active-field"
        self.taps = 0

    async def handle(self, request):
        path = request.url.path
        if path == "/status":
            return self.response({"ready": True})
        if path == "/session":
            self.created += 1
            self.active_session = f"session-{self.created}"
            return self.response({"sessionId": self.active_session})
        if path.startswith("/session/") and path.split("/")[2] != self.active_session:
            return self.response({"error": "invalid session id"}, status=404)
        if path.endswith("/wda/activeAppInfo"):
            return self.response({"bundleId": self.bundle_id, "pid": self.pid})
        if path.endswith("/window/size"):
            if self.geometry_fails_after_tap and self.taps:
                return self.response({"error": "unknown error"}, status=503)
            return self.response(self.geometry)
        if path.endswith("/orientation"):
            return self.response(self.orientation)
        if self.optional_hang and path.endswith(self.optional_hang):
            await asyncio.Event().wait()
        if path.endswith("/element/active"):
            return self.response({"element-6066-11e4-a52e-4f735466cecf": self.future_focused_element})
        if path.endswith("/clear") and self.change_focus_on_clear:
            self.future_focused_element = "another-field"
        if path.endswith("/wda/tap"):
            self.taps += 1
            if self.lose_session_on_tap:
                self.lose_session_on_tap = False
                self.active_session = None
                return self.response({"error": "invalid session id"}, status=404)
        if request.method == "DELETE":
            self.active_session = None
        original = super().handle(request)
        return self.response(original.json()["value"], status=original.status_code)

    def response(self, value, *, status=200):
        return httpx.Response(status, json={"sessionId": self.active_session, "value": value})


@pytest.mark.parametrize("endpoint", ["/source", "/element/active"])
async def test_optional_wda_hang_preserves_current_pixels_and_grounding(endpoint):
    phone = StatefulPhone()
    phone.optional_hang = endpoint
    driver = phone.driver()
    async with driver.client.http:
        tree, shot, capture = await driver.capture_deadline_frame(
            ObservationDeadline("test_wda_fallback", 250)
        )
        assert shot == phone.png and capture["coordinate_input_compatible"]
        assert any(call[1].endswith("/screenshot") for call in phone.calls)
        expected = "wda_tree_unavailable" if endpoint == "/source" else "wda_focus_unavailable"
        assert expected in capture["reasons"]
        assert bool(tree.get("children")) == (endpoint == "/element/active")
        assert (await driver.act(TAP)).success


@pytest.mark.parametrize(
    "attribute, changed_value",
    [
        ("orientation", "LANDSCAPE"),
        ("geometry", {"width": 400, "height": 200}),
        ("bundle_id", "com.example.other"),
        ("pid", 99),
    ],
)
async def test_frame_context_change_blocks_native_mutation(attribute, changed_value):
    phone = StatefulPhone()
    driver = phone.driver()
    async with driver.client.http:
        await driver.get_frame()
        setattr(phone, attribute, changed_value)
        result = await driver.act(TAP)
        assert not result.success and not result.detail["phases"]
        assert "observe again" in result.message
        assert phone.taps == 0
        assert driver._frame_context is None


async def test_structured_invalid_session_never_replays_mutation_or_reuses_basis():
    phone = StatefulPhone()
    driver = phone.driver()
    async with driver.client.http:
        await driver.get_frame()
        phone.lose_session_on_tap = True
        result = await driver.act(TAP)
        assert not result.success and not result.detail["dispatch_unknown"]
        assert "execution_result" not in result.detail
        assert phone.taps == 1 and phone.created == 1
        assert driver.client.session_id == ""
        assert not (await driver.act(TAP)).success
        assert phone.taps == 1 and phone.created == 1
        await driver.get_frame()
        assert (await driver.act(TAP)).success
        assert phone.taps == 2 and phone.created == 2


async def test_session_replaced_by_external_client_keeps_new_owner_and_invalidates_basis():
    phone = StatefulPhone()
    driver = phone.driver()
    async with driver.client.http:
        await driver.get_frame()
        phone.active_session = "external"
        assert not (await driver.act(TAP)).success
        assert phone.taps == 0 and phone.created == 1
        assert (await driver.readiness())["reason"] == "external WDA session active"
        with pytest.raises(ObservationStageError):
            await driver.get_frame()
        assert phone.active_session == "external" and phone.created == 1


async def test_acknowledged_tap_preserves_receipt_when_post_capture_fails():
    phone = StatefulPhone()
    driver = phone.driver()
    async with driver.client.http:
        transaction = ActionObservationTransaction(driver, ObservationBuilder(), resample_settle_ms=0)
        before = await transaction.observe_current()
        phone.geometry_fails_after_tap = True
        result, after = await transaction.act_and_observe(TAP, before)
        assert result.success and result.receipt.dispatch_succeeded and phone.taps == 1
        assert result.receipt.effect_outcome in {EffectOutcome.UNKNOWN, EffectOutcome.TIMEOUT}
        assert not after.accepted
        assert result.detail["observation_failure"]["stage"] == "pixel_capture"


async def test_corrupt_screenshot_is_a_typed_observation_failure():
    phone = StatefulPhone()
    phone.png = b"these valid base64 bytes do not contain an image"
    driver = phone.driver()
    async with driver.client.http:
        with pytest.raises(ObservationStageError, match="UnidentifiedImageError") as error:
            await driver.get_frame()
        assert error.value.stage == "pixel_capture"
        assert driver._frame_context is None


async def test_replace_acks_clear_and_abstains_when_focus_moves_before_typing():
    phone = StatefulPhone()
    phone.change_focus_on_clear = True
    driver = phone.driver()
    async with driver.client.http:
        await driver.get_frame()
        result = await driver.act(Action(type="replace_text", text="中文"))
        assert not result.success and result.detail["dispatch_unknown"]
        assert result.detail["execution_result"] == "unknown"
        assert result.detail["phases"] == ["/element/active-field/clear:acknowledged"]
        assert not any(call[1].endswith("/value") for call in phone.calls)


async def test_managed_readiness_failure_closes_owned_runner_and_client(monkeypatch):
    class Bridge:
        owned = False

        async def start(self, udid, **opts):
            self.owned = True
            return "http://127.0.0.1:8100"

        async def close(self):
            self.owned = False

    def handle(request):
        value = {"ready": True} if request.url.path == "/status" else True
        return httpx.Response(200, json={"value": value, "sessionId": None})

    bridge = Bridge()
    client = WDAClient("http://127.0.0.1:8100", transport=httpx.MockTransport(handle))
    monkeypatch.setattr("driver.ios.WDAClient", lambda url: client)
    driver = IOSDriver("AAAA", bridge=bridge, runner={"bundle_id": "wda"})
    pending = await driver.readiness()
    assert pending["status"] == "start_required" and pending["serial"] == "ios:AAAA"
    assert (await driver.begin_task_session("task"))["status"] == "failed"
    assert not bridge.owned and client.http.is_closed and driver.client is None
    assert not driver._task
