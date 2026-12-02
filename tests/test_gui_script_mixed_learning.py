"""One recorded path can contain both accessibility and screenshot bindings."""

import io
import json

import pytest
from PIL import Image

from agent.revisable.store import TaskStore
from agent.skills import script_mixed_learning
from agent.skills.learning import LearningModelOutputError
from agent.skills.script_schema import GuiScript, script_fingerprint
from agent.traces import TraceWriter
from perception.observation import ObservationPackage
from shared.artifacts import ArtifactStore
from shared.config import Settings
from shared.db import Database
from shared.schemas import AgentState, CanonicalUI, FocusedElementEvidence, InteractionStateEvidence, ObservationMode, TaskStatus
from test_gui_script_learning import FakeBudget, present, run_inline
from test_gui_visual_object_record import CLICK, capture, selection


APP = "example.alarms"


class MixedBudget(FakeBudget):
    review_content = None

    async def ask(self, model, system, payload, settings, *, user_content=None):
        if user_content is not None:
            self.review_content = user_content
        return await super().ask(model, system, payload, settings)


@pytest.fixture
def mixed(tmp_path, monkeypatch):
    async def inline_thread(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(script_mixed_learning, "to_thread", inline_thread)
    settings = Settings(_env_file=None, data_dir=tmp_path, manager_model="author", skill_reviewer_model="reviewer")
    db = Database(settings.db_path)
    artifacts = ArtifactStore(settings.artifacts_dir)
    task = db.create_task("Disable alarm A and verify the recorded result.",
                          AgentState(instruction="Disable alarm A and verify the recorded result.",
                                     generate_test_script=True))
    db.update_task(task.id, status=TaskStatus.SUCCEEDED)
    store = TaskStore(db, artifacts, task.id)
    stream = io.BytesIO()
    Image.new("RGB", (184, 148), "#112027").save(stream, format="PNG")
    frames = [
        ("start", "tree-only", '[4] Button raw_text="Open" clickable id=open_controls', stream.getvalue()),
        ("visual", "image-only", "", capture(first_active=True)),
        ("verify", "tree+image", '[6] Button raw_text="Verify" clickable id=verify_result',
         capture(first_active=False)),
        ("done", "tree-only", 'TextView raw_text="Recording complete" id=result_complete', None),
    ]
    for key, mode, tree, png in frames:
        store.put("observation", key, {"app": APP, "text": f"foreground_package={APP}\n{tree}"})
        ref = artifacts.save_content_addressed_bytes("script_recording_frames", png, suffix=".png") if png else None
        store.put("script_recording_frame", key, {
            "accepted": True, "status": "saved" if png else "unavailable", "image_ref": ref,
            "mode": mode, "coordinate_space_id": f"space-{key}", "index_actionable": mode != "image-only",
            "image_size": [184, 148], "frame_size": [184, 148], "crop_box": None, "rotation_degrees": 0,
        })

    for index, (before, after, action) in enumerate((
        ("start", "visual", {"type": "tap", "index": 4}),
        ("visual", "verify", {"type": "tap_xy", "x": CLICK[0], "y": CLICK[1]}),
        ("verify", "done", {"type": "tap", "index": 6}),
    ), start=1):
        receipt = {"transaction_id": f"tx-{index}", "dispatch_succeeded": True, "observation_accepted": True,
                   "observation_id": after, "effect_outcome": "confirmed"}
        outcome = {"success": True, "receipt": receipt}
        store.put("event", str(index), {"step": index, "decision": "act", "observation_id": before,
                                      "submitted_action": action, "action_result": outcome})
        TraceWriter(db, artifacts).write(task.id, kind="executor_tick", step_seq=index, payload={
            "decision": "act", "basis_observation_id": before, "observation_id": before,
            "observation_accepted": True, "action": action, "action_result": outcome,
            "action_pipeline": {"basis_observation_id": before, "coordinate_space_id": f"space-{before}", "stages": [
                {"stage": "submitted", "action": action, "observation_id": before},
                {"stage": "dispatched", "action": action, "coordinate_space": "device"},
            ]},
        })
    yield db.get_task(task.id), settings, store
    db.close()


def proposal():
    return {"decision": "propose", "steps": [
        {"event": "event:1@1",
         "before": [present("open_controls")], "after": []},
        {"event": "event:2@1"},
        {"event": "event:3@1", "target": {"resource_id": "verify_result"},
         "before": [present("verify_result")], "after": [present("result_complete")]},
    ]}


def author(mixed, destination, budget):
    task, settings, store = mixed
    return run_inline(script_mixed_learning.author_mixed_script(task, settings=settings, store=store,
                                                                destination=destination, budget=budget))


@pytest.mark.parametrize("review", [True, False])
def test_mixed_native_recording_compiles_continuous_cross_mode_checks(mixed, tmp_path, monkeypatch, review):
    requests = []

    async def select(**data):
        requests.append(data)
        return selection()

    monkeypatch.setattr(script_mixed_learning, "select_visual_recording", select)
    budget = MixedBudget(proposal(), review=review)
    output = tmp_path / "mixed"
    result = author(mixed, output, budget)
    assert requests[0]["click"] == CLICK
    assert requests[0]["before"] == capture(first_active=True)
    assert [part["type"] for part in budget.review_content] == ["text", "text", "image_url", "text", "image_url"]
    assert "event:2@1" in budget.review_content[1]["text"]
    if not review:
        assert result["status"] == "rejected"
        assert not output.exists()
        assert len(budget.requests) == 2
        return
    assert result["status"] == "candidate", result
    assert result["modes"] == ["tree", "visual", "tree"]
    recorded = json.loads((output / "script.json").read_text(encoding="utf-8"))
    script = GuiScript.model_validate_json(json.dumps(recorded["script"]))
    assert recorded["script_hash"] == script_fingerprint(script)
    assert recorded["replay_required"] is True and result["budget"]["actions"] == 0
    assert [step.action.type for step in script.steps] == ["tap", "tap_visual", "tap"]
    assert script.steps[0].after[-1].target == script.steps[1].action.object
    assert script.steps[1].before.count(script.steps[0].after[-1]) == 1
    assert script.steps[1].after[-1].type == "visual_object_present"
    assert script.steps[1].after[-1] in script.steps[2].before
    assert script.final[-1].target.resource_id == "result_complete"
    assert (output / script.steps[1].action.object.layout.png_path).is_file()
    assert len(budget.requests) == 2


@pytest.mark.parametrize("finish_kind", ["accepted", "structure", "unscoped_structure", "wrong_app", "stale", "later_action"])
def test_recording_can_bind_the_final_check_to_a_fresh_accepted_finish_frame(mixed, tmp_path, monkeypatch, finish_kind):
    task, _, store = mixed

    async def select(**_):
        return selection()

    monkeypatch.setattr(script_mixed_learning, "select_visual_recording", select)
    done = store.get("script_recording_frame", "done")["payload"]
    store.put("script_recording_frame", "done", {**done, "captured_monotonic_ms": 1000.0})
    final_app = "example.other" if finish_kind == "wrong_app" else APP
    result_tree = 'TextView raw_text="Result loaded" id=loaded_result'
    if finish_kind in {"structure", "unscoped_structure"}:
        result_tree += "\nRecyclerView\n  FrameLayout\n    RelativeLayout\n  FrameLayout\n    RelativeLayout"
    store.put("observation", "finished", {"app": final_app,
              "text": f"foreground_package={final_app}\n{result_tree}"})
    store.put("script_recording_frame", "finished", {
        "accepted": True, "mode": "tree-only", "captured_monotonic_ms": 900.0 if finish_kind == "stale" else 2000.0,
    })
    if finish_kind == "later_action":
        from agent.skills.script_learning import _Evidence, _Frame

        store.put("event", "4", {"step": 4, "decision": "act"})
        store.put("event", "5", {"step": 5, "decision": "finish", "observation_id": "finished"})
        frame = _Frame("observation:done@1", APP, ({"index": 6},), True)
        item = _Evidence("event:3@1", frame, frame, "tap", 6, None, None, None, after_key="done")
        assert script_mixed_learning._terminal_after(store, item, script_mixed_learning._recorded_frames(store),
                                                     lambda _: pytest.fail("must not use another action's effect")) is None
        return
    store.put("event", "4", {"step": 4, "decision": "finish", "observation_id": "finished"})

    draft = proposal()
    if finish_kind in {"accepted", "structure", "unscoped_structure"}:
        draft["steps"][-1].update(after_observation="observation:finished@1", after=[present("loaded_result")])
    if finish_kind in {"structure", "unscoped_structure"}:
        if finish_kind == "unscoped_structure":
            draft["steps"][-1]["after"].clear()
        draft["steps"][-1]["after"].append({
            "type": "target_present", "target": {"role": "RelativeLayout", "ancestor": {"role": "RecyclerView"}},
        })
    budget = MixedBudget(draft)
    result = author(mixed, tmp_path / "terminal", budget)
    if finish_kind == "unscoped_structure":
        assert result["reason"] == "script_check_has_no_observable_target"
        return
    assert result["status"] == "candidate", result
    candidate = result["candidate"]
    packet = budget.requests[0][2]["events"][-1]
    if finish_kind not in {"accepted", "structure"}:
        assert "terminal_after" not in packet and "terminal_evidence" not in budget.requests[-1][2]
        return
    assert packet["terminal_after"]["source"] == "observation:finished@1"
    if finish_kind == "structure":
        assert {"role": "RelativeLayout", "ancestor": {"role": "RecyclerView"}} in packet["terminal_list_witnesses"]
    assert budget.requests[-1][2]["terminal_evidence"]["observation"] == packet["terminal_after"]
    assert candidate["provenance"]["terminal_observation"] == {
        "event": "event:3@1", "source": "observation:finished@1",
    }
    assert candidate["provenance"]["events"][-1]["after"] == "observation:done@1"
    assert candidate["script"]["final"][1]["target"]["resource_id"] == "loaded_result"
    if finish_kind == "structure":
        assert candidate["script"]["final"][2]["target"]["ancestor"]["role"] == "RecyclerView"
    assert result["defer_verification"] and budget.actions == 0


def test_author_repairs_mode_fields_before_compiling(mixed, tmp_path, monkeypatch):
    async def select(**_):
        return selection()

    monkeypatch.setattr(script_mixed_learning, "select_visual_recording", select)

    class RepairingBudget(MixedBudget):
        async def ask(self, model, system, payload, settings, *, user_content=None):
            if not self.requests:
                self.meter("model_call_started", {})
                self.requests.append((model, system, payload))
                invalid = proposal()
                invalid["steps"][1]["action"] = {"type": "back"}
                return invalid
            if len(self.requests) == 1:
                assert "extra_forbidden" in system
            return await super().ask(model, system, payload, settings, user_content=user_content)

    budget = RepairingBudget(proposal())
    assert author(mixed, tmp_path / "repaired-mode", budget)["status"] == "candidate"
    assert budget.actions == 0


@pytest.mark.parametrize(
    "change,reason",
    (
        ({"status": "unavailable"}, "recording_original_pixels_unavailable"),
        ({"coordinate_space_id": "wrong"}, "recording_touch_coordinate_space_mismatch"),
        ({"crop_box": [1, 1, 180, 140]}, "recording_uses_unsupported_pixel_transform"),
    ),
)
def test_unverifiable_retained_visual_frame_blocks_whole_script(mixed, tmp_path, change, reason):
    store = mixed[2]
    raw = store.get("script_recording_frame", "visual")["payload"]
    store.put("script_recording_frame", "visual", {**raw, **change})
    budget = FakeBudget(proposal())
    output = tmp_path / "mixed"
    result = author(mixed, output, budget)
    assert result["status"] == "skipped" and result["reason"] == reason
    assert not output.exists() and not budget.requests


def test_learner_cannot_substitute_an_invented_tree_action(mixed, tmp_path):
    draft = proposal()
    draft["steps"][1]["mode"] = "tree"
    draft["steps"][1]["action"] = {"type": "tap", "target": {"text": "Invented control"}}
    budget = MixedBudget(draft)
    output = tmp_path / "mixed"
    result = author(mixed, output, budget)
    assert result["status"] == "skipped"
    assert result["reason"] == "script_author_response_invalid"
    assert not output.exists() and len(budget.requests) == 2


@pytest.mark.parametrize(
    "action,extra,expected",
    [
        ("tap", {}, {"target": {"resource_id": "field"}}),
        ("long_press", {"duration_ms": 1750}, {"duration_ms": 1750, "target": {"resource_id": "field"}}),
        ("scroll", {"direction": "down"}, {"direction": "down"}),
        ("back", {}, {}),
        ("type", {}, {"parameter": "query", "target": {"resource_id": "field"}}),
        ("replace_text", {}, {"parameter": "query", "target": {"resource_id": "field"}}),
    ],
)
def test_compiler_owns_action_type_direction_and_duration(action, extra, expected):
    from dataclasses import replace
    from agent.skills.script_learning import _Evidence, _Frame

    frame = _Frame("screen", APP, ({"index": 2, "resource_id": "field"},), True)
    item = _Evidence("event:1@1", frame, frame, action, 2, None, None, None)
    item = replace(item, **extra)
    plan = script_mixed_learning._StepProposal(event=item.source, parameter=expected.get("parameter"))
    result = script_mixed_learning._tree_action(plan, item)
    assert result.model_dump(exclude_none=True) == {"type": action, **expected}


@pytest.mark.parametrize("source", ["recorded", "legacy", "wrong_observation", "password"])
def test_search_edit_uses_same_observation_for_the_raw_input_value(mixed, tmp_path, source):
    _, settings, fixture_store = mixed
    db, artifacts = fixture_store.db, fixture_store.artifacts
    state = AgentState(instruction="Enter the search query orchid", generate_test_script=True)
    task = db.create_task(state.instruction, state)
    db.update_task(task.id, status=TaskStatus.SUCCEEDED)
    store = TaskStore(db, artifacts, task.id)
    for key, index, value in (("before", 4, "Search, "), ("after", 2, "Search, orchid")):
        focus = FocusedElementEvidence(index=index, role="android.widget.EditText", text=value,
                                       editability="editable", password=source == "password" and key == "after")
        tree = f"foreground_package={APP}\n[{index}] EditText editable focused"
        package = ObservationPackage(CanonicalUI(app_id=APP), ObservationMode.TREE_ONLY, tree, None, None, [],
                                     observation_id=key, interaction_state=InteractionStateEvidence(focused_editable=focus))
        store.observe(package, state)
        frame = store.get("script_recording_frame", key)["payload"]
        if source in {"legacy", "wrong_observation"}:
            frame.pop("focused_editable")
            store.put("script_recording_frame", key, frame)
            meta = {"foreground_package": APP, "focused_interaction": {"focused_editable": {
                "index": index, "role": focus.role, "raw_text": value, "value_state": "present", "password": False,
            }}}
            update = {"runtime_update": {"current_observation_id": key if key == "before" or source == "legacy" else "stale"}}
            document = {"role": "executor", "rounds": [{"messages": [
                {"role": "user", "content": [{"type": "text", "text": "CURRENT OBSERVATION:\n" + json.dumps(meta)}]},
                {"role": "user", "content": json.dumps(update)},
            ]}]}
            ref = artifacts.save_content_addressed_bytes("llm", json.dumps(document).encode(), suffix=".json")
        else:
            ref = None
            if key == "after" and source == "password":
                assert frame["focused_editable"] is None
        action = {"type": "replace_text", "text": "orchid"}
        receipt = {"transaction_id": "search-edit", "dispatch_succeeded": True, "observation_accepted": True,
                   "observation_id": "after", "effect_outcome": "confirmed"}
        outcome = {"success": True, "receipt": receipt}
        TraceWriter(db, artifacts).write(task.id, kind="executor_tick", payload={
            "decision": "act" if key == "before" else "finish", "basis_observation_id": key, "observation_id": key,
            "observation_accepted": True, "llm_input_ref": ref, "action": action, "action_result": outcome,
        })
    store.put("event", "1", {"step": 1, "decision": "act", "observation_id": "before",
                             "submitted_action": action, "action_result": outcome})
    target = {"role": "EditText", "text": "Search, "}
    budget = MixedBudget({"decision": "propose", "parameters": {"query": {}}, "steps": [{
        "event": "event:1@1", "target": target, "parameter": "query",
        "before": [{"type": "target_present", "target": target}],
        "after": [{"type": "target_present", "target": {"role": "EditText", "text_parameter": "query", "text_prefix": "Search, "}}],
    }]})
    result = author((db.get_task(task.id), settings, store), tmp_path / "search", budget)
    if source in {"wrong_observation", "password"}:
        assert result["status"] == "skipped" and result["reason"] == "script_condition_not_grounded"
        assert len(budget.requests) == 1
    else:
        assert result["status"] == "candidate", result
        assert budget.requests[0][2]["events"][0]["input_check"] == {"role": "EditText", "text_prefix": "Search, "}
        script = result["candidate"]["script"]
        assert script["steps"][0]["after"][-1]["target"]["text_prefix"] == "Search, "
        assert "orchid" not in json.dumps(script)
        assert budget.requests[-1][2]["verified_input_bindings"] == [{
            "event": "event:1@1", "parameter": "query", "validated_after_observation": "observation:after@1",
            "literal_occurs_in_task_instruction": True,
        }]


@pytest.mark.parametrize("phase, repairs", [("author", True), ("reviewer", True), ("author", False), ("reviewer", False)])
def test_invalid_recording_reply_gets_one_budgeted_format_repair(mixed, tmp_path, monkeypatch, phase, repairs):
    async def select(**kwargs):
        return selection()

    class RepairBudget(MixedBudget):
        async def ask(self, model, system, payload, settings, *, user_content=None):
            matching_calls = sum(old_model == model for old_model, *_ in self.requests)
            if model == phase and (not matching_calls or not repairs):
                self.meter("model_call_started", {})
                self.requests.append((model, system, payload))
                if model == "author":
                    return {"decision": "propose", "steps": [{"mode": "tree", "action": {"type": "back", "target": {}}}]}
                raise LearningModelOutputError("model returned invalid JSON")
            return await super().ask(model, system, payload, settings, user_content=user_content)

    monkeypatch.setattr(script_mixed_learning, "select_visual_recording", select)
    budget = RepairBudget(proposal())
    result = author(mixed, tmp_path / "repair", budget)
    initial, retry = [request for request in budget.requests if request[0] == phase]
    assert initial[2] == retry[2]
    assert "failed format validation" in retry[1]
    assert result["budget"]["calls"] == len(budget.requests)
    if repairs:
        assert result["status"] == "candidate"
    else:
        assert result["reason"] == f"script_{phase}_response_invalid"


@pytest.mark.parametrize(("expected_source", "launcher_label", "starting_app", "launch_before", "error"), [
    ("ready", None, "com.larus.nova", [], None),
    ("prompt", None, "com.miui.home", [], "recording_inferred_after_not_bound_to_next_step"),
    ("ready", "豆包", "com.miui.home", [], None),
    ("ready", "微信", "com.miui.home", [], "source_crosses_app_boundary"),
    ("ready", None, APP, [present("start_state")], None),
    ("ready", None, APP, [present("missing")], "script_condition_not_grounded"),
    ("ready", None, "com.larus.nova", [present("start_state")], "recording_launch_requires_unsupported_start_state"),
    ("late_tree", None, "com.example.previous", [], None),
    ("missing_check", None, "com.example.previous", [], "script_check_has_no_observable_target"),
])
def test_selected_recording_skips_installation_but_requires_its_expected_screen(
    mixed, tmp_path, expected_source, launcher_label, starting_app, launch_before, error,
):
    _, settings, fixture_store = mixed
    db, artifacts = fixture_store.db, fixture_store.artifacts
    state = AgentState(instruction="Open and search", generate_test_script=True)
    task = db.create_task(state.instruction, state)
    db.update_task(task.id, status=TaskStatus.SUCCEEDED)
    store = TaskStore(db, artifacts, task.id)
    update_path = expected_source not in {"late_tree", "missing_check"}
    if update_path:
        store.put("human_input", "update", {"purpose": "confirmation", "status": "consumed", "outcome": "confirmed"})
    installer = "example.installer"
    target_app = "com.larus.nova" if launcher_label else APP
    home_tree = (f'[1] TextView raw_text="{launcher_label}"' if launcher_label
                 else 'TextView raw_text="Starting state" id=start_state')
    opening = {"type": "tap", "index": 1} if launcher_label else {"type": "launch", "app": target_app}
    for key, app, tree in (
        ("home", starting_app, home_tree),
        ("prompt", target_app, '[2] Button raw_text="Update" id=update_now' if update_path else ""),
        ("install", installer, '[3] Button raw_text="Open" id=open_app'),
        ("ready", target_app, '[5] Button raw_text="Search" id=search'),
        ("done", target_app, 'TextView raw_text="Results" id=results'),
    ):
        store.put("observation", key, {"app": app, "text": f"foreground_package={app}\n{tree}"})
        store.put("script_recording_frame", key, {
            "accepted": True, "mode": "tree-only" if tree else "image-only", "index_actionable": bool(tree),
        })
    update_actions = (
        ("prompt", "install", {"type": "tap", "index": 2}),
        ("install", "ready", {"type": "tap", "index": 3}),
    )
    for index, (before, after, action) in enumerate((
        ("home", "prompt", opening),
        *(update_actions if update_path else ()),
        ("ready", "done", {"type": "tap", "index": 5}),
    ), 1):
        receipt = {"transaction_id": f"tx-{index}", "dispatch_succeeded": True,
                   "observation_accepted": True, "observation_id": after, "effect_outcome": "confirmed"}
        if index == 1 and launcher_label:
            receipt.update(native_action_performed=True, effect_outcome="unknown",
                           effect_reason="action_dispatched_observation_available")
        outcome = {"success": True, "receipt": receipt}
        store.put("event", str(index), {"step": index, "decision": "act", "observation_id": before,
                                      "submitted_action": action, "action_result": outcome})
        TraceWriter(db, artifacts).write(task.id, kind="executor_tick", payload={
            "decision": "act", "basis_observation_id": before, "observation_id": before,
            "observation_accepted": True, "action": action, "action_result": outcome,
        })

    class SelectedBudget(MixedBudget):
        async def ask(self, model, system, payload, settings, *, user_content=None):
            if "confirmations" in payload:
                self.meter("model_call_started", {})
                assert len(payload["events"]) == 4
                return {"decision": "propose", "events": ["event:1@1", "event:4@1"]}
            return await super().ask(model, system, payload, settings, user_content=user_content)

    effect_frame = expected_source if update_path else "ready"
    post_launch_check = [] if expected_source == "missing_check" else [present("search")]
    budget = SelectedBudget({"decision": "propose", "steps": [
        {"event": "event:1@1", "before": launch_before, "after": post_launch_check,
         "after_observation": f"observation:{effect_frame}@1"},
        {"event": "event:4@1" if update_path else "event:2@1", "target": {"resource_id": "search"},
         "before": [present("search")], "after": [present("results")]},
    ]})
    result = author((db.get_task(task.id), settings, store), tmp_path / "filtered", budget)
    if error:
        assert result["reason"] == error
        assert not (tmp_path / "filtered").exists()
        return
    assert result["status"] == "candidate" and result["defer_verification"] and result["budget"]["actions"] == 0
    candidate = result["candidate"]
    assert len(candidate["script"]["steps"]) == 2
    launch = candidate["script"]["steps"][0]
    assert launch["action"] == {"type": "launch"}
    assert launch["before"] == candidate["script"]["initial"]
    if launch_before:
        assert launch["before"][0] == {"type": "app_is", "app_id": target_app}
        assert launch["before"][1]["target"]["resource_id"] == "start_state"
    else:
        assert launch["before"] == []
    assert launch["after"][0] == {"type": "app_is", "app_id": target_app}
    assert launch["after"][-1]["target"]["resource_id"] == "search"
    assert candidate["provenance"]["events"][0]["before"] == "observation:home@1"
    assert candidate["provenance"]["events"][0]["after"] == "observation:prompt@1"
    assert candidate["provenance"]["selection"]["inferred_after"] == {"event:1@1": "observation:ready@1"}
    assert candidate["provenance"]["selection"]["omissions"] == (["event:2@1", "event:3@1"] if update_path else [])
