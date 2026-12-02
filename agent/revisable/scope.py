"""Resolve a stage's optional skill owner within the bound device scope."""

import re

from shared.schemas import AppResolutionResult, AppResolutionStatus

_PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+")


def has_desktop_scope(capabilities) -> bool:
    return capabilities.get("desktop_scope") in ("window", "display") or isinstance(
        capabilities.get("foreground_window_only"), bool,
    )


def foreground_app_verified(capabilities) -> bool:
    # Older desktop captures recorded the window-only capability. A display
    # without app evidence must not treat its display label as an app ID.
    window_scope = capabilities.get("desktop_scope") != "display" and (
        capabilities.get("foreground_window_only") is not False
    )
    return capabilities.get("foreground_app_verified", window_scope) is True


def _capabilities(driver, observation):
    capture = getattr(observation, "capture_meta", None) or {}
    capabilities = capture.get("capabilities")
    if not isinstance(capabilities, dict):
        capabilities = getattr(driver, "capabilities", None)
    return capabilities if isinstance(capabilities, dict) else {}


def foreground_skill_app(driver, observation) -> str:
    capabilities = _capabilities(driver, observation)
    if has_desktop_scope(capabilities) and (
        not observation.accepted or not foreground_app_verified(capabilities)
    ):
        return ""
    return observation.ui.app_id


async def stage_skill_app(stage, driver, observation, library) -> str:
    if stage is None:
        return ""
    if has_desktop_scope(_capabilities(driver, observation)) and any(
        (pack := library.get(skill_id)) is not None and pack.kind == "workflow"
        for skill_id in stage.skill_ids
    ):
        # Planner resolved the workflow owner at admission. Loading the stage
        # still validates each ID against that owner, including on resume.
        return stage.target_app
    return await skill_app(stage.target_app, driver, strict=False, observation=observation)


async def skill_app(app: str, driver, *, strict: bool = True, observation=None) -> str:
    target = (app or "").strip()
    if not target:
        return target
    capabilities = _capabilities(driver, observation)
    if has_desktop_scope(capabilities):
        # The stage label may guide GUI navigation. It can only select an app
        # skill when the product driver has observed that exact app identity.
        observed = foreground_skill_app(driver, observation) if observation is not None else ""
        if target.casefold() == observed.casefold():
            return observed
        return ""
    if not strict and _PACKAGE.fullmatch(target):
        return target
    resolver = getattr(driver, "resolve_installed_app", None)
    if callable(resolver):
        result = AppResolutionResult.model_validate(await resolver(target))
        if result.status == AppResolutionStatus.RESOLVED and result.package:
            return result.package
    if strict:
        raise ValueError(
            "target_app could not be resolved to an installed app. "
            "Prefer the app name/alias from the request; do not guess a package. "
            "Use an installed package from evidence, or leave it empty and name the app in goal."
        )
    # Old persisted plans may contain unresolved display names. Keep them readable;
    # unknown skill scope uses the observed foreground, never a guessed package.
    return ""
