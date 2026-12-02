# Process topology

[中文](processes.zh-CN.md) · [README](../README.md) · [Architecture](architecture.md) · [Deployment](deployment.md)

The Control API hosts the agent harness: role orchestration, task sessions, device access and context management. Planner + Executor is the default, with on-demand Reviewer. Session data uses local SQLite and artifact storage; no separate database or session service is required.

| Entry point | Process relationship |
| --- | --- |
| Console with a local device | Browser → Harness and Computer Use Runtime in the Control API → Android, iPhone or native local desktop |
| HTTP MCP | Assistant → independent HTTP MCP process → Control API → device |
| stdio MCP | Assistant → lightweight stdio adapter → Control API → device |
| Remote device host | Control API → Driver RPC host → enrolled phones, desktops or VMs |
| Cua background window | Local runtime or remote Driver RPC host → Cua subprocess → configured desktop window |
| Standalone task | `clickclick-agent` → configured local or remote driver → device |
| Benchmarks and fixtures | The benchmark entry point prepares and scores the environment independently and runs the shared Harness with an adapter. Fixtures may substitute drivers and model calls. |

HTTP MCP has its own event loop and port. Task submission, progress queries and control requests go to the backend; model and device work execute there. Multiple MCP clients can share that backend, and disconnecting a client does not cancel its tasks.

Control API serves the built Console. A separate Vite process is needed only for frontend development. The corresponding drivers own Android scrcpy, iOS WDA/MJPEG and desktop capture or frame sources. Console details display saved screenshots and read-only task preview reuses published frames.

Script generation and Skills self-learning are separate post-task jobs. Dedicated Android replay and paired regression use an isolated fixture, a separate ADB port and a shared fixture slot. Ordinary tasks do not need this emulator in their device pool. See the [Computer Use Runtime design](computer-use-runtime.md) for process and device scope.

See [deployment](deployment.md) for startup and device access, [local MCP](local-mcp.md) for assistant connection, and [evaluation](evaluation.md) for benchmark processes.
