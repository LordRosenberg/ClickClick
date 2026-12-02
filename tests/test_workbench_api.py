import asyncio
import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

from httpx import ASGITransport, AsyncClient

from agent.skills.script_schema import GuiScript, script_fingerprint
from agent.traces import TraceWriter
from shared.hitl import HitlConfig, HumanInputBroker
from shared.artifacts import ArtifactStore
from shared.db import Database
from shared.schemas import TaskStatus, TraceEvent
from shared.steering import SteeringInbox
from tests.test_task_pause import app


async def test_script_activity_preserves_rejection_reason_without_replay(app, monkeypatch):
    db = app.state.db
    jobs = app.state.script_generation_jobs
    from shared.schemas import AgentState

    source = db.create_task("Record a demo", AgentState(instruction="Record a demo", generate_test_script=True))
    assert jobs.request(source.id)
    db.update_task(source.id, status=TaskStatus.SUCCEEDED)
    reason = "Step 2 does not establish the requested result."

    async def reject(task, *, budget, **kwargs):
        assert budget.max_actions == 0
        return {"status": "rejected", "reason": "script_reviewer_rejected",
                "review": {"decision": "reject", "reason": reason}}

    monkeypatch.setattr("agent.skills.script_generation_jobs._author", reject)
    assert jobs.enqueue(source.id)
    await asyncio.wait_for(jobs._jobs[source.id], 5)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        base = f"/api/tasks/{source.id}"
        activity = (await client.get(f"{base}/script-activity")).json()
        assert activity["generation"]["status"] == "blocked"
        assert activity["review"] == {"decision": "reject", "reason": reason}
        assert activity["can_regenerate"] and activity["runs"] == []
        assert "manual_replay" not in activity
        assert (await client.get(f"{base}/script-generation/download")).status_code == 404


async def test_confirmed_draft_replays_on_owned_device_and_keeps_original_review(app, monkeypatch):
    db = app.state.db
    source = db.create_task("Record a demo")
    db.update_task(source.id, status=TaskStatus.SUCCEEDED)
    driver = app.state.driver_pool.get("fixture")

    async def inventory():
        return [{"key": "fixture", "driver_id": "local", "state": "device", "platform": "android"}]

    monkeypatch.setattr(app.state.driver_pool, "inventory", inventory)
    app_condition = {"type": "app_is", "app_id": "com.example.demo"}
    script = {
        "script_id": "demo", "app_id": "com.example.demo",
        "parameters": {"query": {"max_length": 32}}, "initial": [app_condition], "final": [app_condition],
        "steps": [{"id": "play", "before": [app_condition], "after": [app_condition],
                   "action": {"type": "tap", "target": {"text": "Play"}}}],
    }
    fingerprint = script_fingerprint(GuiScript.model_validate_json(json.dumps(script)))
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("script.json", json.dumps({
            "script": script, "script_hash": fingerprint, "provenance": {"task_id": source.id},
            "review": {"decision": "pending", "reason": "Awaiting review"},
        }))
    bundle = app.state.artifacts.save_bytes("script_recording", buffer.getvalue(), ".zip")
    generation = {"status": "draft", "bundle_ref": bundle, "script_hash": fingerprint}
    db.append_agent_record(source.id, "script_generation", "mixed", generation)
    body = {"device_key": "fixture", "script_hash": fingerprint, "request_key": "test-replay",
            "parameters": {"query": "sample"}, "confirmed": True}
    base = f"/api/tasks/{source.id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"{base}/script-activity")
        assert response.json()["manual_replay"]["parameters"] == {"query": {"max_length": 32}}
        path = f"{base}/script-generation/replay"
        assert (await client.post(path, json={**body, "confirmed": False})).status_code == 400
        assert (await client.post(path, json={**body, "parameters": {}})).status_code == 422
        assert (await client.post(path, json={**body, "script_hash": "a" * 64})).status_code == 409
        busy = db.create_task("Own the device", device_serial="fixture")
        assert (await client.post(path, json=body)).status_code == 409
        db.update_task(busy.id, status=TaskStatus.CANCELLED)
        assert driver.actions == []

        response = await client.post(path, json=body)
        assert response.status_code == 200, response.text
        replay_id = response.json()["task_id"]
        handle = app.state.running_tasks.get(replay_id)
        if handle:
            await asyncio.wait_for(handle, 10)
        assert (await client.post(path, json=body)).json()["task_id"] == replay_id
        assert len(driver.actions) == 1
        binding = db.get_agent_record(replay_id, "gui_script_run", "binding")["payload"]
        assert binding["fixture"] is None and binding["replay_options"]["allow_launch_from_current_app"]
        activity = (await client.get(f"{base}/script-activity")).json()
        assert activity["generation"] == generation
        assert activity["review"]["decision"] == "pending"
        result, = activity["runs"]
        assert result["kind"] == "manual" and result["status"] == "succeeded"
        assert result["final_asserted"] is True and result["steps"][0]["before_ref"]

        from evaluation import gui_script_host

        entered, release = asyncio.Event(), asyncio.Event()
        execute = gui_script_host._execute_replay

        async def wait_for_pause(*args, **kwargs):
            entered.set()
            await release.wait()
            return await execute(*args, **kwargs)

        monkeypatch.setattr(gui_script_host, "_execute_replay", wait_for_pause)
        response = await client.post(path, json={**body, "request_key": "pause-replay"})
        paused_id = response.json()["task_id"]
        handle = app.state.running_tasks[paused_id]
        await asyncio.wait_for(entered.wait(), 10)
        pause = await client.post(f"/api/tasks/{paused_id}/pause")
        assert pause.json()["status"] == "pausing"
        release.set()
        await asyncio.wait_for(handle, 10)
        assert db.get_task(paused_id).status == TaskStatus.PAUSED
        assert len(driver.actions) == 1


async def test_workbench_keeps_large_pending_round_visible(app):
    db = app.state.db
    task = db.create_task("Read the screen")
    trace = TraceWriter(db, app.state.artifacts, app.state.bus)
    trace.write(task.id, kind="agent_llm_round_started", payload={
        "round_id": "planner:round:1", "role": "planner", "model": "test",
        "prompt_measurements": {"whole_request": "x" * 3000},
    })
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/tasks/{task.id}/workbench?after_event_id=0")
        assert response.status_code == 200
        [event] = response.json()["updates"]["events"]
        assert event["payload"] == {"round_id": "planner:round:1", "role": "planner", "model": "test"}


async def test_workbench_recovers_all_steering_receipts_and_keeps_diagnostics_in_trace(app):
    db = app.state.db
    task = db.create_task("Export the weekly report", device_serial="fixture")
    db.update_task(task.id, status=TaskStatus.PAUSED)
    HumanInputBroker(db).configure(task.id, HitlConfig(enabled=True))
    base = f"/api/tasks/{task.id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/workbench/tasks")).json()[0]["id"] == task.id
        for i, instruction in enumerate(("Yesterday only", "Save to Downloads"), 1):
            response = await client.post(f"/api/assistant/tasks/{task.id}/steer",
                                         json={"instruction": instruction, "request_key": str(i)})
            assert response.status_code == 200
            assert response.json()["revision"] == i

        SteeringInbox(db, task.id).applied(2, "Applied the new date and path")
        db.update_task(task.id, status=TaskStatus.SUCCEEDED)
        result = (await client.get(f"{base}/workbench")).json()
        assert result["instruction"] == task.instruction
        assert result["status"] == "succeeded"
        assert result["hitl_enabled"] is True
        assert result["preview_supported"] is False
        assert [change["status"] for change in result["adjustments"]] == ["applied", "applied"]
        assert [change["instruction"] for change in result["adjustments"]] == ["Yesterday only", "Save to Downloads"]

        db.add_trace(TraceEvent(task_id=task.id, kind="agent_llm_round_finished",
                                payload={"round_id": "round", "progress_text": "Checked dates",
                                         "reasoning_summary": "diagnostic-only", "request_ref": "debug"}))
        db.add_trace(TraceEvent(task_id=task.id, kind="agent_tool_finished",
                                payload={"call_id": "call", "invocation_id": "inv", "name": "ask_user",
                                         "status": "succeeded", "arguments": {"text": "diagnostic-only"}}))
        for event in ("operator_pause_requested", "task_paused", "operator_resume_requested"):
            db.add_trace(TraceEvent(task_id=task.id, kind="system", payload={"event": event}))
        body = (await client.get(f"{base}/stream?view=workbench")).text
        projected = [json.loads(item.removeprefix("data: ")) for item in body.splitlines() if item.startswith("data: ")]
        assert [event["payload"] for event in projected] == [
            {"round_id": "round", "progress_text": "Checked dates"},
            {"call_id": "call", "invocation_id": "inv", "name": "ask_user", "status": "succeeded"},
            {"event": "operator_pause_requested"},
            {"event": "task_paused"},
            {"event": "operator_resume_requested"},
        ]
        assert "diagnostic-only" in (await client.get(f"{base}/stream")).text


async def test_workbench_polls_saved_steps_and_loads_redacted_call_details(app, monkeypatch):
    monkeypatch.setattr("control_api.workbench.WORKBENCH_PAGE_SIZE", 2)
    db = app.state.db
    task = db.create_task("Open the app")
    other = db.create_task("Another task")
    db.update_task(task.id, status=TaskStatus.RUNNING)
    base = f"/api/tasks/{task.id}/workbench"
    call = {"invocation_id": "inv", "call_id": "call", "name": "search_installed_apps"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        initial = await client.get(base, params={"after_event_id": 0})
        assert initial.headers["cache-control"] == "no-store"
        assert initial.json()["status"] == "running"
        assert initial.json()["updates"] == {
            "after_event_id": 0, "next_event_id": 0, "has_more": False, "events": [],
        }
        db.add_trace(TraceEvent(task_id=other.id, kind="agent_tool_started", payload=call))
        db.add_trace(TraceEvent(task_id=task.id, kind="agent_tool_started", payload=call))
        db.add_trace(TraceEvent(task_id=task.id, kind="system", payload={"event": "diagnostic"}))
        db.add_trace(TraceEvent(
            task_id=task.id, kind="agent_tool_failed",
            payload={**call, "status": "precondition_not_met",
                     "arguments": {"query": "Example", "resolution_ticket": "private"},
                     "result": {"candidates": []}, "error": "app_resolution_miss",
                     "result_summary": "No matching installed apps", "model_result": {"internal": True}},
        ))
        page = (await client.get(base, params={"after_event_id": 0})).json()["updates"]
        assert page["has_more"] is True
        assert [event["kind"] for event in page["events"]] == ["agent_tool_started"]

        db.update_task(task.id, status=TaskStatus.SUCCEEDED)
        second = (await client.get(base, params={"after_event_id": page["next_event_id"]})).json()
        assert second["status"] == "succeeded"
        assert second["updates"]["has_more"] is False
        assert [event["payload"] for event in second["updates"]["events"]] == [
            {**call, "status": "precondition_not_met", "headline": "No matching installed apps",
             "lines": ["Example"], "failure": "app_resolution_miss"},
        ]
        params = {"invocation_id": "inv", "call_id": "call"}
        detail = await client.get(f"{base}/tool", params=params)
        assert detail.json() == {
            "arguments": {"query": "Example", "resolution_ticket": "[REDACTED]"},
            "result": {"candidates": []},
            "summary": "No matching installed apps",
            "error": "app_resolution_miss",
        }
        assert (await client.get(f"{base}/tool", params={**params, "invocation_id": "wrong"})).status_code == 404


async def test_workbench_shows_recorded_plan_question_and_pausing_reply(app):
    db = app.state.db
    task = db.create_task("Find the report")
    db.append_agent_record(task.id, "human_input", "reply", {
        "status": "resolved", "outcome": "answered", "responded_at": 123.0,
        "answers": [{"text": "Pause for now", "option_id": "pause"}], "checkpoint": "private",
    })
    events = [
        ("submit_planner_decision", {"decision": "execute", "plan": {"current_stage": {"goal": "Search reports"},
                                          "assumption_roadmap": ["Search reports", "Open the newest report", "Open the newest report"]},
                                    "reason": "Use the search page"}),
        ("ask_user", {"questions": [{"id": "next", "question": "Try the web app?", "options": [
            {"id": "web", "label": "Use web app"}, {"id": "pause", "label": "Pause for now"}]}]}),
    ]
    for name, arguments in events:
        db.add_trace(TraceEvent(task_id=task.id, kind="agent_tool_started", payload={
            "name": name, "role": "planner", "call_id": name, "arguments": {**arguments, "secret": "private"},
        }))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/tasks/{task.id}/workbench?after_event_id=0")
    snapshot = response.json()
    plan, question = [event["payload"] for event in snapshot["updates"]["events"]]
    assert plan["headline"] == "Search reports"
    assert plan["decision"] == "execute"
    assert plan["reason"] == "Use the search page"
    assert plan["roadmap"] == ["Open the newest report"]
    assert question["questions"] == [{"prompt": "Try the web app?", "reason": None,
                                      "options": ["Use web app", "Pause for now"]}]
    assert snapshot["human_replies"] == [{"interaction_id": "reply", "outcome": "answered", "ts": 123.0,
                                          "answers": ["Pause for now"]}]
    assert "private" not in response.text


async def test_workbench_step_frames_require_matching_observation(app):
    db = app.state.db
    task = db.create_task("Open settings")
    db.add_step(task.id, "settings", 0, {
        "executor_decision": "act", "observation_id": "before", "annotated_ref": "history_images/before.bin",
        "post_observation_id": "after", "post_annotated_ref": "history_images/after.bin",
    })
    url = f"/api/tasks/{task.id}/workbench/step-frames"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exact = await client.get(url, params={"step": 1, "observation_id": "before"})
        assert exact.json() == {"before": "history_images/before.bin", "after": "history_images/after.bin"}
        for step, observation in [(1, "different"), (2, "before")]:
            response = await client.get(url, params={"step": step, "observation_id": observation})
            assert response.json() == {"before": None, "after": None}


async def test_script_activity_keeps_source_steps_and_fixture_observations_separate(app):
    db = app.state.db
    source = db.create_task("Record my settings")
    unrelated = db.create_task("Another recording")
    data_dir = app.state.settings.data_dir
    verification_id = "a" * 32
    runtime = data_dir / "recorded-script-verification" / verification_id / "verification" / "first-runtime"
    source_store = ArtifactStore(app.state.settings.artifacts_dir)
    source_before = source_store.save_bytes("history_images", b"source before")
    source_after = source_store.save_bytes("history_images", b"source after, with interruption")
    inferred_after = source_store.save_bytes("history_images", b"later observation")
    db.append_agent_record(source.id, "observation", "before", {"image_ref": source_before})
    db.append_agent_record(source.id, "observation", "after", {"image_ref": source_after})
    db.append_agent_record(source.id, "observation", "after", {"image_ref": inferred_after})
    db.append_agent_record(unrelated.id, "observation", "foreign", {"image_ref": inferred_after})
    with BytesIO() as buffer:
        with ZipFile(buffer, "w") as archive:
            archive.writestr("script.json", json.dumps({
                "script": {"steps": [{"id": step_id, "before": [], "action": {"type": "tap"}, "after": []}
                                       for step_id in ("step-1", "step-2-focus", "step-2", "step-3")]},
                "provenance": {"task_id": source.id, "events": [
                    {"event": "event:3@1", "before": "observation:before@1", "after": "observation:after@1"},
                    {"event": "event:8@1", "before": "observation:before@1", "after": "observation:after@1"},
                    {"event": "event:9@1", "before": "observation:foreign@1", "after": "observation:after@2"},
                ]},
                "review": {"decision": "accept", "reason": "Supported by the captured transition"},
            }))
        bundle = source_store.save_bytes("script_recording", buffer.getvalue(), ".zip")
    db.append_agent_record(source.id, "script_generation", "mixed", {
        "status": "verifying", "bundle_ref": bundle,
    })
    marker = runtime.parents[2] / "active" / (sha256(source.id.encode()).hexdigest() + ".json")
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"run_id": verification_id}), encoding="utf-8")
    fixture = Database(runtime / "clickclick.db")
    try:
        replay = fixture.create_task("Fixture replay")
        fixture.append_agent_record(replay.id, "gui_script_run", "binding", {"script_hash": "hash"})
        fixture.update_task(replay.id, status=TaskStatus.RUNNING)
        store = ArtifactStore(runtime / "artifacts")
        before = store.save_bytes("history_images", b"before")
        after = store.save_bytes("history_images", b"after")
        fixture.append_agent_record(replay.id, "observation", "before", {"image_ref": before})
        fixture.append_agent_record(replay.id, "observation", "after", {"image_ref": after})
        fixture.add_step(replay.id, "step-1", 0, {
            "script_step_id": "step-1", "origin": "takeover", "observation_id": "before", "after_observation_id": "after",
            "submitted_action": {"type": "tap"}, "action_result": {"success": True},
        })
    finally:
        fixture.close()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        empty = await client.get(f"/api/tasks/{unrelated.id}/script-activity")
        assert empty.json() == {"generation": None, "steps": [], "runs": []}
        activity = await client.get(f"/api/tasks/{source.id}/script-activity")
        assert activity.status_code == 200
        data = activity.json()
        assert [(step["source_step"], step.get("before_ref"), step.get("after_ref")) for step in data["steps"]] == [
            (4, source_before, source_after),
            (9, source_before, None),
            (9, None, source_after),
            (10, None, inferred_after),
        ]
        assert data["review"] == {"decision": "accept", "reason": "Supported by the captured transition"}
        artifact = await client.get(f"/api/tasks/{source.id}/artifacts/{source_after}")
        assert artifact.status_code == 200 and artifact.content == b"source after, with interruption"
        run, = data["runs"]
        assert run["task_id"] == replay.id and run["status"] == "running"
        assert run["steps"][0]["before_ref"] == before
        assert run["steps"][0]["after_ref"] == after
        assert run["steps"][0]["origin"] == "takeover"
        artifact = await client.get(f"/api/tasks/{replay.id}/artifacts/{after}")
        assert artifact.status_code == 200 and artifact.content == b"after"
