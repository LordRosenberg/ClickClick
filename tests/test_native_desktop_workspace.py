import asyncio
from dataclasses import replace
import sys
from uuid import uuid4

import pytest

from agent.desktop_risk import check_windows_desktop_risk
from agent.revisable.desktop_tools import DesktopOperation
from agent.runtime import create_orchestrator
from driver.desktop_target import desktop_host_platform
from driver.desktop_workspace import NativeDesktopWorkspace
from shared.config import Settings
from shared.db import Database
from shared.schemas import AgentState, TaskStatus


def operation(backend, name, **arguments):
    return DesktopOperation("test-task", backend.instance_id, uuid4().hex, name, arguments)


async def run(backend, name, **arguments):
    request = await backend.prepare(operation(backend, name, **arguments))
    return await backend.execute(request)


@pytest.mark.asyncio
async def test_workspace_scopes_files_and_reuses_durable_receipts(tmp_path):
    allowed = tmp_path / "Documents"
    allowed.mkdir()
    directory = tmp_path / "private"
    backend = NativeDesktopWorkspace(directory, "windows", [allowed])
    write = await backend.prepare(operation(backend, "desktop_write_file", path="note.txt", text="旧值\n"))
    assert (await backend.execute(write)).status == "succeeded"
    reconnected = NativeDesktopWorkspace(directory, "windows", [allowed])
    assert reconnected.instance_id == backend.instance_id
    assert (await reconnected.get_operation(write.task_id, write.operation_id))["result"]["status"] == "succeeded"
    assert (await reconnected.execute(write)).data["bytes_written"] == len("旧值\n".encode())
    conflict = replace(write, arguments={**write.arguments, "text": "replacement"})
    assert (await reconnected.execute(conflict)).error == "desktop_operation_conflict"
    edited = await run(reconnected, "desktop_edit_file", path="note.txt", original="旧值", text="新值")
    assert edited.status == "succeeded"
    matches = await run(reconnected, "desktop_search_files", path=".", text="新值")
    assert matches.data["matches"][0]["text"] == "新值"
    doc = allowed / "kept.txt"
    assert (await run(reconnected, "desktop_write_file", path=str(doc), text="keep")).status == "succeeded"
    with pytest.raises(ValueError, match="outside"):
        await reconnected.prepare(operation(reconnected, "desktop_read_file", path=str(tmp_path / "elsewhere"), offset=0))
    await reconnected.validate_resume(write.task_id)
    await reconnected.finish(write.task_id)
    await reconnected.finish(write.task_id)
    assert not (reconnected._task(write.task_id) / "work").exists()
    assert (await reconnected.get_operation(write.task_id, write.operation_id))["result"]["status"] == "succeeded"
    assert doc.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("platform", ("windows", "macos"))
@pytest.mark.asyncio
async def test_runtime_uses_native_execution_and_keeps_resumable_workspace(tmp_path, monkeypatch, platform):
    monkeypatch.setattr("driver.desktop_target.desktop_host_platform", lambda: platform)
    settings = Settings(_env_file=None, data_dir=tmp_path, desktop_control_enabled=True)
    db = Database(tmp_path / "tasks.sqlite")
    try:
        orchestrator = create_orchestrator(db, None, settings=settings)
        serial = f"desktop:{platform}"
        backend = orchestrator.desktop_execution_for(serial)
        assert backend.platform == platform
        assert orchestrator.desktop_execution_for("android-device") is None
        assert orchestrator.desktop_execution_for("ios:ABCD") is None
        state = AgentState(instruction="Write a note")
        state.revisable.stop_reason = "budget_exhausted"
        state.revisable.checkpoint_version = 1
        state.revisable.checkpoint_resumable = True
        task = db.create_task(state.instruction, state, device_serial=serial)
        write = DesktopOperation(task.id, backend.instance_id, uuid4().hex, "desktop_write_file",
                                 {"path": "note.txt", "text": "kept for resume"})
        assert (await backend.execute(await backend.prepare(write))).status == "succeeded"
        db.update_task(task.id, status=TaskStatus.FAILED, state=state)
        await orchestrator.finish_native_desktop_task(task.id)
        assert (backend._task(task.id) / "work" / "note.txt").is_file()
        db.update_task(task.id, status=TaskStatus.SUCCEEDED, state=state)
        await orchestrator.finish_native_desktop_task(task.id)
        assert not (backend._task(task.id) / "work").exists()
    finally:
        db.close()


@pytest.mark.skipif(desktop_host_platform() not in {"windows", "macos"}, reason="native desktop command host")
@pytest.mark.asyncio
async def test_native_shell_and_interactive_process_survive_backend_reconnect(tmp_path):
    platform = desktop_host_platform()
    directory = tmp_path / "private"
    backend = NativeDesktopWorkspace(directory, platform)
    try:
        shell_command = "Write-Output '你好'" if platform == "windows" else "printf '%s\\n' '你好'"
        start = await run(backend, "desktop_start_process", command=shell_command, cwd=".", terminal="none")
        assert start.status == "succeeded", start
        recorded = await _wait_output(backend, start.data["process_id"], expected="你好", terminal=True)
        assert recorded["exit_code"] == 0
        if platform == "windows":
            start = await run(backend, "desktop_start_process",
                              command="Write-Output 'ready'; $value = Read-Host 'number'; Write-Output ('answer ' + $value)",
                              cwd=".", terminal="interactive")
            assert start.status == "succeeded", start
            process = start.data["process_id"]
            await _wait_output(backend, process, expected="ready")
            sent = await run(backend, "desktop_terminal_input", process_id=process, text="123\r\n")
            assert sent.data["input_queued"]
            result = await _wait_output(backend, process, expected="answer 123", terminal=True)
            assert result["exit_code"] == 0
        child = [sys.executable, "-u", "-c", "value = input('ready\\n'); print('received ' + value)"]
        start = await run(backend, "desktop_start_process", command=child, cwd=".", terminal="interactive")
        assert start.status == "succeeded", start
        process = start.data["process_id"]
        await _wait_output(backend, process, expected="ready")
        reconnected = NativeDesktopWorkspace(directory, platform)
        sent = await run(reconnected, "desktop_terminal_input", process_id=process, text="世界\n")
        assert sent.data["input_queued"]
        result = await _wait_output(reconnected, process, expected="received 世界", terminal=True)
        assert result["exit_code"] == 0
        assert (await reconnected.get_operation("test-task", process))["result"]["data"]["process_id"] == process
        start = await run(reconnected, "desktop_start_process", command=[sys.executable, "-u", "-c",
                          "import time; print('waiting'); time.sleep(60)"], cwd=".", terminal="none")
        process = start.data["process_id"]
        await _wait_output(reconnected, process, expected="waiting")
        assert (await run(reconnected, "desktop_cancel_process", process_id=process)).data["cancellation_requested"]
        assert (await _wait_output(reconnected, process, expected="waiting", terminal=True))["status"] == "cancelled"
    finally:
        await backend.finish("test-task")


@pytest.mark.skipif(desktop_host_platform() not in {"windows", "macos"}, reason="native desktop command host")
@pytest.mark.asyncio
async def test_command_survives_runtime_process_exit(tmp_path):
    platform = desktop_host_platform()
    directory = tmp_path / "private"
    runner = """
import asyncio
from pathlib import Path
import sys
from driver.desktop_workspace import NativeDesktopWorkspace
from tests.test_native_desktop_workspace import run

async def start():
    backend = NativeDesktopWorkspace(Path(sys.argv[1]), sys.argv[2])
    result = await run(backend, "desktop_start_process", cwd=".", terminal="interactive",
                       command=[sys.executable, "-u", "-c", "print('ready'); print(input())"])
    print(result.data["process_id"], flush=True)
    await asyncio.Event().wait()

asyncio.run(start())
"""
    controller = await asyncio.create_subprocess_exec(
        sys.executable, "-c", runner, str(directory), platform,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    backend = NativeDesktopWorkspace(directory, platform)
    try:
        async with asyncio.timeout(15):
            process_id = (await controller.stdout.readline()).decode().strip()
            assert len(process_id) == 32, await controller.stderr.read()
            await _wait_output(backend, process_id, expected="ready")
        controller.kill()
        await controller.wait()
        receipt = await backend.get_operation("test-task", process_id)
        assert receipt["result"]["data"]["process_id"] == process_id
        sent = await run(backend, "desktop_terminal_input", process_id=process_id, text="recovered\n")
        assert sent.data["input_queued"]
        assert (await _wait_output(backend, process_id, expected="recovered", terminal=True))["exit_code"] == 0
    finally:
        if controller.returncode is None:
            controller.kill()
            await controller.wait()
        await backend.finish("test-task")


async def _wait_output(backend, process, *, expected, terminal=False):
    data = {}
    try:
        # Hosted runners can take longer to finish a native shell invocation.
        # The backend still reports an unavailable supervisor on its own deadline.
        async with asyncio.timeout(45):
            while True:
                output = await run(backend, "desktop_process_output", process_id=process,
                                   stdout_offset=0, stderr_offset=0)
                data = output.data
                if data["status"] in {"failed", "unknown", "exited", "cancelled"}:
                    assert expected in data["stdout"], data
                    return data
                if not terminal and expected in data["stdout"]:
                    return data
                await asyncio.sleep(0.1)
    except TimeoutError:
        pytest.fail(f"Timed out waiting for {expected!r} from {process}. Last receipt: {data!r}")


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["shutdown.exe /s /t 0", "Remove-Item -LiteralPath 'C:\\' -Recurse", "Format-Volume C"])
async def test_windows_risk_hook_blocks_explicit_destructive_commands(command):
    request = DesktopOperation("task", "instance", uuid4().hex, "desktop_start_process", {"command": command})
    assert (await check_windows_desktop_risk(request)).decision == "deny"
