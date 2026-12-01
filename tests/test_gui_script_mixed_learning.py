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
        {"event": "event:1@1", "mode": "tree", "action": {"type": "tap", "target": {"resource_id": "open_controls"}},
         "before": [present("open_controls")], "after": []},
        {"event": "event:2@1", "mode": "visual"},
        {"event": "event:3@1", "mode": "tree", "action": {"type": "tap", "target": {"resource_id": "verify_result"}},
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
    budget = MixedBudget(draft)
    output = tmp_path / "mixed"
    result = author(mixed, output, budget)
    assert result["status"] == "skipped"
    assert result["reason"] == "recording_action_mode_or_order_differs_from_trace"
    assert not output.exists() and len(budget.requests) == 1


@pytest.mark.parametrize("source", ["recorded", "legacy", "wrong_observation", "password"])
def test_search_edit_uses_same_observation_for_the_raw_input_value(mixed, tmp_path, source):
    _, settings, fixture_store = mixed
    db, artifacts = fixture_store.db, fixture_store.artifacts
    state = AgentState(instruction="Enter the search query", generate_test_script=True)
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
        "event": "event:1@1", "mode": "tree", "action": {"type": "replace_text", "target": target, "parameter": "query"},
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


@pytest.mark.parametrize(("expected_source", "launcher_label", "error"), [
    ("ready", None, None),
    ("prompt", None, "recording_inferred_after_not_bound_to_next_step"),
    ("ready", "豆包", None),
    ("ready", "微信", "source_crosses_app_boundary"),
])
def test_selected_recording_skips_installation_but_requires_its_expected_screen(
    mixed, tmp_path, expected_source, launcher_label, error,
):
    _, settings, fixture_store = mixed
    db, artifacts = fixture_store.db, fixture_store.artifacts
    state = AgentState(instruction="Open and search", generate_test_script=True)
    task = db.create_task(state.instruction, state)
    db.update_task(task.id, status=TaskStatus.SUCCEEDED)
    store = TaskStore(db, artifacts, task.id)
    store.put("human_input", "update", {"purpose": "confirmation", "status": "consumed", "outcome": "confirmed"})
    launcher, installer = "com.miui.home", "example.installer"
    target_app = "com.larus.nova" if launcher_label else APP
    home_tree = f'[1] TextView raw_text="{launcher_label}"' if launcher_label else 'TextView raw_text="Home"'
    opening = {"type": "tap", "index": 1} if launcher_label else {"type": "launch", "app": target_app}
    for key, app, tree in (
        ("home", launcher, home_tree),
        ("prompt", target_app, '[2] Button raw_text="Update" id=update_now'),
        ("install", installer, '[3] Button raw_text="Open" id=open_app'),
        ("ready", target_app, '[5] Button raw_text="Search" id=search'),
        ("done", target_app, 'TextView raw_text="Results" id=results'),
    ):
        store.put("observation", key, {"app": app, "text": f"foreground_package={app}\n{tree}"})
        store.put("script_recording_frame", key, {"accepted": True, "mode": "tree-only", "index_actionable": True})
    for index, (before, after, action) in enumerate((
        ("home", "prompt", opening),
        ("prompt", "install", {"type": "tap", "index": 2}),
        ("install", "ready", {"type": "tap", "index": 3}),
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

    budget = SelectedBudget({"decision": "propose", "steps": [
        {"event": "event:1@1", "mode": "launch", "after": [present("search")],
         "after_observation": f"observation:{expected_source}@1"},
        {"event": "event:4@1", "mode": "tree", "action": {"type": "tap", "target": {"resource_id": "search"}},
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
    assert candidate["script"]["steps"][0]["action"] == {"type": "launch"}
    assert candidate["script"]["steps"][0]["after"][-1]["target"]["resource_id"] == "search"
    assert candidate["provenance"]["events"][0]["after"] == "observation:prompt@1"
    assert candidate["provenance"]["selection"]["inferred_after"] == {"event:1@1": "observation:ready@1"}
    assert candidate["provenance"]["selection"]["omissions"] == ["event:2@1", "event:3@1"]
