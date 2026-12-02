"""Select an architecture at the process boundary."""

from shared.model_router import ModelRouter


def create_orchestrator(
    *args, settings, orchestrator_type=None, explicit_task_outcomes: bool = False,
    desktop_execution=None, desktop_policy=None, desktop_policy_version: str = "desktop-scope-v1", **kwargs,
):
    from agent.revisable.orchestrator import PlanOrchestrator
    from agent.revisable.roles import PlanDecisionRole, PlanExecutor

    if desktop_execution is None and getattr(settings, "desktop_execution_enabled", False):
        from driver.desktop_target import configured_desktop_serial

        serial = configured_desktop_serial(settings)
        if serial in {"desktop:windows", "desktop:macos"} and not (
            (settings.driver_hubs() and not settings.driver_include_local) or settings.use_fixture_driver
        ):
            from agent.desktop_risk import (
                POSIX_DESKTOP_RISK_VERSION, WINDOWS_DESKTOP_RISK_VERSION,
                check_posix_desktop_risk, check_windows_desktop_risk,
            )
            from driver.desktop_workspace import NativeDesktopWorkspace

            platform = serial.split(":", 1)[1]
            desktop_execution = NativeDesktopWorkspace(
                settings.data_dir / "desktop-execution" / platform, platform, settings.desktop_execution_roots,
                visible_terminal_observable=platform == "windows" and getattr(settings, "desktop_scope", "") == "display",
            )
            if platform == "windows":
                desktop_policy, desktop_policy_version = check_windows_desktop_risk, WINDOWS_DESKTOP_RISK_VERSION
            else:
                desktop_policy, desktop_policy_version = check_posix_desktop_risk, POSIX_DESKTOP_RISK_VERSION

    desktop_tools = None
    if desktop_execution is not None:
        from agent.revisable.desktop_tools import DesktopTools

        if not callable(desktop_policy):
            raise ValueError("Desktop execution requires a Harness permission policy.")
        desktop_tools = DesktopTools(desktop_execution, desktop_policy, policy_version=desktop_policy_version)

    driver, artifacts = kwargs.get("driver"), kwargs.get("artifacts")
    kwargs.update(
        planner_factory=lambda: PlanDecisionRole(
            "planner", driver, artifacts, model=ModelRouter.from_settings(settings).planner, settings=settings,
            explicit_task_outcomes=explicit_task_outcomes,
        ),
        reviewer_factory=lambda: PlanDecisionRole(
            "reviewer", driver, artifacts, model=ModelRouter.from_settings(settings).reviewer, settings=settings,
            explicit_task_outcomes=explicit_task_outcomes,
        ),
        executor_factory=lambda: PlanExecutor(
            driver, artifacts, model=ModelRouter.from_settings(settings).executor, settings=settings,
            desktop_tools=desktop_tools,
        ),
    )
    orchestrator = (orchestrator_type or PlanOrchestrator)(*args, settings=settings, **kwargs)
    orchestrator.desktop_tools = desktop_tools
    return orchestrator
