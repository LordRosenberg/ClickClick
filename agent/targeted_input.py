"""A bounded focus-and-replace operation for structurally identifiable fields."""

import asyncio
from collections.abc import Callable

from perception.input_evidence import ANDROID_TARGETED_INPUT_EVIDENCE, targeted_input_evidence_for
from perception.observation import ObservationPackage
from shared.schemas import Action, ActionResult, ActionTargetSnapshot, EffectOutcome


# Keep the existing Android helper entry points for callers that inspect evidence directly.
supported_target = ANDROID_TARGETED_INPUT_EVIDENCE.supported_target
focused_same_target = ANDROID_TARGETED_INPUT_EVIDENCE.focused_same_target
input_method_visible = ANDROID_TARGETED_INPUT_EVIDENCE.input_ready


def required_actions(package: ObservationPackage | None, action: Action) -> int:
    # A submitted replacement consumes one action, including internal focus work.
    return 1


async def replace_target_text(transaction, action: Action, before: ObservationPackage, *,
                              target_snapshot: ActionTargetSnapshot | None,
                              cancel_requested: Callable[[], bool], remaining_actions: int | None):
    """Never infer a business result or replay an uncertain write."""
    stages = {"focus": "not_attempted", "clear": "not_attempted", "input": "not_attempted", "readback": "unknown"}
    evidence = targeted_input_evidence_for(before.ui.platform)
    target = evidence.supported_target(before, action.index) if evidence is not None else None

    def stopped(reason, package, *, result=None, count=1):
        if result is None:
            result = ActionResult(success=False, message=reason, detail={"device_dispatch": "not_dispatched"})
        elif result.receipt is not None:
            result.detail["focus_receipt"] = result.receipt.model_dump(mode="json")
            result.receipt.effect_outcome = EffectOutcome.UNKNOWN
            result.receipt.effect_reason = reason
        result.success = False
        result.message = reason
        result.detail.update(input_steps=dict(stages), device_action_units=count)
        return result, package

    if evidence is None or target is None:
        return stopped("targeted_input_unsupported: focus the intended field separately, confirm focus, then use replace_text without index", before)
    if remaining_actions is not None and remaining_actions < required_actions(before, action):
        return stopped("insufficient_budget_for_focus_and_input", before)
    if cancel_requested():
        raise asyncio.CancelledError
    current = before
    focus_receipt = None
    focus = None
    if evidence.focused_same_target(before, target, current) is None or not evidence.input_ready(current):
        x1, y1, x2, y2 = target.bounds
        focus, current = await transaction.act_and_observe(
            Action(type="tap_xy", x=(x1+x2)/2, y=(y1+y2)/2), before, target=target_snapshot,
        )
        focus_receipt = focus.receipt.model_dump(mode="json") if focus.receipt else None
        stages["focus"] = "dispatched" if focus.success else "failed"
        if not focus.success or evidence.focused_same_target(before, target, current) is None:
            return stopped("focus_unverified: text was not entered", current, result=focus)
    else:
        current = await transaction.observe_current(source="input_focus_check")
        if evidence.focused_same_target(before, target, current) is None:
            return stopped("focus_unverified: text was not entered", current)
    stages["focus"] = "confirmed"
    if cancel_requested():
        return stopped("cancelled_after_focus: text was not entered", current, result=focus)
    result, after = await transaction.act_and_observe(
        action.model_copy(update={"index": None}), current, target=target_snapshot,
    )
    detail = result.detail
    if result.success:
        stages.update(clear="dispatched", input="dispatched")
    elif detail.get("stage") == "input":
        stages.update(clear="dispatched", input="failed")
    elif detail.get("stage") == "clear":
        stages["clear"] = "failed"
    actual = evidence.focused_same_target(before, target, after)
    if actual is not None:
        stages["readback"] = "exact_match" if actual.text == action.text else "different"
    result.detail.update(input_steps=stages, device_action_units=1)
    if focus_receipt is not None:
        result.detail["focus_receipt"] = focus_receipt
    if result.success and actual is None and evidence.requires_readback(target):
        result.success = False
        result.message = "replace_text: readback_unverified"
        if result.receipt is not None:
            result.receipt.effect_outcome = EffectOutcome.UNKNOWN
            result.receipt.effect_reason = "replace_text_readback_unverified"
    elif result.success and stages["readback"] == "different":
        result.success = False
        result.message = "replace_text: readback_mismatch"
        if result.receipt is not None:
            result.receipt.effect_outcome = EffectOutcome.UNKNOWN
            result.receipt.effect_reason = "replace_text_readback_mismatch"
    return result, after
