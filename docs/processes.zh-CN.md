# 进程拓扑

[English](processes.md) · [中文首页](../README.zh-CN.md) · [架构](architecture.zh-CN.md) · [部署](deployment.zh-CN.md)

Control API 承载 Agent Harness，包括角色编排、任务会话、设备访问和上下文管理。默认使用 Planner + Executor，支持按需 Reviewer。会话数据使用本地 SQLite 和产物存储，无需单独部署数据库或会话服务。

| 入口 | 进程关系 |
| --- | --- |
| Console 与本地设备 | 浏览器 → Control API 内的 Harness 与 Computer Use Runtime → Android、iPhone 或本机原生桌面 |
| HTTP MCP | 助手 → 独立 HTTP MCP 进程 → Control API → 设备 |
| stdio MCP | 助手 → 轻量 stdio 适配器 → Control API → 设备 |
| 远程设备主机 | Control API → Driver RPC 主机 → 已接入的手机、桌面或 VM |
| Cua 后台窗口 | 本机 Runtime 或远程 Driver RPC 主机 → Cua 子进程 → 配置的桌面窗口 |
| 独立任务 | `clickclick-agent` → 配置的本地或远程 Driver → 设备 |
| 基准与 Fixture | 基准入口准备环境并承载共享 Harness，通过适配器执行和独立判分。Fixture 可替换驱动及模型调用。 |

HTTP MCP 使用独立事件循环和端口，将任务提交、进度查询及控制请求转发给后台；模型和设备操作在后台执行。多个 MCP 客户端可共用后台，断开助手连接不会取消任务。

构建后的 Console 由 Control API 提供，只有前端开发需要独立 Vite 进程。Android scrcpy、iOS WDA/MJPEG 和桌面截图或帧源由对应驱动管理。Console 详情读取已保存截图，只读投屏复用任务已发布画面。

录制生成和 Skills 自学习分别由任务结束后的作业处理。专用 Android 回放与配对回归使用隔离的测试设备、独立 ADB 端口和共享测试设备槽，正式任务的设备池无需接入测试模拟器。进程与设备授权对应关系见 [Computer Use Runtime 详设](computer-use-runtime.zh-CN.md)。

[部署指南](deployment.zh-CN.md)介绍启动和设备访问，[本地 MCP](local-mcp.zh-CN.md)介绍助手接入，[评测指南](evaluation.zh-CN.md)介绍基准运行进程。
