# Computer Use Runtime 详设

[English](computer-use-runtime.md) · [系统架构](architecture.zh-CN.md) · [观测与执行一致性](observation-execution-consistency.zh-CN.md) · [进程拓扑](processes.zh-CN.md)

Computer Use Runtime 是 Agent Harness 内的设备交互子系统。Planner、Executor 和按需 Reviewer 复用同一套任务编排。运行时由任务编排和 Executor 调用，并通过 `DeviceDriver` 访问任务绑定的设备。角色决策、Skills 交付、预算、权限 Hook 和 Session 均由 Harness 管理。驱动负责采集、执行和目标有效性检查。

## 任务目标与执行方式

1. Console 或调用方在已接入的设备中选择目标。权限来自设备接入配置及授权范围，任务文字描述业务目标。手机按设备身份绑定。桌面按配置绑定窗口或获准的显示会话。
2. DriverPool 和驱动工厂解析目标及执行方式，任务持有对应输入租约。原生窗口、原生整桌面和已登记的 Cua 后台窗口按配置与能力开放。原生和 Cua 路径指向同一桌面时共用输入锁，独立设备或 VM 可以并行。
3. 任务沿用绑定，切换目标属于新的任务授权范围。Windows 整桌面允许会话内跨应用操作。后台窗口始终锁定目标实例，找不到窗口、目标过期或后端拒绝输入时返回反馈，由 Harness 在预算内获取新状态并纠偏。Cua 后台方式没有隐式切换前台的路径。

本机驱动可直接注入，远程驱动通过同一协议的 HTTP RPC 访问。Android 的本机序列号和远程 `hub/serial` 路由保留。桌面 RPC 导出提供 GUI 操作。已接入的独立 VM 是一种执行环境。当前每个任务只绑定一个执行目标，设备列表并存及多任务并行已支持，单任务跨设备交接属于后续设计。

## 共享交互契约

| 边界 | 责任 |
| --- | --- |
| 捕获与能力 | `DeviceDriver` 提供 `get_frame`、健康与就绪状态、会话生命周期和 `act(Action)`。观测可附原生树、采集完整性、坐标兼容性及目标身份。连续帧、原生细节图、索引动作、文字替换等按后端能力开放。 |
| 观测与定位 | `ObservationBuilder` 统一构建观测包。Runtime 检查目标、代次和新鲜度，根据证据开放 SoM 索引、坐标路径或只读观测。树缺失或无法绑定时，可使用经校验的截图坐标。坐标和裁图映射绑定观测及变换标识。 |
| 权限与派发 | Harness 在工具调用前处理参数、权限 Hook 和预算。动作与观测事务校验当前观测引用与执行资格，驱动复核窗口、会话或应用身份，并按原生方式输入。拒绝和目标过期返回可供模型处理的反馈。 |
| 动作后的证据 | 同一事务保存派发回执及后观测，语义效果可能为 `unknown`。模型依据新观测核对结果。已派发但回执丢失时，先重新取得观测和核对已应用状态，避免盲目重放副作用。 |
| 过程记录 | Session 记录意图、回执和已提交步骤。暂停、恢复、租约与观测重建沿用共享检查点机制。异常进程重启还要求后端支持隔离旧输入与核对状态。远程桌面 RPC 目前未提供持久接管。 |

`snapshot` 获得当前观测。`sequence` 复用后端已有帧或按能力采样，历史帧供阅读，末帧通过当前观测校验后才可用于动作。`detail` 按能力提供高分辨率细节，只有明确登记为可操作的桌面分片能直接提供坐标。只读 Console 投屏消费已发布画面，不占用额外输入租约。详见[观测与执行一致性](observation-execution-consistency.zh-CN.md)和[暂停与异常恢复](crash-recovery.zh-CN.md)。

## 平台实现

| 后端 | 图、树和输入 | 适用范围 |
| --- | --- | --- |
| Android | scrcpy / ADB 截图；Accessibility Collector；ADB、Collector 节点动作及 IME。 | 既有设备路径。Android 原生节点绑定和定向替换继续使用各自的身份、焦点和读回证据。 |
| iOS | WebDriverAgent 提供截图、JSON 树和动作，go-ios 负责发现、隧道、转发与托管。点坐标按当前画面几何换算。 | 按 UDID 绑定 WDA 会话。默认树作为辅助信息，坐标点击以校验后的图为依据；配置 MJPEG 后可用预览及多帧。索引替换受 WDA 证据能力限制。 |
| Windows 原生 | UI Automation、Win32 截图及键鼠输入。 | 支持配置窗口或已授权登录会话整桌面。整桌面跨应用时，每次使用当前目标、焦点和几何。锁屏或安全桌面不可用。 |
| macOS 原生 | Swift 助手调用 Accessibility、ScreenCaptureKit、CGEvent。 | 已授权应用窗口，需要系统屏幕录制、辅助功能权限。支持窗口连续帧。 |
| Linux 原生 | X11 像素、XTEST 输入、可选 AT-SPI；支持有界的多语言输入路径。 | 原生实现面向 X11 会话中的目标窗口。原生 Wayland、原生整桌面尚未接入。 |
| Cua 后台窗口 | `get_window_state` 取得已绑定窗口截图及可用树，再转换为共享观测。后台操作按窗口和控件能力开放。 | Windows、macOS、Linux 的可选路径。Windows 标准 Win32 Edit 另有后台定位光标和插入路径。支持范围取决于具体窗口及控件。 |

文件与命令是 Harness 注册的桌面工具，使用目标授权的工作区和同一套工具前权限检查。本机标准入口自动装配 Windows、macOS 工作区。Linux 等其他环境可在提供明确工作区执行器时接入。GUI 远程导出本身不会打开控制端或执行端的文件和命令。

Windows 命令字符串交给 PowerShell，macOS 交给 zsh。文件工具按工作区和授权根目录校验路径，命令工具使用同一目标下的工作目录及风险策略。每任务有自己的工作目录和临时文件目录。终态清理先确认本任务的子进程已退出，再回收临时工作区，保留已写入任务记录的回执。需要保留的文件应明确写入授权目标路径。 [桌面工具](../agent/revisable/desktop_tools.py) · [原生工作区](../driver/desktop_workspace.py)

AndroidWorld、MobileWorld、OSWorld 等基准复用 Harness 和上述契约。基准入口负责初态、运行预算、轨迹汇总和独立判分，适配器负责连接已准备的环境、转交观测和动作。正常任务沿标准设备路径运行。

## 实现入口

- [驱动协议](../shared/protocol.py) · [设备池](../driver/pool.py) · [远程驱动客户端](../agent/driver_client.py)
- [任务运行时及桌面工具装配](../agent/runtime.py) · [动作观测事务](../agent/action_observation.py) · [观测构建](../perception/observation.py)
- [Windows、macOS、Linux 与 Cua 配置](native-desktop-setup.zh-CN.md) · [iPhone 接入](ios-setup.zh-CN.md)
