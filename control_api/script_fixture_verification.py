"""Connect consented recording jobs to the isolated replay verifier."""

import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from control_api.skill_loop_jobs import fixture_config, run_fixture_worker


def replay_activity(db, task, attempt, report):
    """Read a replay receipt and its frames from the database that owns them."""
    from agent.tool_registry import redact_value

    def frame(observation_id):
        row = db.get_agent_record(task.id, "observation", observation_id) if observation_id else None
        return row["payload"].get("image_ref") if row else None

    actions = [{
        "seq": row["seq"], "script_step_id": row.get("script_step_id"),
        "origin": row.get("origin"),
        "action": row.get("submitted_action") or row.get("action"), "result": row.get("action_result"),
        "before_ref": frame(row.get("observation_id")),
        "after_ref": frame(row.get("after_observation_id")),
    } for row in db.list_steps(task.id)]
    receipt = report.get("receipt") or {}
    return {
        "attempt": attempt, "task_id": task.id, "status": report.get("status", task.status.value),
        "reason": report.get("reason") or task.failure_reason,
        "steps": [redact_value(action) for action in actions],
        "checks": [redact_value({
            **check, "before_ref": frame(check.get("before_observation_id")),
            "after_ref": frame(check.get("after_observation_id")),
        }) for check in (receipt.get("steps") or []) if isinstance(check, dict)],
        "final_asserted": receipt.get("final_asserted"),
    }


class ScriptFixtureVerification:
    def __init__(self, settings, pool, fixture_slot):
        self.settings = settings
        self.pool = pool
        self.fixture_slot = fixture_slot
        self.root = settings.data_dir.resolve() / "recorded-script-verification"
        self.registry = settings.data_dir.resolve() / "scripts"

    def activity(self, task_id, generation, *, manual_replay=False):
        """Project recording and replay evidence owned by this source task."""
        from shared.db import Database
        from agent.tool_registry import redact_value

        def read_json(path):
            try:
                value = json.loads(path.read_bytes())
                return value if isinstance(value, dict) else {}
            except (OSError, ValueError):
                return {}

        generation = generation or {}
        marker = read_json(self._marker(task_id))
        run_id = generation.get("verification_id") or (
            marker.get("run_id") if generation.get("status") == "verifying" else None
        )
        script = {}
        provenance = {}
        review = generation.get("review") if generation.get("reason") == "script_reviewer_rejected" else {}
        bundle_ref = generation.get("bundle_ref")
        if bundle_ref:
            from shared.artifacts import ArtifactStore
            try:
                with ZipFile(ArtifactStore(self.settings.artifacts_dir, create=False).resolve(bundle_ref)) as archive:
                    document = json.loads(archive.read("script.json"))
                    candidate = document.get("candidate", document)
                    script = candidate.get("script", candidate)
                    provenance = candidate.get("provenance") or {}
                    review = candidate.get("review") or {}
            except (OSError, ValueError, KeyError, AttributeError, BadZipFile):
                pass
        events = provenance.get("events", []) if provenance.get("task_id") == task_id else []
        steps = self._recorded_steps(task_id, script.get("steps", []), events)
        result = {"steps": [redact_value(step) for step in steps], "runs": []}
        if (manual_replay and generation.get("status") == "draft" and generation.get("script_hash")
                and script.get("steps") and script.get("platform", "android") == "android"):
            result["manual_replay"] = {"script_hash": generation["script_hash"],
                                       "parameters": script.get("parameters") or {}}
        if isinstance(review, dict) and isinstance(review.get("reason"), str):
            result["review"] = redact_value({key: review.get(key) for key in ("decision", "reason")}, max_string=1500)
        if not isinstance(run_id, str) or len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
            return result
        run = (self.root / run_id / "verification").resolve()
        if run.parent.parent != self.root or not run.is_dir():
            return result
        for attempt, prefix in enumerate(("first", "second"), 1):
            report = read_json(run / f"{prefix}.json")
            path = (run / f"{prefix}-runtime" / "clickclick.db").resolve()
            if not path.is_relative_to(run) or not path.is_file():
                continue
            try:
                db = Database(path, read_only=True)
            except sqlite3.Error:
                continue
            try:
                replay_id = report.get("task_id")
                if replay_id is None:
                    headers = db.task_headers()
                    replay_id = headers[0]["id"] if len(headers) == 1 else None
                task = db.get_task(replay_id) if replay_id else None
                if task is None or db.get_agent_record(task.id, "gui_script_run", "binding") is None:
                    continue

                result["runs"].append(replay_activity(db, task, attempt, report))
            except sqlite3.Error:
                # The verifier may have created the file but not its schema yet.
                continue
            finally:
                db.close()
        return result

    def _recorded_steps(self, task_id, script_steps, events):
        from shared.db import Database

        steps = [{key: step.get(key) for key in ("id", "before", "action", "after")}
                 for step in script_steps if isinstance(step, dict)]
        if not isinstance(events, list) or not events:
            return steps

        ids = [step["id"] for step in steps if isinstance(step["id"], str)]
        focus_ids = {step_id.removesuffix("-focus") for step_id in ids if step_id.endswith("-focus")}
        event_ids = [f"step-{index}" for index in range(1, len(events) + 1)]
        expanded_ids = [step_id for event_id in event_ids
                        for step_id in ((f"{event_id}-focus", event_id) if event_id in focus_ids else (event_id,))]
        if len(steps) > len(events) and ids == expanded_ids:
            # Focus and its following input share a source action with no intermediate frame.
            bindings = [binding for event_id, event in zip(event_ids, events)
                        for binding in ((event, event) if event_id in focus_ids else (event,))]
        elif len(steps) == len(events):
            bindings = events
            focus_ids = set()
        else:
            return steps

        focus_steps = {f"{event_id}-focus" for event_id in focus_ids}
        refs = []
        for step, binding in zip(steps, bindings):
            event = binding.get("event") if isinstance(binding, dict) else None
            if not isinstance(event, str) or not (match := re.fullmatch(r"event:(\d+)@(\d+)", event)):
                continue
            step["source_step"] = int(match.group(1)) + 1
            step_id = step["id"] if isinstance(step["id"], str) else ""
            if step_id not in focus_ids and isinstance(binding.get("before"), str):
                refs.append((step, "before_ref", binding["before"]))
            if step_id not in focus_steps and isinstance(binding.get("after"), str):
                refs.append((step, "after_ref", binding["after"]))

        if refs:
            try:
                with closing(Database(self.settings.db_path, read_only=True)) as db:
                    for step, field, ref in refs:
                        if match := re.fullmatch(r"observation:([^@]+)@([1-9]\d*)", ref):
                            row = db.get_agent_record(task_id, "observation", match[1], int(match[2]))
                            if row and (image := row["payload"].get("image_ref")):
                                step[field] = image
            except sqlite3.Error:
                pass
        return steps

    def _marker(self, task_id):
        name = hashlib.sha256(task_id.encode()).hexdigest()
        return self.root / "active" / f"{name}.json"

    async def verify(self, task, archive_path):
        fixture = fixture_config(self.settings)
        if fixture is None:
            return {"verification_status": "blocked", "verification_reason": "fixture_not_configured"}

        run_id = uuid4().hex
        run = self.root / run_id
        bundle = run / "bundle"
        bundle.mkdir(parents=True, exist_ok=False)
        with ZipFile(archive_path) as archive:
            for entry in archive.infolist():
                destination = (bundle / entry.filename).resolve()
                if entry.is_dir() or not destination.is_relative_to(bundle.resolve()) or destination == bundle.resolve():
                    raise ValueError("invalid recorded script bundle member")
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("xb") as file:
                    file.write(archive.read(entry))

        from evaluation.gui_scripts import _script

        path = bundle / "script.json"
        document = json.loads(path.read_bytes())
        script = _script(document)
        if script.parameters:
            return {"verification_status": "blocked", "verification_reason": "fixture_script_parameters_unavailable"}
        if 2 * sum(step.action.type != "wait" for step in script.steps) > self.settings.learning_default_actions:
            return {"verification_status": "blocked", "verification_reason": "action_budget"}
        seconds = self.settings.learning_default_seconds
        payload = {"operation": "verify_recorded_script", "fixture": fixture.model_dump(mode="json"),
                   "settings": self.settings.model_dump(mode="json", exclude={"jev_api_key"}),
                   "script": str(path), "goal": task.instruction, "seconds": seconds,
                   "output": str(run / "verification"), "registry": str(self.registry)}
        async with self.fixture_slot:
            inventory = await asyncio.wait_for(self.pool.inventory(), timeout=10)
            if any(item.get("serial") == fixture.serial for item in inventory):
                return {"verification_status": "blocked", "verification_reason": "fixture_visible_to_ordinary_tasks"}
            from evaluation.mobileworld.long_run_health import atomic_json
            marker = self._marker(task.id)
            marker.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(marker, {"run_id": run_id})
            result = await run_fixture_worker(payload, seconds)
        if not result:
            return {"verification_status": "error", "verification_reason": "script_verification_worker_failed"}
        if result["status"] == "automatic_enrollment_deferred" and result.get("reason") == "revision_already_registered":
            candidate = document.get("candidate", document)
            if self._registered_exact(script, candidate.get("provenance") or {}):
                result = {"status": "automatically_registered"}
        return {"verification_status": result["status"], "verification_reason": result.get("reason"),
                "verification_id": run_id}

    def _registered_exact(self, script, provenance):
        from evaluation.gui_scripts import _load, _script

        path = self.registry / script.script_id / f"{script.revision}.json"
        try:
            saved = _load(path)
            return (saved.get("provenance") == provenance and saved.get("replay_required") is False
                    and _script(saved) == script)
        except (OSError, ValueError):
            return False

    def approve(self, verification_id, source_task_id, expected_script_hash=None):
        from evaluation.gui_scripts import _assets, _load, _script
        from evaluation.gui_script_release import register_script

        run = (self.root / verification_id).resolve(strict=True)
        if run.parent != self.root.resolve():
            raise ValueError("script verification escapes its data directory")
        raw = _load(run / "bundle" / "script.json")
        candidate = raw.get("candidate", raw)
        provenance = candidate.get("provenance") or {}
        if (provenance.get("task_id") != source_task_id
                or (expected_script_hash is not None and candidate.get("script_hash") != expected_script_hash)):
            raise ValueError("candidate was not recorded by this task")
        report = _load(run / "verification" / "report.json")
        script = _script(raw)
        try:
            return register_script(script, candidate, report, self.registry,
                                   asset_root=_assets(run / "bundle", candidate, None))
        except FileExistsError:
            if not self._registered_exact(script, provenance):
                raise
            return self.registry / script.script_id / f"{script.revision}.json"
