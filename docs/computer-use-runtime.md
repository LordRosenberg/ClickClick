# Computer Use Runtime design

[中文](computer-use-runtime.zh-CN.md) · [System architecture](architecture.md) · [Observation and execution consistency](observation-execution-consistency.md) · [Process topology](processes.md)

The Computer Use Runtime is the device interaction subsystem within the Agent Harness. Planner, Executor and the optional Reviewer use the same task orchestration. Orchestration and Executor call the runtime, which accesses the bound device through `DeviceDriver`. The Harness owns role decisions, Skill delivery, budgets, permission hooks and the Session. Drivers collect evidence, execute input and check target validity.

## Task target and control mode

1. The Console or caller selects an enrolled target. Access comes from device enrollment and its allowed scope. Task text supplies the user’s goal. Phones bind by device identity. Desktop targets bind to a configured window or authorized display session.
2. DriverPool and the driver factory resolve the target and control mode. The task holds the corresponding input lease. Native window, native display and enrolled Cua background window modes are available according to configuration and capabilities. Native and Cua paths on the same desktop share an input lock. Separate devices and VMs can run in parallel.
3. The task retains its binding. Windows display mode can switch apps inside the authorized session. Background mode stays bound to the target window instance. A missing or stale window or a backend input refusal produces feedback so the Harness can observe again and correct within budget. Cua background mode has no implicit foreground fallback.

An in-process driver or an HTTP RPC client can implement the same protocol. Local Android serials and remote `hub/serial` routes are preserved. Exported desktop RPC targets expose GUI operations. An enrolled VM is an execution environment. A single task currently binds one target. Multiple enrolled devices and parallel tasks are supported. Handoffs across devices within one task are future work.

## Shared interaction contract

| Boundary | Responsibility |
| --- | --- |
| Capture and capabilities | `DeviceDriver` provides `get_frame`, health and readiness, session lifecycle and `act(Action)`. Capture can include a native tree and metadata about completeness, coordinate compatibility and target identity. Temporal frames, native detail, indexed actions and targeted text replacement depend on backend capabilities. |
| Observation and grounding | `ObservationBuilder` constructs the shared package. The runtime checks target, generation and freshness before enabling SoM indexes, coordinate input or read-only evidence. When a tree is absent or cannot be bound, a validated screenshot can supply coordinates. Coordinate mappings and crops bind to an observation and transform. |
| Permission and dispatch | The Harness checks parameters, permission hooks and budgets before tool execution. The action-observation transaction checks the active reference and action eligibility. The driver revalidates its window, session or app identity and dispatches native input. Refusals and stale targets surface as feedback. |
| Post-action evidence | The transaction records the dispatch receipt and a post-observation. The effect can remain `unknown`. The model assesses the new evidence. A lost reply after dispatch calls for fresh observation and reconciliation before any decision about repeating the action. |
| Persistence | The Session records intent, receipts and committed steps. Pausing, recovery, leases and observation rebuilds use shared checkpoint machinery. Crash recovery also needs a backend that can fence old input and reconcile state. Desktop RPC export currently lacks persistent takeover. |

`snapshot` obtains the current observation. `sequence` uses buffered frames or capability-dependent sampling. Earlier frames are visual history, and the ending frame must pass current-observation checks before grounding actions. `detail` supplies higher-resolution evidence where available. A desktop tile can provide direct coordinates when explicitly registered for that purpose. Read-only Console previews consume published frames without a second input lease. See [observation and execution consistency](observation-execution-consistency.md) and [pause and crash recovery](crash-recovery.md).

## Platform implementations

| Backend | Capture and input | Scope |
| --- | --- | --- |
| Android | scrcpy / ADB pixels, Accessibility Collector tree, ADB, Collector node actions and IME input. | Existing Android path with native node identity, focus and readback evidence where supported. |
| iOS | WebDriverAgent supplies pixels, JSON tree and input. go-ios handles discovery, tunnels, forwards and managed launch. Point coordinates are mapped using current capture geometry. | A per-UDID WDA session. The standard tree supplies context and validated pixels provide action coordinates. Configured MJPEG enables preview and temporal sampling. Indexed replacement is limited by the available WDA evidence. |
| Native Windows | UI Automation, Win32 capture and keyboard/mouse input. | Configured window or authorized logged-in desktop. App switches use current focus and geometry. Lock and secure desktops are unavailable. |
| Native macOS | Swift helper using Accessibility, ScreenCaptureKit and CGEvent. | Authorized app window with Screen Recording and Accessibility permissions. Window streaming is supported. |
| Native Linux | X11 pixels, XTEST input, optional AT-SPI and bounded multilingual input. | A target window in an X11 session. Native Wayland and native display-wide control are pending. |
| Cua background window | `get_window_state` captures pixels and available tree for the bound window and maps them into the common observation. Actions depend on the window and controls. | Optional on Windows, macOS and Linux. Windows standard Win32 Edit also has a background caret placement and insertion path. Support is window- and control-specific. |

Desktop file and command tools are registered by the Harness, scoped to an authorized workspace and gated by pre-tool permission checks. The standard local entry point provisions Windows and macOS workspaces. Linux and other environments can inject a dedicated workspace executor. Exporting a GUI target does not grant controller or remote host file and command access.

Windows runs command strings in PowerShell and macOS uses zsh. File tools check paths against the workspace and authorized roots. Command tools use the target workspace and risk policy. Each task has its own working directory and temporary directory. Terminal cleanup waits for its processes to exit and reclaims the temporary workspace. Recorded receipts stay with the task. Files intended to persist belong at an authorized destination. See [desktop tools](../agent/revisable/desktop_tools.py) and [native workspaces](../driver/desktop_workspace.py).

AndroidWorld, MobileWorld, OSWorld and other benchmarks reuse the Harness and these contracts. The benchmark entry point owns setup, runtime budget, trace aggregation and independent scoring. Its adapter connects to the prepared environment and relays capture and actions. Ordinary tasks use the standard device path.

## Code map

- [Driver protocol](../shared/protocol.py) · [Driver pool](../driver/pool.py) · [Remote driver client](../agent/driver_client.py)
- [Harness runtime and desktop tool wiring](../agent/runtime.py) · [Action-observation transaction](../agent/action_observation.py) · [Observation builder](../perception/observation.py)
- [Windows, macOS, Linux and Cua setup](native-desktop-setup.zh-CN.md) · [iPhone setup](ios-setup.zh-CN.md)
