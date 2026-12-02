"""Task-scoped records. Storage assigns identity; models supply meaning."""

import json
import time
import uuid
from typing import Any

from agent.revisable.history import note_directory, page, stage_directory
from agent.revisable.recall import source_id
from agent.revisable.scope import foreground_app_verified, has_desktop_scope
from agent.revisable.summary import project_summary
from driver.desktop_target import DESKTOP_LABELS
from perception.input_evidence import interaction_envelope
from perception.observation import ObservationPackage, decoded_image_size
from shared.artifacts import ArtifactStore, image_suffix
from shared.db import Database
from shared.file_lock import FileLockBusy
from shared.schemas import AgentState


class TaskStore:
    def __init__(self, db: Database, artifacts: ArtifactStore, task_id: str):
        self.db, self.artifacts, self.task_id = db, artifacts, task_id
        self.budget_snapshot = None
        self.jev_status_context = False

    def project_summary(self, value, retained_packet=None):
        from agent.revisable.memory_checks import summary_checks
        return project_summary(value, retained_packet, text_checks=summary_checks(self, value))

    def put(self, kind: str, key: str, payload: dict) -> dict:
        from shared.task_control import check_invocation, current_lease
        check_invocation()
        lease = current_lease.get()
        if lease is not None and kind in {"dialogue", "planner", "reviewer", "compaction"}:
            payload = {**payload, "_invocation_id": lease.identity}
        return self.db.append_agent_record(self.task_id, kind, key, payload)

    def _discarded(self, record):
        identity = record["payload"].get("_invocation_id")
        return identity and self.db.get_agent_record(self.task_id, "obsolete_invocation", identity) is not None

    def get(self, kind: str, key: str, version: int | None = None) -> dict:
        record = self.db.get_agent_record(self.task_id, kind, key, version)
        if record is None or self._discarded(record):
            raise ValueError(f"Unknown {kind}: {key}")
        return record

    def records(self, kind: str) -> list[dict]:
        return [row for row in self.db.list_agent_records(self.task_id, kind) if not self._discarded(row)]

    def role_prompt(self, role, config):
        """Freeze all role texts together, including across later source updates."""
        from agent.interaction_policy import POLICY_VERSION, interaction_profile
        from agent.prompts import render_role_system
        profile = interaction_profile(enabled=config["enabled"], mode=config["mode"])
        row = self.db.get_agent_record(self.task_id, "prompt_policy", "roles")
        if row is None:
            from driver.desktop_target import is_desktop_binding

            task = self.db.get_task(self.task_id)
            desktop_actions = is_desktop_binding(task.device_serial if task else None)
            payload = {
                "version": POLICY_VERSION, "profile": profile.name, "wire": profile.snapshot(),
                "roles": {name: render_role_system(name, hitl_enabled=profile.enabled,
                                                  hitl_mode=config["mode"], desktop_actions=desktop_actions)
                          for name in ("planner", "executor", "reviewer")},
            }
            row = self.put("prompt_policy", "roles", payload)
        if row["payload"]["profile"] != profile.name:
            raise ValueError("Task interaction profile changed after prompt freeze")
        return row["payload"]["roles"][role]

    def resolve_observation(self, reference: str) -> dict:
        exact = self.db.get_agent_record(self.task_id, "observation", reference)
        if exact is not None:
            return exact
        candidates = [
            row for row in self.records("observation") if row["key"].startswith(reference)
        ]
        if len(reference) >= 8 and len(candidates) == 1:
            return candidates[0]
        raise ValueError("Unknown or ambiguous observation reference; use a listed observation ID")

    def observe(self, package: ObservationPackage, state: AgentState) -> None:
        self.record_stage(state)
        visit = {"step": state.step_number, "stage_id": state.revisable.stage_id}
        existing = self.db.get_agent_record(self.task_id, "observation", package.observation_id)
        if existing:
            payload = existing["payload"]
            if visit not in payload["visits"]:
                payload["visits"].append(visit)
                if visit["stage_id"] not in payload["stage_ids"]:
                    payload["stage_ids"].append(visit["stage_id"])
                self.put("observation", package.observation_id, payload)
            if state.generate_test_script:
                self._retain_script_frame(package)
            return
        image = package.image_for_llm or package.clean_png or package.annotated_png
        try:
            image_ref = self.artifacts.save_bytes("history_images",image) if image else None
        except OSError:
            image_ref = None
        capture_meta = getattr(package, "capture_meta", None) or {}
        capabilities = capture_meta.get("capabilities")
        capabilities = capabilities if isinstance(capabilities, dict) else {}
        scoped_app = capabilities.get("platform") in DESKTOP_LABELS or has_desktop_scope(capabilities)
        accepted = getattr(package, "accepted", False)
        skill_app_id = (
            package.ui.app_id
            if accepted and foreground_app_verified(capabilities) else ""
        )
        action_capabilities = {
            field: capabilities[field]
            for field in ("platform", "actions", "keys", "unsupported", "input", "screen_detail")
            if field in capabilities
        } if scoped_app and accepted and "actions" in capabilities else {}
        self.put(
            "observation",
            package.observation_id,
            {
                "step": state.step_number,
                "recorded_at": time.time(),
                "stage_id": state.revisable.stage_id,
                "stage_ids": [state.revisable.stage_id],
                "visits": [visit],
                "app": package.ui.app_id,
                **({"skill_app_id": skill_app_id} if scoped_app else {}),
                **({"action_capabilities": action_capabilities} if action_capabilities else {}),
                "text": package.text_for_llm,
                "image_ref": image_ref,
            },
        )
        if state.generate_test_script:
            self._retain_script_frame(package)

    def _retain_script_frame(self, package: ObservationPackage) -> None:
        """Keep the original bytes and coordinate metadata for a recorded observation."""
        kind = "script_recording_frame"
        existing = self.db.get_agent_record(self.task_id, kind, package.observation_id)
        if existing and existing["payload"].get("image_ref"):
            return

        payload = {
            "status": "unavailable",
            "image_ref": None,
            "mode": package.mode.value,
            "accepted": package.accepted,
            "index_actionable": package.index_actionable,
            "captured_monotonic_ms": package.captured_monotonic_ms,
            "coordinate_space_id": package.coordinate_space_id,
            "frame_size": [package.frame_width, package.frame_height],
            "rotation_degrees": package.rotation_degrees,
            "crop_box": list(package.crop_box) if package.crop_box is not None else None,
            "pixel_provider": package.capture_meta.get("pixel_provider"),
        }
        if package.accepted and package.mode.value != "image-only":
            focus = interaction_envelope(package.interaction_state)["focused_editable"]
            payload["focused_editable"] = focus if focus and not focus["password"] else None
        if not package.accepted:
            payload["reason"] = "observation_not_accepted"
        elif not package.clean_png:
            payload["reason"] = "original_pixels_unavailable"
        else:
            size = decoded_image_size(package.clean_png)
            if min(size) <= 0:
                payload["reason"] = "invalid_original_pixels"
            else:
                payload["image_size"] = list(size)
                try:
                    ref = self.artifacts.save_content_addressed_bytes(
                        "script_recording_frames", package.clean_png, suffix=image_suffix(package.clean_png)
                    )
                except (OSError, FileLockBusy):
                    payload["reason"] = "original_image_write_failed"
                else:
                    payload.update(status="saved", image_ref=ref)
        if existing is None or existing["payload"] != payload:
            self.put(kind, package.observation_id, payload)

    def record_stage(self, state: AgentState) -> None:
        runtime = state.revisable
        if runtime.stage is None:
            return
        existing = self.db.get_agent_record(self.task_id, "stage", runtime.stage_id)
        payload = {
            "goal": runtime.stage.goal,
            "target_app": runtime.stage.target_app,
            "skill_ids": list(runtime.stage.skill_ids),
            "first_seen_step": existing["payload"]["first_seen_step"]
            if existing
            else state.step_number,
            "last_seen_step": state.step_number,
        }
        if existing is None or existing["payload"] != payload:
            self.put("stage", runtime.stage_id, payload)

    def save_measurement(self, data: dict, state: AgentState) -> str:
        row = self.put("measurement", uuid.uuid4().hex, {**data, "step": state.step_number})
        return source_id("measurement", row)

    def measurements(self, character_budget: int = 6000) -> list[dict]:
        items = []
        for row in reversed(self.records("measurement")):
            item = {"source": source_id("measurement", row), **row["payload"]}
            size = len(json.dumps(item, ensure_ascii=False))
            if size > character_budget or len(items) == 4:
                break
            items.append(item)
            character_budget -= size
        return list(reversed(items))

    def unresolved_notes(self) -> list[dict]:
        return [{"note_key": row["key"], "source": source_id("note", row),
                 "question": row["payload"]["unresolved"]}
                for row in self.records("note") if row["payload"].get("unresolved")]

    def note_index(self) -> list[dict]:
        return note_directory(self)

    def retained_notes(self, character_budget: int = 3000) -> dict:
        """Restore selected text, not a model-generated summary or truth verdict."""
        rows = [row for row in reversed(self.records("note")) if row["payload"].get("retained")]
        # Legacy experiment records remain readable, behind executor-written facts.
        rows.sort(key=lambda row: row["payload"].get("origin") == "compaction_attempt")
        packet = {
            "items": [], "omitted_count": len(rows),
            "policy": "Model-written working memory, not independent verification. Check original sources only for a material conflict or missing detail. Omitted entries: note directory/read_history.",
        }
        for row in rows:
            note = row["payload"]
            item = {"note_key": row["key"], "source": source_id("note", row),
                    "text": note["retained"], "written_step": note.get("written_step")}
            candidate = {**packet, "items": [*packet["items"], item],
                         "omitted_count": packet["omitted_count"] - 1}
            if len(json.dumps(candidate, ensure_ascii=False)) <= character_budget:
                packet = candidate
        from agent.revisable.memory_checks import note_source_checks
        selected = {item["source"] for item in packet["items"]}
        checks = note_source_checks(self, [row for row in rows if source_id("note", row) in selected])
        if checks:
            packet["cited_summary_text_checks"] = checks
        return packet

    def context(
        self, state: AgentState, observation_id: str, role: str = "executor"
    ) -> dict[str, Any]:
        runtime = state.revisable
        # Internal directories retain versions for review/digests. Only the model
        # projection omits redundant fields; canonical source includes the version.
        note_rows = [{key: value for key, value in note.items()
                      if key not in {"version", "observation_ids", "omitted_source_count", "stage_id"}}
                     for note in self.note_index()]
        notes = page(note_rows, "notes", character_budget=2400)
        context = {
            "original_instruction": state.instruction,
            "current_device_date": state.current_device_date or None,
            "temporal_conventions": list(state.temporal_conventions),
            "current_stage": runtime.stage.model_dump() if runtime.stage else None,
            "latest_plan": runtime.plan.model_dump() if runtime.plan else None,
            "plan_reason": runtime.plan_reason,
            "plan_revision": runtime.revision,
            "stage_id": runtime.stage_id,
            "stage_start_step": runtime.stage_start_step,
            "current_step": state.step_number,
            "current_observation_id": observation_id,
            "feedback": runtime.feedback,
            "unresolved_questions": self.unresolved_notes(),
            "tool_measurements": self.measurements(),
            "notes": notes["notes"],
            "omitted_note_count": notes["total"] - len(notes["notes"]),
            "note_next_offset": notes["next_offset"],
        }
        if state.recovery:
            context["recovery_summary"] = state.recovery
            context["recovery_policy"] = (
                "The previous action result may be unknown: it may or may not have executed. "
                "Use the latest current observation, original goal and known history to decide "
                "what to do next. You may continue, observe again, operate again, replan or "
                "finish under normal task rules. Unknown is not success or failure and does "
                "not require an extra confirmation. Use existing HITL only for an actual "
                "user choice required by the task. Current-state inference does not prove "
                "historical execution."
            )
        fact_updates = self.db.list_agent_records(self.task_id,"recovery_fact")[-4:]
        if fact_updates:
            context["execution_fact_updates"] = [{"source":source_id("recovery_fact",row),**row["payload"]} for row in fact_updates]
        if self.budget_snapshot is not None:
            context["remaining_budget"] = self.budget_snapshot()
        from shared.hitl import HumanInputBroker
        human = HumanInputBroker(self.db)
        if human.config(self.task_id)["enabled"]:
            from shared.steering import SteeringInbox
            changes = SteeringInbox(self.db, self.task_id).projection()
            if changes:
                context["user_adjustments"] = changes
                context["instruction_revision"] = changes[-1]["revision"]
                context["user_adjustment_policy"] = (
                    "These are ordered later user instructions. Apply explicit changes to conflicting "
                    "parts of the initial request, retaining other requirements. Planner owns changed "
                    "goals. Actual effects remain facts; do not automatically undo or replay them.")
            if "remaining_budget" in context:
                records = self.records("human_input")
                context["remaining_budget"]["human_queries"] = max(0, human.config(self.task_id)["max_queries"] - len(records))
                context["remaining_budget"]["human_query_counts"] = {
                    purpose: sum(row["payload"]["purpose"] == purpose for row in records)
                    for purpose in ("clarification", "confirmation")
                }
            from agent.revisable.recall import human_evidence_record
            answers = [{"source": source_id("human_input", row),
                        **human_evidence_record(row)["payload"]}
                for row in self.records("human_input") if row["payload"]["status"] in {"resolved", "consumed"}]
            if answers:
                context["user_input"] = answers
        retained = self.retained_notes()
        supplied = {item["source"] for item in retained["items"]}
        # The retained body owns the read/update handles; avoid a second preview.
        context["notes"] = [{"title": note["title"], "note_key": note["note_key"],
                             "body_in_retained_notes": True}
                            if note["source"] in supplied else note for note in context["notes"]]
        compactions = self.records("compaction")
        if compactions and runtime.summary:
            context["summary_source"] = source_id("compaction", compactions[-1])
        if retained["items"] or retained["omitted_count"] or "retained_notes" in runtime.delivered_context:
            # Send an explicit empty packet after clearing the last retained note.
            context["retained_notes"] = retained
        if role != "executor":
            context["tool_measurements"] = self.measurements()
            context["evidence_policy"] = "Measurements establish only their recorded source/target/property. Notes, summaries and plans are model interpretations, not independent verification. Historical indices never ground current actions."
            context["handoff"] = runtime.handoff
            context["operation_summary"] = self.operation_summary(state)
            context["note_contents"] = self.recent_notes()
            context["stage_directory"] = page(
                stage_directory(self), "stages", limit=3, character_budget=2400
            )
        return context

    def operation_summary(self, state: AgentState, character_budget: int = 12000) -> dict:
        """Project a chronological event tail without interpreting or merging events."""

        def compact(value):
            if isinstance(value, dict):
                return {key: compact(item) for key, item in value.items() if item is not None}
            if isinstance(value, list):
                return [compact(item) for item in value]
            return value

        retained = self.retained_notes()
        earlier_summary = project_summary(state.revisable.summary, retained)
        summary_included = len(earlier_summary) <= character_budget
        if summary_included:
            character_budget -= len(earlier_summary)
        records = sorted(self.records("event"), key=lambda row: row["payload"]["step"])
        events = []
        for row in reversed(records):
            event = compact(row["payload"])
            event["source"] = source_id("event", row)
            size = len(json.dumps(event, ensure_ascii=False))
            if size > character_budget:
                break
            events.append(event)
            character_budget -= size
        return {
            "earlier_executor_summary": self.project_summary(state.revisable.summary, retained) if summary_included else None,
            "earlier_summary_omitted": not summary_included,
            "events": list(reversed(events)),
            "omitted_event_count": len(records) - len(events),
        }

    def recent_notes(self, character_budget: int = 12000) -> list[dict]:
        """Include whole recent notes; the directory exposes every omitted note."""
        notes = []
        for row in reversed(self.records("note")):
            note = {"note_key": row["key"], "version": row["version"], "source": source_id("note", row), **row["payload"]}
            size = len(json.dumps(note, ensure_ascii=False))
            if size <= character_budget:
                notes.append(note)
                character_budget -= size
        return notes

    def execution_context(self, state: AgentState, observation_id: str) -> dict:
        """Append changes without rewriting cached dialogue between compactions."""
        current = self.context(state, observation_id)
        current.pop("original_instruction")
        previous = state.revisable.delivered_context
        update = {
            key: value
            for key, value in current.items()
            if key not in previous or previous[key] != value
        }
        if previous.get("plan_revision") != current["plan_revision"]:
            update["latest_plan"] = current["latest_plan"]
        for key in ("stage_id", "current_observation_id", "current_step"):
            update[key] = current[key]
        state.revisable.delivered_context = current
        return {"runtime_update": update}

    def save_dialogue(self, messages: list[dict], state: AgentState, *, step_seq=None) -> None:
        ref = self.artifacts.save_json("dialogue", messages)
        block_id = uuid.uuid4().hex
        self.put("dialogue", block_id, {"step": state.step_number if step_seq is None else step_seq, "ref": ref})
        state.revisable.dialogue_refs.append(block_id)

    def read_dialogue(self, refs: list[str]) -> list[dict]:
        return [
            message
            for block in refs
            for message in json.loads(
                self.artifacts.read_text(self.get("dialogue", block)["payload"]["ref"])
            )
        ]

    def split_dialogue(self, refs: list[str]) -> tuple[list[str], list[str]]:
        """Retain every block of the two newest execution steps, including receipts."""
        steps = [self.get("dialogue", ref)["payload"]["step"] for ref in refs]
        retained_steps = set(sorted(set(steps))[-2:])
        boundary = next((index for index, step in enumerate(steps) if step in retained_steps), 0)
        return refs[:boundary], refs[boundary:]
