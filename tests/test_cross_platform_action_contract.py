from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.executor import _submitted_action_snapshot
from agent.driver_client import DriverClient
from agent.observation_space import action_uses_coordinates
from agent.prompts import render_role_system
from agent.revisable.session import ExecutionSession, executor_submission_schema
from agent.revisable.scope import skill_app
from agent.session import (
    AgentSession,
    ExecutorActionCapabilities,
    _executor_action_schema,
    _executor_submission_error,
    executor_action_variants_schema,
)
from shared.schemas import Action
from driver.observation_deadline import ObservationDeadline, ObservationStageError


def _variants(capabilities=None):
    return {
        variant["properties"]["type"]["enum"][0]: variant
        for variant in executor_action_variants_schema(capabilities)["anyOf"]
    }


def test_android_role_and_tool_contract_matches_pre_desktop_runtime():
    # Frozen from develop f3641b41 before native desktop control was introduced.
    def digest(value):
        return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    prompts = {
        f"{role}/{enabled}/{mode}": render_role_system(role, hitl_enabled=enabled, hitl_mode=mode)
        for role in ("planner", "executor", "reviewer")
        for enabled, mode in ((False, "managed"), (True, "managed"), (True, "delegated"))
    }
    schemas = {
        "flat": _executor_action_schema(), "variants": executor_action_variants_schema(),
        "executor_submission": executor_submission_schema(),
    }
    catalogs = {
        role: AgentSession(role, "test")._build_registry({}).catalog_for_role(role)
        for role in ("planner", "executor", "reviewer")
    }
    executor = ExecutionSession("executor", "test")
    executor.store = executor.state = None
    catalogs["revisable_executor"] = executor._build_registry({}).catalog_for_role("executor")
    assert digest(prompts) == "b5750571ddc1badca112cbcf310cc96b106d32b7f5cf57c89868d647be53d7e7"
    assert digest(schemas) == "083ff709cb12a3eca977801379ca7f4cbf82fd9a7462f3987c30248ae0e3e064"
    assert digest(catalogs) == "b425c7cc16aa426263886bad0d6822c424706d2fd2a0d567372ff3f6c3f4f35a"
    assert "use the observed app ID" in render_role_system("planner", desktop_actions=True)


def test_android_recoverable_rejection_preserves_the_legacy_model_feedback():
    for key in ("tab", "ctrl+a", "Enter"):
        error = _executor_submission_error({
            "decision": "act", "summary": "Press a key", "action": {"type": "key", "key": key},
        })
        assert error.data == {"recoverable": True, "invalid_fields": ["action"]}
        assert error.summary == (
            "recoverable Executor submit validation error: Executor decision contains an invalid "
            "field value; correct submit_executor_step and resubmit in this invocation"
        )


def test_capabilities_admit_only_supported_input_operations():
    desktop = ExecutorActionCapabilities.from_metadata({
        "actions": ["scroll", "key", "type"],
        "keys": ["enter"],
        "input": {
            "scroll_anchor": True,
            "key_chords": ["ctrl+a"],
            "text": {
                "unicode": True, "tabs": False, "multiline": False,
                "max_length": 4, "length_unit": "utf16_code_units",
            },
        },
    })
    legacy = _variants()
    assert "modifiers" not in legacy["key"]["properties"]
    assert "x" not in legacy["scroll"]["properties"]
    assert "index" in legacy["replace_text"]["properties"]

    variants = _variants(desktop)
    assert variants["type"]["properties"]["text"]["maxLength"] == 4
    assert "ctrl+a" in variants["key"]["properties"]["modifiers"]["description"]
    assert "a" in variants["key"]["properties"]["key"]["enum"]
    assert {"x", "y"} <= variants["scroll"]["properties"].keys()

    def reject(action):
        return _executor_submission_error(
            {"decision": "act", "summary": "Use input", "action": action},
            capabilities=desktop,
        )

    assert reject({"type": "type", "text": "中😀"}) is None
    assert "Tabs" in reject({"type": "type", "text": "x\ty"}).summary
    assert "limit" in reject({"type": "type", "text": "12345"}).summary
    assert "UTF-16" in reject({"type": "type", "text": "abc😀"}).summary
    assert reject({"type": "key", "key": "a", "modifiers": ["ctrl"]}) is None
    assert reject({"type": "key", "key": "a"}) is not None
    assert reject({"type": "key", "key": "a", "modifiers": ["meta"]}) is not None
    chord = Action(type="key", key="a", modifiers=["ctrl"])
    assert _submitted_action_snapshot(chord).modifiers == ["ctrl"]
    assert action_uses_coordinates(Action(type="scroll", direction="down", x=2, y=5))
    assert not action_uses_coordinates(Action(type="scroll", direction="down"))

    session = AgentSession("executor", "test")
    session.action_capabilities = desktop
    observe = session._build_registry({}).spec("observe_screen", "executor")
    assert "detail" not in observe.parameters["properties"]["mode"]["enum"]


def test_saved_catalog_accepts_prose_changes_and_rejects_argument_changes():
    registry = AgentSession("executor", "test")._build_registry({})
    catalog = registry.catalog_for_role("executor")
    previous = deepcopy(catalog)
    observe = next(tool["function"] for tool in previous if tool["function"]["name"] == "observe_screen")
    observe["parameters"]["properties"]["mode"]["description"] = "Former field description."
    with pytest.raises(ValueError, match="continuation tool definition changed"):
        registry.restore_catalog("executor", previous)
    assert registry.restore_catalog(
        "executor", previous, allow_description_changes=True,
    ).catalog_for_role("executor") == previous
    observe["parameters"]["properties"]["mode"]["enum"].append("unsupported")
    with pytest.raises(ValueError, match="continuation tool definition changed"):
        registry.restore_catalog("executor", previous, allow_description_changes=True)


def test_desktop_pointer_fields_are_advertised_only_to_supported_devices():
    pointer = {"type": "tap_xy", "x": 4, "y": 8, "modifiers": ["shift"]}
    wheel = {"type": "scroll", "direction": "down", "x": 4, "y": 8, "scroll_steps": 5}
    desktop = ExecutorActionCapabilities.from_metadata({
        "actions": ["tap_xy", "right_click", "hover", "scroll"],
        "input": {"pointer_modifiers": ["shift"], "scroll_anchor": True, "scroll_steps": True},
    })
    legacy = _variants()
    assert "right_click" not in legacy and "hover" not in legacy
    assert "modifiers" not in legacy["tap_xy"]["properties"]
    assert "scroll_steps" not in Action(type="scroll", direction="down").model_dump()
    assert "modifiers" not in Action(type="key", key="enter").model_dump()
    assert "modifiers" not in _submitted_action_snapshot(Action(type="key", key="enter")).model_dump()
    variants = _variants(desktop)
    assert {"right_click", "hover"} <= variants.keys()
    assert variants["tap_xy"]["properties"]["modifiers"]["items"]["enum"] == ["shift"]
    for submitted_action in (pointer, wheel, {"type": "hover", "x": 4, "y": 8}):
        args = {"decision": "act", "summary": "Use input", "action": submitted_action}
        assert _executor_submission_error(args, capabilities=desktop) is None
        assert _executor_submission_error(args) is not None
    assert _submitted_action_snapshot(Action.model_validate(wheel)).scroll_steps == 5


@pytest.mark.asyncio
async def test_window_scope_preserves_generic_work_and_checks_app_owned_skills():
    driver = SimpleNamespace(capabilities={"foreground_window_only": True})
    observed = SimpleNamespace(accepted=True, ui=SimpleNamespace(app_id="soffice"))
    assert await skill_app("soffice", driver, observation=observed) == "soffice"
    assert await skill_app("Calc", driver, observation=observed) == ""
    observed.accepted = False
    assert await skill_app("soffice", driver, observation=observed) == ""
    observed.accepted = True
    observed.ui.app_id = "desktop-display"
    for capabilities in (
        {"desktop_scope": "display", "foreground_app_verified": False},
        {"desktop_scope": "display"},
        {"foreground_window_only": False},
    ):
        display = SimpleNamespace(capabilities=capabilities)
        assert await skill_app("desktop-display", display, observation=observed) == ""
    display = SimpleNamespace(capabilities={"desktop_scope": "display", "foreground_app_verified": True})
    observed.ui.app_id = "soffice"
    assert await skill_app("soffice", display, observation=observed) == "soffice"


@pytest.mark.asyncio
async def test_desktop_stage_workflow_owner_survives_an_app_switch():
    from agent.revisable.scope import foreground_skill_app, stage_skill_app

    driver = SimpleNamespace(capabilities={"desktop_scope": "display"})
    workflow = SimpleNamespace(kind="workflow")
    library = SimpleNamespace(get={"edit-workbook": workflow, "navigate": SimpleNamespace(kind="generic")}.get)
    observed = SimpleNamespace(accepted=True, ui=SimpleNamespace(app_id="explorer.exe"),
                               capture_meta={"capabilities": {
                                   "desktop_scope": "display", "foreground_app_verified": True,
                               }})
    stage = SimpleNamespace(target_app="excel.exe", skill_ids=["edit-workbook"])
    assert await stage_skill_app(stage, driver, observed, library) == "excel.exe"
    assert await skill_app("excel.exe", driver, observation=observed) == ""
    assert foreground_skill_app(driver, observed) == "explorer.exe"
    observed.capture_meta["capabilities"]["foreground_app_verified"] = False
    assert foreground_skill_app(driver, observed) == ""
    assert await stage_skill_app(stage, driver, observed, library) == "excel.exe"
    stage.skill_ids = ["navigate"]
    assert await stage_skill_app(stage, driver, observed, library) == ""


@pytest.mark.asyncio
async def test_remote_detail_does_not_mislabel_an_older_hub_snapshot(monkeypatch):
    client = DriverClient("http://127.0.0.1")
    reply = {"tree": {}, "png_base64": "cG5n", "metadata": {}}
    call = AsyncMock(return_value=reply)
    monkeypatch.setattr(client, "_rpc", call)

    with pytest.raises(ObservationStageError, match="native_detail_unavailable"):
        await client.capture_native_frame(ObservationDeadline("current", 100))
    assert call.await_args.args[1]["native_detail"] is True
    assert (await client.capture_deadline_frame(ObservationDeadline("current", 100)))[1] == b"png"
    assert "native_detail" not in call.await_args.args[1]

    reply["metadata"]["native_detail"] = True
    assert (await client.capture_native_frame(ObservationDeadline("current", 100)))[1] == b"png"
