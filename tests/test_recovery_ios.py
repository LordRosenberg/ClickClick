import pytest

from driver.fixture import FixtureDriver
from shared.config import Settings
from shared.recovery_runtime import RecoveryCoordinator
from test_crash_safe_recovery import fake_orch, prepare, setup


class ManagedIPhone(FixtureDriver):
    rebind_task_session_on_recovery = True

    def __init__(self, binding, *, serial="ios:ABCD", capture_fails=False, release_fails=False):
        super().__init__()
        self.binding = binding
        self.serial = serial
        self.capture_fails = capture_fails
        self.release_fails = release_fails
        self.connected = True
        self.journal = None
        self.events = []
        self.session = ""

    async def health(self):
        self.events.append("health")
        return {
            "ok": False, "platform": "ios", "serial": self.serial,
            "status": "start_required", "managed_runtime_configured": True,
            "usb_connected": self.connected,
        }

    async def begin_task_session(self, task_id):
        guard = self.journal.conn.execute(
            "SELECT task_id, closed FROM guards WHERE device_key=?", (self.binding,),
        ).fetchone()
        assert guard and guard["task_id"] == task_id and not guard["closed"]
        self.events.append("start")
        self.session = task_id
        return {"status": "ready", "serial": self.serial}

    async def get_frame(self):
        assert self.session
        self.events.append("observe")
        if self.capture_fails:
            raise RuntimeError("fixture_capture_failed")
        return await super().get_frame()

    async def end_task_session(self, task_id):
        assert self.session == task_id
        self.events.append("close")
        if self.release_fails:
            return {"status": "release_deferred_to_ttl"}
        self.session = ""
        return {"status": "released"}


def recovering_iphone(tmp_path, binding, **kwargs):
    db, artifacts, state, task, store = setup(tmp_path, device_serial=binding)
    prepare(store, state, task)
    driver = ManagedIPhone(binding, **kwargs)
    orchestrator = fake_orch(db, artifacts, tmp_path, driver)
    orchestrator._prepare_checkpoint = lambda _, state: setattr(state.revisable, "checkpoint_resumable", True)
    driver.journal = orchestrator.execution_journal
    coordinator = RecoveryCoordinator(orchestrator, Settings(_env_file=None, data_dir=tmp_path))
    return db, store, task, driver, coordinator


@pytest.mark.parametrize("binding", ["ios:ABCD", "lab/ios:ABCD"])
async def test_managed_iphone_starts_after_fence_and_releases_before_queue(tmp_path, binding):
    db, _, task, driver, coordinator = recovering_iphone(tmp_path, binding)
    result = await coordinator.recover(task.id)
    assert result["status"] == "queued", result
    assert driver.events == ["health", "start", "observe", "close"]
    assert db.get_task(task.id).state.recovery["current_observation_id"]
    assert not getattr(coordinator.orch, "_recovery_packages", {})
    assert not driver.session


async def test_recovering_iphone_does_not_start_when_ownership_cannot_be_verified(tmp_path):
    _, _, task, driver, coordinator = recovering_iphone(tmp_path, "ios:ABCD", serial="ios:EEEE")
    result = await coordinator.recover(task.id)
    assert result["reason"] == "device_identity_mismatch"
    assert driver.events == ["health"]


@pytest.mark.parametrize("supports_session_fencing", [True, False])
async def test_remote_iphone_recovery_uses_fenced_lifecycle(tmp_path, supports_session_fencing):
    binding = "lab/ios:ABCD"
    _, _, task, driver, coordinator = recovering_iphone(tmp_path, binding)
    begin, end = driver.begin_task_session, driver.end_task_session
    owners = []

    async def capabilities():
        return {"protocol_version": 1, "ios_session_fencing": supports_session_fencing}

    async def fence(key, token, task_id, epoch, *, timeout):
        assert key == binding
        return await driver.journal.fence(key, token, task_id, epoch, timeout=timeout)

    async def start_session(task_id, *, owner):
        driver.journal.check(owner)
        owners.append(owner)
        return await begin(task_id)

    async def end_session(task_id, *, owner):
        driver.journal.check(owner)
        owners.append(owner)
        return await end(task_id)

    driver.recovery_capabilities = capabilities
    driver.fence_device = fence
    driver.begin_task_session = start_session
    driver.end_task_session = end_session
    result = await coordinator.recover(task.id)
    if supports_session_fencing:
        assert result["status"] == "queued", result
        assert len(owners) == 2 and owners[0] == owners[1]
        assert owners[0]["device_key"] == binding
    else:
        assert result["reason"] == "driver_ios_session_fencing_unavailable"
        assert not owners


async def test_paused_iphone_recovery_does_not_start_wda(tmp_path):
    _, store, task, driver, coordinator = recovering_iphone(tmp_path, "ios:ABCD")
    store.control(task.id, "pause")
    result = await coordinator.recover(task.id)
    assert result["status"] == "paused", result
    assert driver.events == ["health"]


async def test_failed_iphone_recovery_capture_releases_wda(tmp_path):
    _, _, task, driver, coordinator = recovering_iphone(tmp_path, "ios:ABCD", capture_fails=True)
    result = await coordinator.recover(task.id)
    assert result["status"] == "recovery_blocked", result
    assert driver.events == ["health", "start", "observe", "close"]
    assert not driver.session


async def test_unreleased_iphone_recovery_keeps_device_quarantined(tmp_path):
    db, _, task, driver, coordinator = recovering_iphone(tmp_path, "ios:ABCD", release_fails=True)
    result = await coordinator.recover(task.id)
    assert result["reason"] == "ios_recovery_session_release_failed"
    assert driver.session == task.id
    device = db._conn.execute(
        "SELECT task_id, quarantine FROM device_runtime WHERE device_key='ios:ABCD'",
    ).fetchone()
    assert tuple(device) == (task.id, 1)


async def test_disconnected_managed_iphone_waits_until_seen_on_usb(tmp_path):
    _, _, task, driver, coordinator = recovering_iphone(tmp_path, "ios:ABCD")
    driver.connected = False
    result = await coordinator.recover(task.id)
    assert result["status"] == "waiting_for_device", result
    assert driver.events == ["health"]
    driver.connected = True
    result = await coordinator.recover(task.id, explicit=True)
    assert result["status"] == "queued", result
    assert driver.events == ["health", "health", "start", "observe", "close"]


async def test_iphone_recovery_keeps_unknown_dispatch_and_partial_evidence(tmp_path):
    db, _, task, driver, coordinator = recovering_iphone(tmp_path, "ios:ABCD")
    partial_phases = ["/element/field/clear:acknowledged", "/element/field/value:sent"]

    async def get_operation(operation_id):
        assert operation_id == "original"
        return {
            "generation": "before-restart",
            "result": {"success": False, "detail": {"execution_result": "unknown", "phases": partial_phases}},
        }

    driver.get_operation = get_operation
    result = await coordinator.recover(task.id)
    assert result["status"] == "queued", result
    operation = db.get_task(task.id).state.recovery["operations"][0]
    assert operation["execution_result"] == "unknown"
    assert operation["result"]["execution_stage"]["subactions"] == partial_phases
    assert not driver.actions
