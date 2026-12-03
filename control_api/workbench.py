"""Task snapshots and presentation events for the Console workbench."""

from agent.tool_registry import redact_value
from shared.hitl import HumanInputBroker
from shared.schemas import TaskStatus
from shared.steering import SteeringInbox
from shared.task_budgets import resumable_budget_failure
from control_api.services import task_execution_elapsed_ms


def workbench_task(task, db, *, read_only: bool, preview_supported: bool) -> dict:
    state = task.state
    runtime = state.revisable if state else None
    hitl_enabled = not read_only and HumanInputBroker(db).config(task.id)["enabled"]
    observation = db.latest_agent_record(task.id, "observation", image_only=True)
    frame = observation["payload"] if observation else {}
    image_ref = frame.get("image_ref")
    stage = runtime.stage if runtime else None
    return {
        "id": task.id,
        "instruction": task.instruction,
        "status": task.status.value,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "execution_elapsed_ms": task_execution_elapsed_ms(task),
        "device_serial": task.device_serial,
        "current_subgoal": (stage.goal if stage else None) or task.current_subgoal,
        "result": runtime.completion_reason if runtime else None,
        "failure_reason": task.failure_reason,
        "read_only": read_only,
        "can_resume": not read_only and (
            task.status == TaskStatus.PAUSED or resumable_budget_failure(task)
            or "recover" in task.recovery.get("available_actions", [])
        ),
        "hitl_enabled": hitl_enabled,
        "adjustments": SteeringInbox(db, task.id).projection() if hitl_enabled else [],
        "human_replies": _human_replies(db, task.id),
        "models": {
            "decision": state.manager_model if state else None,
            "executor": state.executor_model if state else None,
        },
        "preview_supported": preview_supported,
        "screenshot": {
            "ref": image_ref,
            "recorded_at": frame.get("recorded_at"),
        } if isinstance(image_ref, str) and image_ref else None,
    }


ROUND_EVENTS = {"agent_llm_round_started", "agent_llm_round_finished", "agent_llm_stream"}
TOOL_EVENTS = {"agent_tool_started", "agent_tool_finished", "agent_tool_failed"}
LIFECYCLE_EVENTS = {"operator_pause_requested", "task_paused", "operator_resume_requested"}
WORKBENCH_TRACE_KINDS = tuple(sorted(ROUND_EVENTS | TOOL_EVENTS | {"executor_tick", "system"}))
WORKBENCH_PAGE_SIZE = 128


def workbench_updates(db, task_id: str, after_event_id: int) -> dict:
    page = db.list_trace_page(
        task_id, after_id=after_event_id, limit=WORKBENCH_PAGE_SIZE + 1,
        kinds=WORKBENCH_TRACE_KINDS,
    )
    batch = page[:WORKBENCH_PAGE_SIZE]
    return {
        "after_event_id": after_event_id,
        "next_event_id": batch[-1][0] if batch else after_event_id,
        "has_more": len(page) > WORKBENCH_PAGE_SIZE,
        "events": [
            event for _, trace in batch if (event := workbench_event(trace.model_dump())) is not None
        ],
    }


def workbench_tool_details(db, task_id: str, invocation_id: str, call_id: str) -> dict | None:
    trace = db.latest_tool_trace(task_id, invocation_id, call_id)
    if trace is None:
        return None
    payload = trace.payload
    return redact_value({
        "arguments": payload.get("arguments"),
        "result": payload.get("local_result") or payload.get("result") or None,
        "summary": payload.get("result_summary"),
        "error": payload.get("error"),
    }, max_string=4000)


def _object(value):
    return value if isinstance(value, dict) else {}


def _items(value, limit):
    return value[:limit] if isinstance(value, list) else []


def _text(value, limit=2000):
    return redact_value(value.strip(), max_string=limit) if isinstance(value, str) and value.strip() else None


def _human_replies(db, task_id):
    replies = []
    for record in db.list_agent_records(task_id, "human_input"):
        value = record["payload"]
        timestamp = value.get("responded_at")
        if value.get("status") not in {"resolved", "consumed"} or not isinstance(timestamp, (int, float)):
            continue
        answers = [answer for item in _items(value.get("answers"), 3)
                   if (answer := _text(_object(item).get("text"), 4096))]
        replies.append({"interaction_id": record["key"], "outcome": value.get("outcome"), "ts": timestamp, "answers": answers})
    return replies


def _tool_content(payload):
    name = payload.get("name")
    args = _object(payload.get("arguments"))
    if name in {"submit_planner_decision", "submit_steering_decision"}:
        plan = _object(args.get("plan"))
        goal = _text(_object(plan.get("current_stage")).get("goal"))
        reason = _text(args.get("reason"))
        roadmap = dict.fromkeys(item for value in _items(plan.get("assumption_roadmap"), 8)
                                if (item := _text(value, 500)) and item not in {goal, reason})
        return {"headline": goal or reason, "decision": _text(args.get("decision"), 40),
                "reason": reason if goal and reason != goal else None, "roadmap": list(roadmap)}
    if name == "ask_user":
        questions = []
        for question in _items(args.get("questions"), 3) or [args]:
            question = _object(question)
            if prompt := _text(question.get("question"), 500):
                options = [label for option in _items(question.get("options"), 3)
                           if (label := _text(_object(option).get("label"), 100))]
                questions.append({"prompt": prompt, "reason": _text(question.get("reason"), 300), "options": options})
        return {"questions": questions} if questions else {}
    if name == "submit_executor_step":
        return {"headline": _text(args.get("summary"))}
    if name == "submit_reviewer_decision":
        return {"headline": _text(args.get("reason"))}
    if name == "search_installed_apps":
        return {"headline": _text(payload.get("result_summary")), "lines": [query] if (query := _text(args.get("query"), 300)) else []}
    if name == "save_summary":
        lines = [line for key in ("critical_context", "decisions_and_attempts", "results") if (line := _text(args.get(key), 1000))]
        if lines:
            return {"headline": lines[0], "lines": lines[1:]}
    return {}


def workbench_event(event: dict) -> dict | None:
    kind = event["kind"]
    payload = event["payload"]
    event_name = payload.get("event")
    if kind in ROUND_EVENTS:
        keys = ("round_id", "role", "attempt", "sequence", "model", "tool_call_count", "latency_ms")
        projected = {key: payload[key] for key in keys if key in payload}
        if kind == "agent_llm_stream" and payload.get("status") in ("started", "streaming", "completed", "failed"):
            projected["status"] = payload["status"]
        if progress := _text(payload.get("progress_text"), 4000):
            projected["progress_text"] = progress
        usage = payload.get("usage")
        if isinstance(usage, dict):
            projected["usage"] = {
                key: usage[key] for key in ("input_tokens", "output_tokens", "cached_read_tokens")
                if key in usage
            }
    elif kind in TOOL_EVENTS:
        keys = ("call_id", "invocation_id", "llm_round_order", "name", "role", "status", "elapsed_ms")
        projected = {key: payload[key] for key in keys if key in payload}
        projected.update({key: value for key, value in _tool_content(payload).items() if value})
        if kind == "agent_tool_failed" and (reason := _text(payload.get("error"), 500)):
            projected["failure"] = reason
    elif kind == "executor_tick":
        action = payload.get("action")
        result = payload.get("action_result")
        projected = {
            "action_type": action.get("type") if isinstance(action, dict) else None,
            "success": result.get("success") if isinstance(action, dict) and isinstance(result, dict) else None,
        }
        text = payload.get("summary")
        timing = payload.get("timing")
        elapsed = payload.get("role_elapsed_ms", payload.get("elapsed_ms"))
        if elapsed is None and isinstance(timing, dict):
            elapsed = timing.get("elapsed_ms")
        if isinstance(elapsed, (int, float)):
            projected["elapsed_ms"] = elapsed
        if isinstance(stage := payload.get("subgoal_at_tick"), str) and stage.strip():
            projected["stage_goal"] = stage[:1000]
        if isinstance(text, str):
            projected["progress_text"] = text[:2000]
    elif kind == "system" and event_name == "human_input_resolved":
        projected = {key: payload.get(key) for key in ("interaction_id", "outcome")}
    elif kind == "system" and isinstance(event_name, str) and event_name in LIFECYCLE_EVENTS:
        projected = {"event": event_name}
    else:
        return None
    return {**event, "message": "", "payload_ref": None, "payload": projected}
