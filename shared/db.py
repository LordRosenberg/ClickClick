"""SQLite persistence for tasks, loop state, steps, and traces."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from shared.schemas import (
    AgentState,
    LogLevel,
    TaskRecord,
    TaskStatus,
    TraceEvent,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS local_preferences (
  key TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  instruction TEXT NOT NULL,
  status TEXT NOT NULL,
  current_node_id TEXT,
  failure_reason TEXT,
  state_json TEXT,
  device_serial TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_records (
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  record_key TEXT NOT NULL,
  version INTEGER NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (task_id, kind, record_key, version)
);

CREATE TABLE IF NOT EXISTS steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  node_id TEXT,
  seq INTEGER NOT NULL,
  payload_json TEXT NOT NULL,
  UNIQUE (task_id, node_id, seq)
);

CREATE TABLE IF NOT EXISTS traces (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  node_id TEXT,
  step_seq INTEGER,
  kind TEXT NOT NULL,
  level TEXT NOT NULL,
  message TEXT NOT NULL,
  payload_ref TEXT,
  payload_json TEXT,
  ts REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_traces_task_level ON traces(task_id, level);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_device_serial ON tasks(device_serial);
CREATE INDEX IF NOT EXISTS idx_agent_records_kind_key ON agent_records(kind, record_key);

CREATE TABLE IF NOT EXISTS task_submissions (
  request_key TEXT PRIMARY KEY,
  request_hash TEXT NOT NULL,
  task_ids_json TEXT NOT NULL
);
"""


class Database:
    """Thin SQLite wrapper used by Control API and Agent persistence."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path
        self.read_only = read_only
        if read_only:
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._transaction_depth = 0
        self.artifacts = None
        self._after_commit = []
        self._after_rollback = []
        self._conn.create_function("clickclick_schema_writer",0,lambda:1)
        if not read_only:
            # Task startup writes many records before the first model await.
            # Reusing a WAL avoids rollback-journal file creation/deletion on
            # every commit, which can stall the shared API/MCP event loop on
            # Windows. Keep FULL durability for task state and checkpoints.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self.migrate()

    def migrate(self) -> None:
        """Incremental migration, refusing writes from an older runtime."""
        from shared.recovery_store import SCHEMA_VERSION, RecoveryConflict, migrate_recovery
        if self._conn.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
            raise RecoveryConflict("database schema is newer; refusing incompatible writes")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()
        migrate_recovery(self)

    def _commit(self) -> None:
        if self._transaction_depth == 0:
            self._conn.commit()
            self._run_after_commit()

    def after_commit(self,callback):
        self._after_commit.append(callback)

    def after_rollback(self,callback):
        self._after_rollback.append(callback)

    def _references_committed(self,payload):
        if self.artifacts is not None:
            from shared.recovery_store import RecoveryStore
            refs=RecoveryStore(self,self.artifacts)._file_refs(payload)
            if refs:
                self.after_commit(lambda:self.artifacts.release_pins(refs))
                # Rollback does not prove another unpublished same-content
                # writer is finished. Retain pins until process reconciliation.

    def _run_after_commit(self):
        callbacks,self._after_commit = self._after_commit,[]
        self._after_rollback.clear()
        for callback in callbacks:
            try:
                callback()
            except (OSError,RuntimeError):
                pass  # Reference publication is committed; stale pins may be reconciled later.

    @contextmanager
    def transaction(self):
        """Commit related task/trace writes together on this connection."""
        outermost = self._transaction_depth == 0
        if outermost:
            self._conn.execute("BEGIN IMMEDIATE")
        self._transaction_depth += 1
        try:
            yield
        except BaseException:
            self._transaction_depth -= 1
            if outermost:
                self._conn.rollback()
                self._after_commit.clear()
                callbacks,self._after_rollback=self._after_rollback,[]
                for callback in callbacks:
                    try:
                        callback()
                    except (OSError,RuntimeError):
                        pass
            raise
        else:
            self._transaction_depth -= 1
            if outermost:
                self._conn.commit()
                self._run_after_commit()

    def close(self) -> None:
        """Close the underlying connection."""
        self._conn.close()

    def create_task(
        self,
        instruction: str,
        state: AgentState | None = None,
        *,
        device_serial: str | None = None,
    ) -> TaskRecord:
        """Insert a new queued task with an initial AgentState (plan empty by default)."""
        now = time.time()
        task_id = str(uuid.uuid4())
        agent_state = state or AgentState(instruction=instruction)
        state_json = agent_state.model_dump_json()
        self._conn.execute(
            """
            INSERT INTO tasks(id, instruction, status, current_node_id, failure_reason,
                              state_json, created_at, updated_at, device_serial)
            VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?)
            """,
            (
                task_id,
                instruction,
                TaskStatus.QUEUED.value,
                state_json,
                now,
                now,
                device_serial,
            ),
        )
        self._commit()
        return self.get_task(task_id)  # type: ignore[return-value]

    def _row_to_task(self, row: sqlite3.Row, *, include_state: bool = True) -> TaskRecord:
        state: AgentState | None = None
        if row["state_json"]:
            try:
                raw = json.loads(row["state_json"])
                # Earlier plan-driven checkpoints also serialized unused fields
                # from the removed runtime. Project their existing plan state;
                # this does not reconstruct or execute a legacy contract task.
                if "revisable" in raw:
                    raw = {key: value for key, value in raw.items()
                           if key in AgentState.model_fields}
                if not include_state:
                    raw = {key: raw[key] for key in (
                        "instruction", "revisable", "current_subgoal", "step_number",
                        "skill_learn", "generate_test_script",
                    ) if key in raw}
                state = AgentState.model_validate(raw)
            except Exception:  # noqa: BLE001
                state = None
        plan = [state.revisable.stage.goal] if state and state.revisable.stage else []
        if state and state.current_subgoal and (
            not plan or plan[0] != state.current_subgoal
        ):
            plan.insert(0, state.current_subgoal)
        current_subgoal = state.current_subgoal if state else ""
        step_number = state.step_number if state else 0
        device_serial = row["device_serial"]
        skill_learn = False
        if state is not None:
            skill_learn = bool(getattr(state, "skill_learn", False))
        return TaskRecord(
            id=row["id"],
            instruction=row["instruction"],
            status=TaskStatus(row["status"]),
            current_node_id=row["current_node_id"] or current_subgoal or None,
            failure_reason=row["failure_reason"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            plan=plan,
            current_subgoal=current_subgoal,
            step_number=step_number,
            state=state if include_state else None,
            device_serial=device_serial,
            skill_learn=skill_learn,
            generate_test_script=state.generate_test_script if state is not None else False,
            recovery=self._recovery_projection(row),
        )

    def get_task(self, task_id: str) -> TaskRecord | None:
        """Fetch a task by id."""
        row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return None
        return self._row_to_task(row)

    def _recovery_projection(self,row):
        if "recovery_protocol_version" not in row.keys() or not row["recovery_protocol_version"]:
            return {}
        from shared.recovery_store import RecoveryStore
        return RecoveryStore(self).projection(row["id"])

    def list_tasks(
        self, status: TaskStatus | None = None, *, include_state: bool = True
    ) -> list[TaskRecord]:
        """List tasks, optionally filtered by status."""
        if status:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY created_at DESC",
                (status.value,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM tasks ORDER BY created_at DESC").fetchall()
        return [self._row_to_task(r, include_state=include_state) for r in rows]

    def task_headers(self) -> list[dict]:
        """Small cross-run listing index; never read execution-state blobs."""
        return [dict(row) for row in self._conn.execute(
            "SELECT id, status, created_at FROM tasks"
        ).fetchall()]

    def task_preview_identity(self, task_id: str) -> dict | None:
        """Read preview eligibility without loading execution state or history."""
        row = self._conn.execute(
            "SELECT id, status, device_serial FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_task_summary(self, task_id: str) -> TaskRecord | None:
        """Materialize list metadata only for a selected page member."""
        row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row, include_state=False) if row else None

    def busy_serials(self) -> dict[str, str]:
        """Map device_serial → task_id for non-terminal tasks with a binding."""
        rows = self._conn.execute(
            """
            SELECT id, device_serial FROM tasks
            WHERE device_serial IS NOT NULL AND device_serial != ''
              AND status IN (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (TaskStatus.QUEUED.value, TaskStatus.RUNNING.value,
             TaskStatus.PAUSING.value, TaskStatus.PAUSED.value, TaskStatus.WAITING_FOR_INPUT.value,
             TaskStatus.RECOVERING.value,TaskStatus.WAITING_FOR_DEVICE.value,TaskStatus.RECOVERY_BLOCKED.value),
        ).fetchall()
        busy = {r["device_serial"]: r["id"] for r in rows}
        if not self.read_only:
            for row in self._conn.execute("SELECT device_key,task_id FROM device_runtime WHERE task_id IS NOT NULL"):
                busy[row["device_key"]] = row["task_id"]
        return busy

    def get_submission(self, request_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT request_hash, task_ids_json FROM task_submissions WHERE request_key=?",
            (request_key,),
        ).fetchone()
        return {"request_hash": row["request_hash"],
                "task_ids": json.loads(row["task_ids_json"])} if row else None

    def save_submission(self, request_key: str, request_hash: str, task_ids: list[str]) -> None:
        self._conn.execute(
            "INSERT INTO task_submissions VALUES (?, ?, ?)",
            (request_key, request_hash, json.dumps(task_ids)),
        )
        self._commit()

    def assistant_task_page(self, *, status: TaskStatus | None, limit: int,
                            before: tuple[float, str] | None = None) -> list[TaskRecord]:
        clauses, params = [], []
        if status is not None:
            clauses.append("status=?")
            params.append(status.value)
        if before is not None:
            clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
            params.extend((before[0], before[0], before[1]))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            "SELECT * FROM tasks" + where + " ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def latest_agent_record(self, task_id: str, kind: str, *, image_only=False) -> dict | None:
        image_filter = " AND json_extract(payload_json, '$.image_ref') IS NOT NULL" if image_only else ""
        row = self._conn.execute(
            "SELECT record_key, version, payload_json FROM agent_records "
            "WHERE task_id=? AND kind=?" + image_filter + " ORDER BY rowid DESC LIMIT 1",
            (task_id, kind),
        ).fetchone()
        return self._agent_record(row) if row else None

    def update_task(
        self,
        task_id: str,
        *,
        status: TaskStatus | None = None,
        current_node_id: str | None = None,
        failure_reason: str | None = None,
        clear_failure_reason: bool = False,
        state: AgentState | None = None,
    ) -> None:
        """Update mutable task fields and/or the persisted AgentState."""
        from shared.recovery_context import check_owner
        check_owner(task_id, allow_stopped=True)
        task = self.get_task(task_id)
        if not task:
            raise KeyError(task_id)
        new_status = status or task.status
        new_node = current_node_id if current_node_id is not None else task.current_node_id
        new_fail = None if clear_failure_reason else (failure_reason if failure_reason is not None else task.failure_reason)
        if state is not None:
            state_json = state.model_dump_json()
            new_node = state.current_subgoal or None
        else:
            state_json = task.state.model_dump_json() if task.state else None
        self._conn.execute(
            """
            UPDATE tasks SET status=?, current_node_id=?, failure_reason=?, state_json=?, updated_at=?,state_version=state_version+?
            WHERE id=?
            """,
            (new_status.value, new_node, new_fail, state_json, time.time(), int(state is not None), task_id),
        )
        self._commit()

    def add_step(self, task_id: str, node_id: str | None, seq: int, payload: dict[str, Any]) -> None:
        """Persist a step report payload (node_id now carries the current_subgoal)."""
        self._conn.execute(
            """
            INSERT OR REPLACE INTO steps(task_id, node_id, seq, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (task_id, node_id, seq, json.dumps(payload)),
        )
        self._commit()

    def add_step_and_update_state(
        self,
        task_id: str,
        node_id: str | None,
        seq: int,
        payload: dict[str, Any],
        state: AgentState,
    ) -> None:
        """Atomically persist one completed step and its routed agent state."""
        from shared.recovery_context import check_owner
        from shared.recovery_store import RecoveryStore
        check_owner(task_id, allow_stopped=True)
        recovery = RecoveryStore(self, self.artifacts)
        enabled = recovery.metadata(task_id)["recovery_protocol_version"] == 1
        with self.transaction():
            if enabled:
                inserted = self._conn.execute(
                    "INSERT OR IGNORE INTO agent_records VALUES (?,?,?,?,?)",
                    (task_id, "step_commit", str(seq), 1, json.dumps({"seq": seq})),
                )
                if not inserted.rowcount:
                    return
            cursor = self._conn.execute(
                """
                UPDATE tasks SET current_node_id=?, state_json=?, updated_at=?,state_version=state_version+1,last_committed_seq=?
                WHERE id=?
                """,
                (
                    state.current_subgoal or None,
                    state.model_dump_json(),
                    time.time(),
                    seq,
                    task_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(task_id)
            self._conn.execute(
                """
                INSERT OR REPLACE INTO steps(task_id, node_id, seq, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (task_id, node_id, seq, json.dumps(payload)),
            )
            if enabled:
                recovery.settle(task_id, seq)
                recovery.publish_manifest(task_id, state=state)

    def list_steps(self, task_id: str) -> list[dict[str, Any]]:
        """Return ordered steps for replay."""
        rows = self._conn.execute(
            "SELECT node_id, seq, payload_json FROM steps WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = json.loads(r["payload_json"])
            item["node_id"] = r["node_id"]
            item["seq"] = r["seq"]
            out.append(item)
        return out

    def add_trace(self, event: TraceEvent) -> None:
        self._references_committed({"ref":event.payload_ref,"payload":event.payload})
        """Append a trace event."""
        self._conn.execute(
            """
            INSERT INTO traces(task_id, node_id, step_seq, kind, level, message, payload_ref, payload_json, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.task_id,
                event.node_id,
                event.step_seq,
                event.kind,
                event.level.value,
                event.message,
                event.payload_ref,
                json.dumps(event.payload),
                event.ts or time.time(),
            ),
        )
        self._commit()

    def list_traces(
        self, task_id: str, level: LogLevel | None = None
    ) -> list[TraceEvent]:
        """List traces for a task, optionally filtered by minimum/exact level."""
        if level:
            rows = self._conn.execute(
                "SELECT * FROM traces WHERE task_id=? AND level=? ORDER BY id ASC",
                (task_id, level.value),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM traces WHERE task_id=? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_trace(row) for row in rows]

    def list_trace_page(
        self, task_id: str, *, after_id: int, limit: int, kinds: tuple[str, ...],
    ) -> list[tuple[int, TraceEvent]]:
        kinds_sql = ", ".join("?" for _ in kinds)
        rows = self._conn.execute(
            f"SELECT * FROM traces WHERE task_id=? AND id>? AND kind IN ({kinds_sql}) "
            "ORDER BY id ASC LIMIT ?",
            (task_id, after_id, *kinds, limit),
        ).fetchall()
        return [(row["id"], self._row_to_trace(row)) for row in rows]

    def latest_tool_trace(self, task_id: str, invocation_id: str, call_id: str) -> TraceEvent | None:
        row = self._conn.execute(
            "SELECT * FROM traces WHERE task_id=? "
            "AND kind IN ('agent_tool_started', 'agent_tool_finished', 'agent_tool_failed') "
            "AND json_extract(payload_json, '$.invocation_id')=? "
            "AND json_extract(payload_json, '$.call_id')=? ORDER BY id DESC LIMIT 1",
            (task_id, invocation_id, call_id),
        ).fetchone()
        return self._row_to_trace(row) if row else None

    @staticmethod
    def _row_to_trace(row: sqlite3.Row) -> TraceEvent:
        return TraceEvent(
            task_id=row["task_id"],
            node_id=row["node_id"],
            step_seq=row["step_seq"],
            kind=row["kind"],  # type: ignore[arg-type]
            level=LogLevel(row["level"]),
            message=row["message"],
            payload_ref=row["payload_ref"],
            payload=json.loads(row["payload_json"] or "{}"),
            ts=row["ts"],
        )

    def append_agent_record(self, task_id: str, kind: str, key: str, payload: dict) -> dict:
        self._references_committed(payload)
        if kind not in {"recovery_fact","recovery_event","obsolete_invocation"}:
            from shared.recovery_context import check_owner
            check_owner(task_id,allow_stopped=True)
        with self.transaction():
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM agent_records "
                "WHERE task_id=? AND kind=? AND record_key=?", (task_id, kind, key),
            ).fetchone()
            version = row[0]
            self._conn.execute(
                "INSERT INTO agent_records VALUES (?, ?, ?, ?, ?)",
                (task_id, kind, key, version, json.dumps(payload, ensure_ascii=False)),
            )
        return {"key": key, "version": version, "payload": payload}

    def get_agent_record(self, task_id: str, kind: str, key: str,
                         version: int | None = None) -> dict | None:
        rows = self._conn.execute(
            "SELECT record_key, version, payload_json FROM agent_records "
            "WHERE task_id=? AND kind=? AND record_key=? "
            "AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1",
            (task_id, kind, key, version, version),
        ).fetchone()
        return self._agent_record(rows) if rows else None

    def list_agent_records(self, task_id: str, kind: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT r.record_key, r.version, r.payload_json FROM agent_records r "
            "JOIN (SELECT record_key, MAX(version) AS version FROM agent_records "
            "WHERE task_id=? AND kind=? GROUP BY record_key) latest "
            "ON r.record_key=latest.record_key AND r.version=latest.version "
            "WHERE r.task_id=? AND r.kind=? ORDER BY r.rowid",
            (task_id, kind, task_id, kind),
        ).fetchall()
        return [self._agent_record(row) for row in rows]

    def find_agent_records(self, kind: str, keys: list[str]) -> list[dict]:
        """Read the latest record per task for a bounded set of exact keys."""
        if not keys:
            return []
        placeholders = ",".join("?" for _ in keys)
        rows = self._conn.execute(
            "SELECT r.task_id, r.record_key, r.version, r.payload_json "
            "FROM agent_records r WHERE r.kind=? "
            f"AND r.record_key IN ({placeholders}) AND NOT EXISTS ("
            "SELECT 1 FROM agent_records newer WHERE newer.task_id=r.task_id "
            "AND newer.kind=r.kind AND newer.record_key=r.record_key AND newer.version>r.version) "
            "ORDER BY r.rowid",
            (kind, *keys),
        ).fetchall()
        return [{"task_id": row[0], "key": row[1], "version": row[2], "payload": json.loads(row[3])}
                for row in rows]

    @staticmethod
    def _agent_record(row) -> dict:
        return {"key": row[0], "version": row[1], "payload": json.loads(row[2])}

    def get_local_preference(self, key: str) -> dict | None:
        row = self._conn.execute(
            "SELECT payload_json FROM local_preferences WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def local_preference_keys(self, prefix: str) -> list[str]:
        return [row[0] for row in self._conn.execute(
            "SELECT key FROM local_preferences WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        ).fetchall()]

    def set_local_preference(self, key: str, value: dict) -> None:
        self._conn.execute(
            "INSERT INTO local_preferences VALUES (?, ?) ON CONFLICT(key) "
            "DO UPDATE SET payload_json=excluded.payload_json",
            (key, json.dumps(value, ensure_ascii=False)),
        )
        self._commit()
