# System architecture

[README](../README.md) · [中文](architecture.zh-CN.md) · [Technical overview](reliability-design.md) · [Design decisions](design-decisions.md)

This guide describes **module boundaries, interfaces and task execution flow**, with links to detailed subsystem designs. The [technical overview](reliability-design.md) explains the goals behind the core mechanisms.

![System architecture](assets/clickclick-architecture.svg)

## What harness means here

The **agent harness** builds model requests, manages role transitions, loads skills and history, validates tool submissions, dispatches actions and returns feedback. **Session** is the durable task record. **Device backends** capture UI state and execute actions on the bound target.

| Module | Responsibility | Main interface |
| --- | --- | --- |
| Model | Interpret the task, choose goals and actions, judge evidence. | Role-specific model requests and structured submissions. |
| Agent harness | Coordinate planning, context, skills, tools, budgets and feedback. | Task loop, role tool sessions and action validation. |
| Session | Store events, observations, dialogue, note versions and artifacts. | TaskStore backed by SQLite and artifact files. |
| Computer Use Runtime | Handle capture, action dispatch, receipts and state verification inside the harness. | ObservationPackage, ActionObservationTransaction and DeviceDriver. |
| Execution target and mode routing | Bind an authorized target at task start, select its execution backend and hold its input lease. | DriverPool, task binding and driver factory. |
| Device backends | Capture and send input on phones, native desktops, background windows and benchmark environments. | Pixels, optional UI trees, capabilities and execution receipts. |
| Console / Control API | Manage tasks/devices and expose execution state. | HTTP APIs, SSE, Timeline and saved screenshots. |
| Evaluation | Initialize controlled tasks and score outcomes independently. | Benchmark adapter and external task predicates. |

These are logical boundaries. Control API and benchmark entry points use the same task runtime. Standard tasks use DriverPool to select a local or remote target. A benchmark can supply an environment adapter directly. Role tool sessions run with model calls, while the durable Session stores append-only records and mutable task snapshots.

The harness calls its device interaction subsystem directly. The Executor and task orchestration code pass the bound `DeviceDriver` and an `ObservationBuilder` to `ActionObservationTransaction`, then use the returned observations and receipts to advance the task. The `DeviceDriver` interface allows the runtime to bind different platform backends, whose capabilities inform tool and input selection. [Executor](../agent/executor.py) · [Action and observation transaction](../agent/action_observation.py) · [Driver interface](../shared/protocol.py)

Each task binds one authorized target and keeps using its selected backend. Targets include phones, local or remote desktops, and enrolled independent VMs. Native foreground and Cua background are desktop execution modes. Routes on the same desktop share an input lock. A VM exposes the modes supported by its registered backends. Phones use their existing drivers, and Cua background runs when the corresponding window target is selected.

See the [Computer Use Runtime design](computer-use-runtime.md) for target authorization, window and display scope, platform capabilities and recovery boundaries.

## Task lifecycle

1. Console or a caller submits an instruction, model configuration and target device.
2. The runtime prepares the device, captures an observation and restores task records.
3. Planner selects a current stage and relevant skills.
4. Executor reads the current stage, memory and observation, then submits an action or a stage transition.
5. The harness validates the submission, executes accepted actions and stores receipts and resulting evidence.
6. Execution continues, returns to planning, or requests independent review. Task termination preserves the final state and trace.

The original instruction remains recorded; later accepted user changes supersede conflicting requirements. Models interpret requirements; deterministic checks validate schemas, references, stage identity, supported input preconditions and limits.

## Roles and transitions

Planner uses rolling refinement: concretize one current stage and retain a tentative future roadmap. Executor performs that stage and returns results or mismatches; Planner checks the assumptions before choosing the next stage. Reviewer handles disputes on demand. Default `plan_executor` permits optional review; `plan_reviewer` requires final review. [Long-task orchestration](task-orchestration.md) owns planning granularity, role submissions, loop control, sessions and budgets.

## A device interaction

A model submits an action against the current observation. Harness checks invocation, target and budget; Driver executes and returns a receipt; post-observation supplies the next round. Supported local indexed taps refresh/check retained nodes, while targeted input verifies fields/focus and reads back. See [observation and execution consistency](observation-execution-consistency.md) for ordering and configuration.

## Observation path

Device backends provide screenshots and a UI tree where available. The shared observation path checks target identity, coordinates and freshness, normalizes the data, adds SoM annotations and obtains post-action evidence. Targets expose `snapshot`, `sequence` and native `detail` by capability. See [observation and execution consistency](observation-execution-consistency.md) for capture ordering, action grounding and post-observation reuse.

| Execution target | Capture and input |
| --- | --- |
| Android | scrcpy pixels and an Accessibility Collector tree, with ADB screenshot fallback and ADB or IME input. |
| iOS | WebDriverAgent screenshots, tree and input, with optional MJPEG frames. |
| Native desktop | Windows UIA, macOS Accessibility and optional AT-SPI on Linux X11. Each platform provides its own capture and input. |
| Cua background window | Capture and targeted input for an authorized desktop window, with actions declared by the backend. |
| Benchmarks | AndroidWorld, MobileWorld, OSWorld and other benchmarks reuse a standard driver or supply an environment adapter. Benchmark entry points provide setup, budgets and independent scoring. |

Android, standard desktop tasks and benchmarks use the same role orchestration. Standard tasks take model settings from the runtime configuration. A benchmark can pin the model, reasoning effort and task budget. The harness registers tools based on target capabilities. Desktop file and command tools use an authorized workspace. Automatic local wiring currently covers Windows and macOS, and benchmarks can supply their own workspace. See [Android scrcpy](scrcpy-observation.md) and [native desktop setup](native-desktop-setup.zh-CN.md).

## Context, memory and skills

Original records, versioned notes and sourced summaries are stored separately. Each role assembles current requirements, plan, budget, observations and memory; see [memory/context](memory-and-context.md). [Session/storage](session-storage.md) owns database, file and process-memory responsibilities.

Planner selects stage skills from a catalog. App, device and role scope control progressive delivery. The task record captures the skill revision actually delivered so later learning and tests can check which guidance reached the agent. [Skill delivery](skill-delivery.md)

## GUI scripts and Skill self-learning

The **Record script** option for single-app Android tasks keeps available original frames for accepted actions and queues a separate generation job. The Learner compiles recorded tree and visual evidence into a declarative script. Replay uses the shared action transaction, with bounded Agent takeover for eligible interruptions and reconciliation of unknown effects. Verified setup scripts can prepare the initial state for Skill regression. [GUI script design](gui-script-design.md)

**Skills self-learning** in task details starts a separate job. The Learner reads task evidence and matching verified script-recovery hints, and an independent Skill Reviewer assesses the candidate. The default route uses the original task device with permission and queues eligible candidates for review. Explicit paired regression uses a dedicated Android emulator and records a verified setup script when needed. Eligible low-impact workflow changes can publish automatically. Higher-impact changes await approval. [Skill self-learning](skill-evolution.md)

Script recording and the task-detail learning job are opt-in. The ordinary Planner and Executor keep their existing decision path. A separately enabled App-build audit can inspect a task after completion when it observes version drift. [Learning policy](skill-learning-policy.md)

## HITL intervention and plan updates

Agents can ask and continue the original call; users can independently change requirements through an assistant or API. A durable inbox separates acceptance from application. Instruction revisions/execution generations invalidate undispatched stale calls; dispatched effects are recorded before applying changes. [Bidirectional HITL](hitl-design.md) owns settings, reply ownership and concurrency; [usage](hitl.md) owns user steps.

## Read-only preview alongside an assistant

Tasks return preview/details links that hosts may open and reuse. Preview consumes existing frames/model events without a second device lease, capture or input path. Disconnects, slow readers and missing frames do not change execution. See [observability](observability.md) for presentation and [MCP usage](local-mcp.md) for assistant setup.

## Recovery after an unexpected interruption

Client disconnect differs from backend failure. Clean pauses resume safe checkpoints; crash takeover must isolate old input, query receipts and restore the original role. Missing reliable outcomes stay unknown and lead to a new decision on fresh observations, never replay of saved actions. [Pause and crash recovery](crash-recovery.md) owns states, T1/T2/T3, idempotency, body manifests and configuration.

<a id="persistence-and-action-ordering"></a>
<a id="recovery-states-and-context"></a>
<a id="entry-points-and-key-configuration"></a>

## Operational boundaries

Models own semantic choices. The runtime checks structure, references, eligibility and budgets. SQLite commits and device effects have separate execution boundaries. Screenshots and UI trees carry their own capture times. Receipts and readback provide evidence of an action, while task completion requires checking its outcome. Benchmark scoring is independent of completion reports. See [evaluation design](evaluation-design.md) for evidence requirements.

<a id="module-design-guides"></a>

<a id="hitl-evaluation"></a>

## Module design documents

| Capability / shared subsystem | Detailed design | Scope |
| --- | --- | --- |
| Long-task orchestration | [Design](task-orchestration.md) | Stage plans, role transitions, tool sessions and budgets |
| Context and memory | [Design](memory-and-context.md) | Role context, notes, sourced summaries, compaction and retrieval |
| Computer Use Runtime | [Design](computer-use-runtime.md) | Driver protocol, target authorization, control mode and platform capabilities |
| Observation/execution consistency | [Design](observation-execution-consistency.md) | Asynchronous capture, dynamic sequences, target/input checks and receipts |
| Skill reuse | [Design](skill-delivery.md) | Catalog, app/device scope and progressive role delivery |
| Skill self-learning | [Design](skill-evolution.md) | Trajectory evidence, candidate review, paired regression and versioned publication |
| GUI scripts | [Design](gui-script-design.md) | Recording, mixed targeting, verified replay and bounded takeover |
| Bidirectional HITL | [Design](hitl-design.md) | Question continuation, reply bridging, steering and concurrency |
| Pause and crash recovery | [Design](crash-recovery.md) | Checkpoints, T1/T2/T3, input fencing, unknowns and context restoration |
| Observability | [Design](observability.md) | Trace relationships, Console, read-only preview and metrics |
| Evaluation system | [Design](evaluation-design.md) | Independent scoring, adapters, controls, cost and utility |
| Session and storage | [Design](session-storage.md) | SQLite, files, memory, version references, atomic publication and GC |

Supporting modules and user guides:

- Assistant access: [MCP setup/control](local-mcp.md); model routing: [deployment configuration](deployment.md#model-routing).
- Capture connections: [scrcpy transport](scrcpy-observation.md), [Collector installation](accessibility-collector-setup.md).
- Deployment: [process topology](processes.md), [deployment guide](deployment.md).
- User workflows: [HITL](hitl.md), [skill authoring](../skills/README.md), [evaluation runs](evaluation.md).
- Rationale: [design-decision index](design-decisions.md). Each detailed design links its historical evidence without maintaining a second current specification.

## Code map

| Boundary | Main implementation |
| --- | --- |
| Harness: runtime and role loop | [runtime.py](../agent/runtime.py), [revisable/orchestrator.py](../agent/revisable/orchestrator.py), [roles.py](../agent/revisable/roles.py) |
| Harness: tools and decisions | [session.py](../agent/session.py), [revisable/session.py](../agent/revisable/session.py), [revisable/tools.py](../agent/revisable/tools.py) |
| Harness: context and retrieval | [recall.py](../agent/revisable/recall.py), [context_projection.py](../agent/context_projection.py) |
| Harness: skill management | [agent/skills/](../agent/skills/), [pending.py](../agent/skills/pending.py); content in [skills/](../skills/) |
| Skills: learning, review and regression jobs | [learning.py](../agent/skills/learning.py), [analysis_session.py](../agent/skills/analysis_session.py), [version_audit.py](../agent/skills/version_audit.py), [skill_loop_jobs.py](../control_api/skill_loop_jobs.py) |
| GUI scripts: generation and replay | [script_generation_jobs.py](../agent/skills/script_generation_jobs.py), [script_schema.py](../agent/skills/script_schema.py), [script_runner.py](../agent/skills/script_runner.py) |
| Harness: action and input control | [action_observation.py](../agent/action_observation.py), [targeted_input.py](../agent/targeted_input.py) |
| Device discovery, binding and factory | [pool.py](../driver/pool.py), [factory.py](../driver/factory.py), [desktop_target.py](../driver/desktop_target.py) |
| Mobile capture and input | [android.py](../driver/android.py), [ios.py](../driver/ios.py), [scrcpy_observation.py](../driver/scrcpy_observation.py) |
| Native desktop and background windows | [native_desktop.py](../driver/native_desktop.py), [cua_desktop.py](../driver/cua_desktop.py) |
| Harness: model routing | [llm_gateway.py](../shared/llm_gateway.py), [model_router.py](../shared/model_router.py) |
| Session: records and artifacts | [store.py](../agent/revisable/store.py), [db.py](../shared/db.py), [artifacts.py](../shared/artifacts.py) |
| Console and runtime hosting | [control_api/](../control_api/), [web/](../web/) |
| Benchmark integration | [Evaluation guide](evaluation.md), [evaluation/](../evaluation/) |
