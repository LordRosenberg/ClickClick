"""Native Windows and macOS task workspaces and durable command receipts."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from uuid import uuid4

import psutil

from agent.revisable.desktop_tools import DesktopOperation
from agent.tool_registry import AgentToolResult, ToolStatus
from desktop.files import private_write, read_json, write_json
from driver.desktop_command import DesktopShell
from driver.desktop_files import OUTPUT_BYTES, run_file_action, scoped_path
from driver.execution_journal import ensure_input_job
from shared.file_lock import FileLock
from shared.recovery_context import check_owner


_FILE_TOOLS = {"desktop_list_files", "desktop_search_files", "desktop_read_file",
               "desktop_write_file", "desktop_edit_file"}
_READ_ONLY = {"desktop_list_files", "desktop_search_files", "desktop_read_file",
              "desktop_process_output", "desktop_operation_result"}
_PROCESS_TERMINAL = {"exited", "failed", "cancelled"}
_OPERATION_ID = re.compile(r"[0-9a-f]{32}")
_SOURCE_ROOT = Path(__file__).resolve().parents[1]


def _directory_identity(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("The desktop workspace directory was replaced")
    return [info.st_dev, info.st_ino]


def _read_output(path, offset):
    if not path.is_file():
        return "", offset, False
    with path.open("rb") as stream:
        stream.seek(offset)
        data = stream.read(OUTPUT_BYTES + 1)
    end = min(OUTPUT_BYTES, len(data))
    while end < len(data) and end > 0 and data[end] & 0xC0 == 0x80:
        end -= 1
    return data[:end].decode("utf-8", errors="replace"), offset + end, len(data) > end


class NativeDesktopWorkspace:
    supports_task_recovery = True
    native_workspace = True
    _command_scope = (
        "Structured file tools use the configured task directories. Commands run under the authorized local "
        "desktop account. In interactive mode, choose a program that reads stdin and include line endings as needed; "
        "terminal input is queued. On macOS an interactive terminal combines stdout and stderr."
    )

    def __init__(self, directory: Path, platform: str, roots=(), *, visible_terminal_observable=False):
        self.visible_terminal_observable = visible_terminal_observable
        self.model_scope = self._command_scope + (
            " Visible terminal mode opens a window on the authorized desktop."
            if visible_terminal_observable else
            " Visible terminal mode opens a separate OS window. GUI observations and input require the "
            "task-bound application window to be foreground."
        )
        executable = (str(Path(os.environ.get("SystemRoot", r"C:\Windows"))
                          / "System32/WindowsPowerShell/v1.0/powershell.exe")
                      if platform == "windows" else "/bin/zsh")
        self.command = DesktopShell(platform, executable)
        self.platform = platform
        self.device_id = f"desktop:{platform}"
        self.shell = "PowerShell" if platform == "windows" else "zsh"
        self.boot = int(psutil.boot_time())
        self.directory = directory.resolve()
        self.roots = tuple(Path(root).expanduser().resolve(strict=True) for root in roots)
        if any(not root.is_dir() for root in self.roots):
            raise ValueError("Desktop execution roots must be existing local directories")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(self.directory / "instance.lock", timeout=2):
            saved = read_json(self.directory / "instance.json")
            identity = {"root": _directory_identity(self.directory), "platform": platform, "boot": self.boot}
            if any(saved.get(key) != value for key, value in identity.items()):
                saved = {**identity, "instance": uuid4().hex}
                write_json(self.directory / "instance.json", saved)
        self.instance_id = saved["instance"]

    def _task(self, task_id):
        return self.directory / sha256(task_id.encode()).hexdigest()

    def _workspace(self, task_id, *, create=False, allow_cleaned=False):
        folder = self._task(task_id)
        work = folder / "work"
        if create and not folder.exists():
            folder.mkdir(mode=0o700)
            work.mkdir(mode=0o700)
            (work / "tmp").mkdir(mode=0o700)
            (folder / "operations").mkdir(mode=0o700)
            write_json(folder / "owner.json", {"task": task_id, "instance": self.instance_id,
                       "folder": _directory_identity(folder), "work": _directory_identity(work)})
        saved = read_json(folder / "owner.json")
        if (saved.get("task") != task_id or saved.get("instance") != self.instance_id
                or saved.get("folder") != _directory_identity(folder)):
            raise ValueError("The original desktop workspace is unavailable")
        cleaned = allow_cleaned and (folder / "cleaned").is_file() and not work.exists()
        if not cleaned and saved.get("work") != _directory_identity(work):
            raise ValueError("The original desktop workspace is unavailable")
        return folder, work

    def _scoped(self, value, work):
        found = scoped_path(value, work, (*self.roots, work))
        if found == self.directory or found.is_relative_to(self.directory):
            if not found.is_relative_to(work):
                raise ValueError("The desktop runtime directories are private")
        elif self.directory.is_relative_to(found):
            raise ValueError("Choose a directory that does not contain desktop runtime data")
        return found

    def _lock(self, task_id):
        lock = self.directory / (self._task(task_id).name + ".lock")
        return FileLock(lock, timeout=5)

    def _binding(self, operation):
        if operation.instance_id != self.instance_id or not _OPERATION_ID.fullmatch(operation.operation_id):
            raise ValueError("The desktop execution identity is invalid or expired")
        check_owner(operation.task_id)

    async def prepare(self, operation: DesktopOperation):
        return await asyncio.to_thread(self._prepare, operation)

    def _prepare(self, operation):
        with self._lock(operation.task_id):
            self._binding(operation)
            folder, work = self._workspace(operation.task_id, create=True)
            if (folder / "closed").exists():
                raise ValueError("This desktop workspace is closed")
            arguments = dict(operation.arguments)
            field = "path" if operation.name in _FILE_TOOLS else "cwd" if operation.name == "desktop_start_process" else None
            if field:
                arguments[field] = str(self._scoped(arguments[field], work))
            return replace(operation, arguments=arguments)

    async def execute(self, operation: DesktopOperation):
        return await asyncio.to_thread(self._execute, operation)

    def _operation_dir(self, folder, operation_id):
        if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
            raise ValueError("Invalid desktop operation handle")
        return folder / "operations" / operation_id

    def _execute(self, operation):
        started = False
        try:
            with self._lock(operation.task_id):
                self._binding(operation)
                folder, work = self._workspace(operation.task_id)
                if (folder / "closed").exists():
                    raise ValueError("This desktop workspace is closed")
                name, arguments = operation.name, operation.arguments
                if name in _READ_ONLY:
                    return self._dispatch(folder, work, operation)
                record = self._operation_dir(folder, operation.operation_id)
                signature = sha256(json.dumps([name, arguments], sort_keys=True).encode()).hexdigest()
                if record.exists():
                    prior = read_json(record / "receipt.json")
                    if prior.get("signature") != signature:
                        return AgentToolResult(status=ToolStatus.INVALID_ARGUMENTS, error="desktop_operation_conflict")
                    return AgentToolResult.model_validate(self._receipt(record))
                record.mkdir(mode=0o700)
                write_json(record / "receipt.json", {"signature": signature, "status": "started"})
                check_owner(operation.task_id)
                started = True
                try:
                    result = self._dispatch(folder, work, operation)
                except (OSError, RuntimeError, ValueError) as error:
                    result = self._error(error)
                write_json(record / "receipt.json", {"signature": signature, "status": "recorded",
                           "result": result.model_dump(mode="json")})
                return result
        except (OSError, RuntimeError, ValueError) as error:
            if started:
                return AgentToolResult(status=ToolStatus.UNAVAILABLE, error="desktop_receipt_unavailable",
                                       data={"execution_result": "unknown"}, summary=str(error))
            return self._error(error)

    @staticmethod
    def _error(error):
        return AgentToolResult(status=ToolStatus.PRECONDITION_NOT_MET,
                               error="desktop_execution_error", summary=str(error))

    def _receipt(self, record):
        receipt = read_json(record / "receipt.json")
        if receipt.get("result"):
            return receipt["result"]
        process = read_json(record / "process.json")
        if process.get("status") in {"running", "exited", "cancelled"}:
            return AgentToolResult(data={"process_id": record.name, **self._process_output(record, {})}).model_dump()
        return AgentToolResult(status=ToolStatus.UNAVAILABLE, data={"execution_result": "unknown"}).model_dump()

    def _dispatch(self, folder, work, operation):
        name, args = operation.name, operation.arguments
        if name in _FILE_TOOLS:
            self._scoped(args["path"], work)
            return AgentToolResult(data=run_file_action(name, args, work, (*self.roots, work)))
        if name == "desktop_operation_result":
            record = self._operation_dir(folder, args["operation_id"])
            receipt = self._receipt(record)
            return AgentToolResult(data={"operation_id": args["operation_id"], "operation": {"result": receipt}})
        if name == "desktop_start_process":
            record = self._operation_dir(folder, operation.operation_id)
            return self._launch(record, work, args)
        record = self._operation_dir(folder, args.get("process_id"))
        launch = read_json(record / "launch.json")
        if not launch:
            raise ValueError("The process does not belong to this task")
        if name == "desktop_process_output":
            return AgentToolResult(data=self._process_output(record, args))
        if name == "desktop_cancel_process":
            (record / "cancel").touch()
            return AgentToolResult(data={"process_id": record.name, "cancellation_requested": True})
        if name == "desktop_terminal_input" and launch["terminal"] != "none":
            state = read_json(record / "process.json")
            if state.get("status") not in {"starting", "running"}:
                raise ValueError("The desktop terminal is not running")
            write_json(record / "input" / f"{time.time_ns():022}-{operation.operation_id}.json",
                       {"text": args["text"]})
            return AgentToolResult(data={"process_id": record.name, "input_queued": True})
        raise ValueError("This process has no interactive input")

    def _launch(self, record, work, args):
        cwd = self._scoped(args["cwd"], work)
        if not cwd.is_dir():
            raise ValueError("The process working directory does not exist")
        terminal = args["terminal"]
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "HOME", "USER", "LOGNAME", "USERPROFILE", "SYSTEMROOT", "WINDIR",
                                  "COMSPEC", "PATHEXT", "LANG", "LC_ALL", "DISPLAY", "SYSTEMDRIVE",
                                  "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMDATA"}}
        env.update({key: str(work / "tmp") for key in ("TEMP", "TMP", "TMPDIR")})
        env["PYTHONIOENCODING"] = "utf-8"
        if terminal != "none":
            env["TERM"] = "xterm-256color"
        (record / "input").mkdir(mode=0o700)
        command = args["command"]
        if self.platform == "windows" and isinstance(command, str):
            command = "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); " + command
        argv = self.command.argv(command, interactive=terminal != "none")
        write_json(record / "launch.json", {"argv": argv, "cwd": str(cwd),
                   "environment": env, "terminal": terminal, "created_at": time.time()})
        worker = [sys.executable, "-m", "driver.desktop_worker", str(record)]
        mac_terminal = terminal == "visible" and self.platform == "macos"
        if mac_terminal:
            launch = record / "launch.command"
            private_write(launch, "#!/bin/sh\ncd " + shlex.quote(str(_SOURCE_ROOT)) + "\nexec " + shlex.join(worker) + "\n")
            launch.chmod(0o700)
            worker = ["/usr/bin/open", "-a", "Terminal", str(launch)]
        options = {"start_new_session": True} if os.name == "posix" else {}
        if os.name == "nt":
            ensure_input_job(allow_breakaway=True)
            flags = subprocess.CREATE_NEW_CONSOLE if terminal == "visible" else subprocess.CREATE_NO_WINDOW
            options["creationflags"] = flags | subprocess.CREATE_BREAKAWAY_FROM_JOB
        with (record / "supervisor.log").open("ab") as log:
            process = subprocess.Popen(worker, cwd=_SOURCE_ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **options)
            if not mac_terminal:
                try:
                    started_at = psutil.Process(process.pid).create_time()
                except psutil.NoSuchProcess:
                    pass
                else:
                    write_json(record / "supervisor.json", {"pid": process.pid, "started_at": started_at})
        return AgentToolResult(data={"process_id": record.name, **self._process_output(record, {})})

    def _process_output(self, record, args):
        state = read_json(record / "process.json")
        status = state.get("status", "starting")
        if not state:
            launched = read_json(record / "supervisor.json")
            created_at = (read_json(record / "launch.json").get("created_at") or time.time())
            if (launched and not self._supervisor_alive(launched)) or time.time() - created_at > 15:
                status = "unknown"
        if status in {"running", "starting"} and state.get("pid") and not self._supervisor_alive(state):
            status = "unknown"
        payload = {"status": status, "exit_code": state.get("exit_code")}
        for key in ("stdout", "stderr"):
            value, offset, more = _read_output(record / key, args.get(key + "_offset", 0))
            payload.update({key: value, key + "_offset": offset, key + "_more": more})
        return payload

    @staticmethod
    def _supervisor_alive(state):
        try:
            process = psutil.Process(state["pid"])
            return (process.create_time() == state["started_at"] and process.is_running()
                    and process.status() != psutil.STATUS_ZOMBIE)
        except (KeyError, psutil.NoSuchProcess, psutil.ZombieProcess):
            return False

    async def validate_resume(self, task_id):
        def validate():
            with self._lock(task_id):
                if self._task(task_id).exists():
                    self._workspace(task_id)
        await asyncio.to_thread(validate)

    async def get_operation(self, task_id, operation_id):
        def read():
            with self._lock(task_id):
                folder, _ = self._workspace(task_id, allow_cleaned=True)
                result = self._receipt(self._operation_dir(folder, operation_id))
                if result.get("data", {}).get("execution_result") == "unknown":
                    result = None
                return {"result": result, "generation": self.instance_id}
        return await asyncio.to_thread(read)

    async def finish(self, task_id):
        await asyncio.to_thread(self._finish, task_id)

    def _finish(self, task_id):
        with self._lock(task_id):
            folder = self._task(task_id)
            if not folder.exists() or (folder / "cleaned").exists():
                return
            folder, work = self._workspace(task_id)
            (folder / "closed").touch()
            records = list((folder / "operations").glob("*/launch.json"))
            for launch in records:
                (launch.parent / "cancel").touch()
            for launch in records:
                state = read_json(launch.parent / "process.json")
                if state.get("status") not in _PROCESS_TERMINAL or self._supervisor_alive(state):
                    with FileLock(launch.parent / "worker.lock", timeout=5):
                        state = read_json(launch.parent / "process.json")
                        if state and state.get("status") not in _PROCESS_TERMINAL:
                            raise ValueError("A desktop process has an unconfirmed exit")
                if os.name == "nt" and self._supervisor_alive(state):
                    try:
                        psutil.Process(state["pid"]).wait(timeout=2)
                    except psutil.NoSuchProcess:
                        pass
                    except psutil.TimeoutExpired as exc:
                        raise ValueError("The desktop process supervisor is still running") from exc
            self._workspace(task_id)
            shutil.rmtree(work)
            (folder / "cleaned").touch()
