"""Bind a managed human confirmation to one normalized desktop operation."""

from dataclasses import replace
import time

from agent.tool_registry import AgentToolResult, ToolStatus, stable_hash, stable_json
from shared.hitl import HumanInputSuspended, InputConflict


def approve_desktop_operation(operation, context, policy_version, reason):
    confirm = context.state.get("_desktop_confirmation")
    if not confirm:
        return AgentToolResult(
            status=ToolStatus.PRECONDITION_NOT_MET, summary=reason, error="desktop_confirmation_required",
        )
    broker, task_id = confirm
    if task_id != operation.task_id:
        return AgentToolResult(status=ToolStatus.PRECONDITION_NOT_MET, error="desktop_target_mismatch")
    signature = stable_hash([
        operation.task_id, operation.instance_id, operation.name, operation.arguments, policy_version,
    ])
    current = broker.continuation(task_id, "executor")
    if current:
        grant = (current.get("checkpoint") or {}).get("desktop_approval", {})
        if grant.get("signature") == signature:
            if current["outcome"] != "confirmed" or current["deadline_at"] <= time.time():
                return AgentToolResult(status=ToolStatus.PRECONDITION_NOT_MET, error="desktop_approval_declined_or_expired")
            identity = grant["operation_id"]
            with broker.db.transaction():
                if broker.db.get_agent_record(task_id, "desktop_approval_consumed", identity):
                    return AgentToolResult(status=ToolStatus.PRECONDITION_NOT_MET, error="desktop_approval_already_used")
                if context.before_dispatch is not None:
                    context.before_dispatch(identity, operation.arguments)
                broker.db.append_agent_record(task_id, "desktop_approval_consumed", identity, {
                    "interaction_id": current["interaction_id"], "signature": signature,
                    "policy_version": policy_version,
                })
            return replace(operation, operation_id=identity)
    checkpoint = context.state.get("_human_checkpoint")
    call_id = context.state.get("_desktop_confirmation_call_id")
    if not checkpoint or not call_id:
        return AgentToolResult(
            status=ToolStatus.PRECONDITION_NOT_MET, error="desktop_confirmation_requires_single_call",
            summary="Request this desktop operation on its own to present the confirmation.",
        )
    if context.state.get("provider_rounds_remaining", 0) < 1:
        return AgentToolResult(status=ToolStatus.PRECONDITION_NOT_MET, error="no_post_answer_provider_round")
    question = f"Allow {operation.name} on the current desktop (policy {policy_version})? {stable_json(operation.arguments)}"
    if len(question) > 500 or broker.sanitize(question) != question:
        return AgentToolResult(
            status=ToolStatus.PRECONDITION_NOT_MET, error="desktop_approval_arguments_not_presentable",
            summary="The complete operation must fit in the confirmation and may not contain account secrets.",
        )
    try:
        item = broker.begin(task_id, {
            "purpose": "confirmation",
            "questions": [{"id": "desktop_operation", "question": question, **({"reason": reason[:300]} if reason else {})}],
        }, {
            **checkpoint, "desktop_approval": {"signature": signature, "operation_id": operation.operation_id},
        }, role="executor", invocation_id=context.invocation_id, call_id=call_id,
            resumed_interaction_id=context.state.get("_resumed_human_interaction_id"))
    except InputConflict as error:
        return AgentToolResult(status=ToolStatus.PRECONDITION_NOT_MET, error=str(error).split(":", 1)[0])
    raise HumanInputSuspended(item["interaction_id"])
