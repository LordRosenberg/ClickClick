from dataclasses import replace
import asyncio
import json

import pytest

from agent.desktop_risk import POSIX_DESKTOP_RISK_VERSION, check_posix_desktop_risk
from agent.revisable.desktop_tools import (
    DesktopPermission,
    DesktopTools,
    allow_pre_authorized_desktop_operation,
)
from agent.revisable.session import ExecutionSession
from agent.revisable.store import TaskStore
from agent.runtime import create_orchestrator
from agent.tool_registry import AgentRole, AgentToolRegistry, AgentToolResult, ToolExecutionContext, ToolStatus
from driver.desktop_command import DesktopShell
from shared.artifacts import ArtifactStore
from shared.db import Database
from shared.hitl import HitlConfig, HumanInputBroker, HumanInputSuspended, Reply
from shared.llm_gateway import GatewayResponse, ToolCall
from shared.schemas import AgentState, TaskStatus


class ExecutionTarget:
    def __init__(self, platform, shell):
        self.platform = platform
        self.shell = shell
        self.device_id = f"desktop:{platform}"
        self.instance_id = "test-instance"
        self.dispatched = []

    async def prepare(self, operation):
        if operation.name != "desktop_start_process":
            return operation
        return replace(operation, arguments={"command": operation.arguments["command"], "cwd": "/canonical"})

    async def execute(self, operation):
        self.dispatched.append(operation)
        return AgentToolResult(data={"exit_code": 0})


def test_shared_desktop_catalog_and_existing_mobile_catalog():
    executor = ExecutionSession("executor", "test")
    executor.store = executor.state = None
    mobile = executor._build_registry({}).catalog_for_role("executor")
    desktop = []
    for platform, shell in (("linux", "Bash"), ("windows", "PowerShell"), ("macos", "zsh")):
        executor.desktop_tools = DesktopTools(ExecutionTarget(platform, shell), allow_pre_authorized_desktop_operation)
        desktop.append(executor._build_registry({}).catalog_for_role("executor"))
    assert desktop[0] == desktop[1] == desktop[2]
    assert len(desktop[0]) > len(mobile)
    assert all(not tool["function"]["name"].startswith("desktop_") for tool in mobile)


async def test_desktop_short_handles_and_sources_round_trip_through_executor(tmp_path, monkeypatch):
    class ProcessTarget(ExecutionTarget):
        async def execute(self, operation):
            self.dispatched.append(operation)
            if operation.name == "desktop_start_process":
                return AgentToolResult(data={"process_id": operation.operation_id})
            return AgentToolResult(data={"stdout": "sample output", "exit_code": 0})

    target = ProcessTarget("linux", "Bash")
    tools = DesktopTools(target, allow_pre_authorized_desktop_operation)
    db = Database(tmp_path / "test.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    store = TaskStore(db, artifacts, "task")
    executor = ExecutionSession("executor", "test")
    executor.store, executor.state, executor.desktop_tools = store, AgentState(instruction="Read output"), tools
    executor.set_stable_system("Executor")
    calls = iter([
        ("desktop_start_process", {"command": ["printf", "%s", "sample output"]}),
        ("desktop_process_output", {"process_id": "p1"}),
        ("write_note", {"note_key": "output", "content": "sample output", "source_refs": ["t2"]}),
        ("read_history", {"source": "t2"}),
        ("submit_executor_step", {"decision": "replan", "observation_id": "obs", "summary": "Read output"}),
    ])
    sent = []

    async def complete(model, messages, **kwargs):
        sent.append([json.loads(m["content"]) for m in messages if m["role"] == "tool"])
        name, arguments = next(calls)
        return GatewayResponse(content="", model=model, stop_reason="tool_calls", tool_calls=[
            ToolCall(id=f"call-{len(sent)}", name=name, arguments=json.dumps(arguments)),
        ])

    monkeypatch.setattr("agent.session.complete", complete)
    try:
        result = await executor.run(
            [{"role": "user", "content": "Read output"}],
            context_state={"task_id": store.task_id, "device_id": target.device_id, "active_observation_id": "obs"},
        )
        original = target.dispatched[0].operation_id
        assert target.dispatched[1].arguments["process_id"] == original
        assert result.tool_calls[0].local_result["data"]["process_id"] == original
        assert sent[1][0]["data"] == {"process_id": "p1", "operation_id": "op1"}
        assert original not in json.dumps(sent)
        assert sent[2][-1]["source"] == "t2"
        assert store.get("note", "output")["payload"]["source_refs"] == ["t2"]
        assert sent[-1][-1]["data"]["items"][0]["source"] == "t2"
        assert "sample output" in sent[-1][-1]["data"]["items"][0]["text"]

        # A rebuilt registry resolves the same labels, while an unrelated task or instance cannot.
        ctx = ToolExecutionContext(AgentRole.EXECUTOR, "new", {
            "task_id": store.task_id, "device_id": target.device_id,
        })
        registry = executor._build_registry({})
        query = await registry.execute("desktop_operation_result", {"operation_id": "op1"}, ctx)
        assert query.status == ToolStatus.SUCCEEDED
        assert target.dispatched[-1].arguments["operation_id"] == original
        unknown = tools.project_result(store, "desktop_start_process", {
            "status": "failed", "error": f"Operation {original} has an unknown outcome",
            "data": {"operation_id": original, "execution_result": "unknown"},
        })
        assert unknown["data"] == {"operation_id": "op1", "execution_result": "unknown"}
        assert unknown["error"] == "Operation op1 has an unknown outcome"
        assert "source" not in unknown
        assert (await registry.execute("desktop_process_output", {"process_id": "t2"}, ctx)).error == "desktop_unknown_handle"
        ctx.state["task_id"] = "other"
        assert (await registry.execute("desktop_process_output", {"process_id": "p1"}, ctx)).error == "desktop_unknown_handle"
        ctx.state["task_id"] = store.task_id
        target.instance_id = "replacement"
        assert (await registry.execute("desktop_process_output", {"process_id": "p1"}, ctx)).error == "desktop_unknown_handle"
        assert len(target.dispatched) == 3
    finally:
        db.close()


@pytest.mark.parametrize("desktop", [False, True])
async def test_submission_reports_temporary_tool_visibility_only_for_desktop(monkeypatch, desktop):
    executor = ExecutionSession("executor", "test", max_total_rounds=2)
    executor.store = executor.state = None
    executor.reset_lifecycle("task")
    executor.freeze_allow_dirs([])
    executor.set_stable_system("Executor")
    if desktop:
        executor.desktop_tools = DesktopTools(
            ExecutionTarget("linux", "Bash"), allow_pre_authorized_desktop_operation,
        )
    calls = []

    async def complete(model, messages, *, tools, **kwargs):
        tool_names = {tool["function"]["name"] for tool in tools}
        calls.append(tool_names)
        if len(calls) == 1:
            assert ("desktop_start_process" in tool_names) == desktop
            name, arguments = "observe_screen", {"mode": "snapshot"}
        else:
            assert "desktop_start_process" not in tool_names
            boundary = messages[-1]["content"]
            assert ("hidden only during this submission phase" in boundary) == desktop
            name = "submit_executor_step"
            arguments = {"decision": "replan", "observation_id": "obs", "summary": "Continue the current work"}
        return GatewayResponse(content="", model=model, stop_reason="tool_calls", tool_calls=[
            ToolCall(id=f"call-{len(calls)}", name=name, arguments=json.dumps(arguments)),
        ])

    async def observe(_args, _context):
        return AgentToolResult(status=ToolStatus.PRECONDITION_NOT_MET, summary="Fixture has no screen")

    monkeypatch.setattr("agent.session.complete", complete)
    for _ in range(2):
        calls.clear()
        result = await executor.run(
            [{"role": "user", "content": "Observation"}],
            handlers={"observe_screen": observe},
            context_state={"active_observation_id": "obs"},
            reserve_terminal_round=True,
        )
        assert result.context_state["directive"] == "replan"
        assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("device_id", "policy_decision", "error", "calls"),
    [
        ("desktop:linux", "allow", None, 1),
        ("desktop:windows", "allow", "desktop_target_mismatch", 0),
        ("desktop:linux", "deny", "desktop_permission_denied", 0),
        ("desktop:linux", "confirm", "desktop_confirmation_required", 0),
        ("desktop:linux", "exception", "desktop_policy_failed", 0),
    ],
)
async def test_policy_precedes_desktop_dispatch(device_id, policy_decision, error, calls):
    target = ExecutionTarget("linux", "Bash")

    async def policy(operation):
        assert operation.arguments["cwd"] == "/canonical"
        assert operation.operation_id == "a" * 32
        if policy_decision == "exception":
            raise RuntimeError("fault in hook")
        return DesktopPermission(policy_decision)

    registry = AgentToolRegistry()
    DesktopTools(target, policy).register(registry)
    context = ToolExecutionContext(
        AgentRole.EXECUTOR, "invocation",
        {"task_id": "task", "device_id": device_id, "active_observation_id": "screen-1"},
        operation_id="a" * 32,
    )
    result = await registry.execute("desktop_start_process", {"command": ["printf", "%s", "hello"]}, context)
    assert result.error == error
    assert len(target.dispatched) == calls
    if calls:
        assert result.status == ToolStatus.SUCCEEDED
        assert result.data["operation_id"] == "a" * 32
        assert context.state["desktop_mutation_observation"] == "screen-1"
    else:
        assert "desktop_mutation_observation" not in context.state


def test_desktop_backend_requires_policy_at_harness_construction():
    with pytest.raises(ValueError, match="requires a Harness permission policy"):
        create_orchestrator(settings=None, desktop_execution=ExecutionTarget("linux", "Bash"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "shell"), [("linux", "Bash"), ("windows", "PowerShell"), ("macos", "zsh")])
async def test_harness_policy_denial_returns_reason_and_allows_a_corrected_call(platform, shell):
    target = ExecutionTarget(platform, shell)

    async def policy(operation):
        if operation.arguments["command"] == ["unapproved-command"]:
            return DesktopPermission("deny", "This operation is outside the task grant.")
        return DesktopPermission("allow")

    registry = AgentToolRegistry()
    DesktopTools(target, policy).register(registry)
    context = ToolExecutionContext(AgentRole.EXECUTOR, "invocation", {
        "task_id": "task", "device_id": target.device_id,
    })
    rejected = await registry.execute("desktop_start_process", {"command": ["unapproved-command"]}, context)
    assert rejected.error == "desktop_permission_denied"
    assert rejected.summary == "This operation is outside the task grant."
    assert rejected.terminal_value is None
    assert target.dispatched == []

    corrected = await registry.execute("desktop_start_process", {"command": ["pwd"]}, context)
    assert corrected.status == ToolStatus.SUCCEEDED
    assert [call.arguments["command"] for call in target.dispatched] == [["pwd"]]


def test_shell_delegation_keeps_direct_arguments_and_shell_text_intact():
    bash = DesktopShell("linux", "/bin/bash")
    powershell = DesktopShell("windows", "powershell.exe")
    arguments = ["python", "space and & symbols.py"]
    assert bash.argv(arguments) == powershell.argv(arguments) == arguments
    assert bash.argv("pwd && ls") == ["/bin/bash", "-c", "pwd && ls"]
    assert powershell.argv("Get-Location") == [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Location",
    ]
    with pytest.raises(ValueError):
        bash.argv([])
    with pytest.raises(ValueError):
        powershell.argv("echo\0error")


@pytest.mark.asyncio
async def test_managed_confirmation_binds_original_operation_and_is_consumed_once(tmp_path):
    target = ExecutionTarget("linux", "Bash")
    db = Database(tmp_path / "clickclick.db")
    try:
        task = db.create_task("Run a scoped command", AgentState(instruction="Run a scoped command"))
        db.update_task(task.id, status=TaskStatus.RUNNING)
        broker = HumanInputBroker(db)
        broker.configure(task.id, HitlConfig(enabled=True))

        async def policy(operation):
            return DesktopPermission("confirm", "Process execution needs explicit approval")

        registry = AgentToolRegistry()
        DesktopTools(target, policy, policy_version="test-v1").register(registry)
        state = {
            "task_id": task.id, "device_id": target.device_id, "_desktop_confirmation": (broker, task.id),
            "_human_checkpoint": {"dialogue": []}, "_desktop_confirmation_call_id": "call-1",
            "provider_rounds_remaining": 2,
        }
        context = ToolExecutionContext(AgentRole.EXECUTOR, "invocation", state)
        with pytest.raises(HumanInputSuspended):
            await registry.execute("desktop_start_process", {"command": ["pwd"]}, context)
        assert target.dispatched == []
        pending = broker.current(task.id)
        identity = pending["checkpoint"]["desktop_approval"]["operation_id"]
        broker.reply(task.id, Reply(
            interaction_id=pending["interaction_id"], owner_version=pending["owner_version"],
            response_id="trusted-operator-response", outcome="confirmed",
        ))
        state.pop("_human_checkpoint")
        changed = await registry.execute("desktop_start_process", {"command": ["ls"]}, context)
        assert changed.error == "desktop_confirmation_requires_single_call"
        revised = AgentToolRegistry()
        DesktopTools(target, policy, policy_version="test-v2").register(revised)
        blocked = await revised.execute("desktop_start_process", {"command": ["pwd"]}, context)
        assert blocked.error == "desktop_confirmation_requires_single_call"
        previous = target.instance_id
        target.instance_id = "different-instance"
        blocked = await registry.execute("desktop_start_process", {"command": ["pwd"]}, context)
        assert blocked.error == "desktop_confirmation_requires_single_call"
        target.instance_id = previous
        results = await asyncio.gather(*[
            registry.execute("desktop_start_process", {"command": ["pwd"]}, context) for _ in range(2)
        ])
        assert sum(result.status == ToolStatus.SUCCEEDED for result in results) == 1
        assert any(result.error == "desktop_approval_already_used" for result in results)
        assert [operation.operation_id for operation in target.dispatched] == [identity]
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments", "reason"), [
    ("desktop_start_process", {"command": ["/usr/sbin/reboot"]}, "shut down or restart"),
    ("desktop_start_process", {"command": "pwd && sudo -n systemctl --no-wall poweroff"}, "shut down or restart"),
    ("desktop_start_process", {"command": ["bash", "-lc", "shutdown now"]}, "shut down or restart"),
    ("desktop_start_process", {"command": ["rm", "-rf", "--", "/", "--help"]}, "recursively delete"),
    ("desktop_start_process", {"command": 'rm -r "$HOME"/*'}, "recursively delete"),
    ("desktop_start_process", {"command": "rm -fr /srv/fixture"}, "recursively delete"),
    ("desktop_start_process", {"command": ["mkfs.ext4", "/dev/sda1"]}, "block device"),
    ("desktop_start_process", {"command": "dd if=image.img of=/dev/disk/by-id/test-disk"}, "block device"),
    ("desktop_start_process", {"command": "wipefs --all /dev/nvme0n1"}, "block device"),
    ("desktop_terminal_input", {"process_id": "pty", "text": "pwd\rreboot\r"}, "shut down or restart"),
])
async def test_posix_policy_denies_only_the_current_tool_call(tool, arguments, reason):
    target = ExecutionTarget("linux", "Bash")
    registry = AgentToolRegistry()
    DesktopTools(target, check_posix_desktop_risk, POSIX_DESKTOP_RISK_VERSION).register(registry)
    context = ToolExecutionContext(AgentRole.EXECUTOR, "invocation", {
        "task_id": "task", "device_id": target.device_id, "active_observation_id": "current-screen",
    })
    result = await registry.execute(tool, arguments, context)
    assert result.status == ToolStatus.PRECONDITION_NOT_MET
    assert result.error == "desktop_permission_denied"
    assert reason in result.summary
    assert result.diagnostics["desktop_policy_version"] == POSIX_DESKTOP_RISK_VERSION
    assert result.diagnostics["desktop_policy_decision"] == "deny"
    assert result.terminal_value is None
    assert target.dispatched == []
    assert "desktop_mutation_observation" not in context.state
    result = await registry.execute("desktop_start_process", {"command": ["pwd"]}, context)
    assert result.status == ToolStatus.SUCCEEDED
    assert result.diagnostics["desktop_policy_version"] == POSIX_DESKTOP_RISK_VERSION
    assert [call.arguments["command"] for call in target.dispatched] == [["pwd"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    ["rm", "-rf", "./temporary-dir"],
    ["rm", "-r", "$HOME"],  # A direct argument array uses a literal path.
    ["shutdown", "--help"],
    ["shutdown", "-c"],
    ["systemctl", "status", "reboot.target"],
    ["mkfs.ext4", "./test.img"],
    ["dd", "if=/dev/sda", "of=backup.img"],
    ["wipefs", "--all", "--no-act", "/dev/sda"],
    "libreoffice --headless --convert-to pdf *.doc",
    "printf '%s' ';' reboot",
    "printf '%s' \\; reboot",
    "rm -r '$HOME'",
    "python3 - <<'PY'\nreboot\nPY",
])
async def test_posix_policy_allows_normal_commands_and_literal_text(command):
    target = ExecutionTarget("linux", "Bash")
    registry = AgentToolRegistry()
    DesktopTools(target, check_posix_desktop_risk, POSIX_DESKTOP_RISK_VERSION).register(registry)
    context = ToolExecutionContext(AgentRole.EXECUTOR, "invocation", {
        "task_id": "task", "device_id": target.device_id,
    })
    result = await registry.execute("desktop_start_process", {"command": command}, context)
    assert result.status == ToolStatus.SUCCEEDED
    assert [call.arguments["command"] for call in target.dispatched] == [command]
