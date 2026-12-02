# 系统架构

[首页](../README.zh-CN.md) · [English](architecture.md) · [技术概览](reliability-design.zh-CN.md) · [设计取舍](design-decisions.zh-CN.md)

本文说明 ClickClick 的**模块边界、接口和任务执行流程**，并提供各模块详细设计的入口。核心机制的设计目标见[技术概览](reliability-design.zh-CN.md)。

![系统架构](assets/clickclick-architecture.zh-CN.svg)

<a id="what-harness-means-here"></a>
## Harness 的定义

**Agent Harness** 负责构造模型请求、编排角色、加载技能与历史、校验工具提交、派发动作并返回反馈。**Session** 是任务的持久记录。**设备后端** 采集界面状态并在绑定的目标上执行动作。

| 模块 | 职责 | 主要接口 |
| --- | --- | --- |
| 模型 | 理解任务、选择目标与动作、判断证据。 | 角色化模型请求与结构化提交。 |
| Agent Harness | 组织规划、上下文、技能、工具、预算和反馈。 | 任务循环、角色工具会话与动作校验。 |
| Session | 保存事件、观察、对话、笔记版本和产物。 | 基于 SQLite 与产物文件的 TaskStore。 |
| Computer Use Runtime | Harness 内的设备交互子系统，负责观测、动作派发、回执与状态校验。 | ObservationPackage、ActionObservationTransaction 和 DeviceDriver。 |
| 执行目标与方式路由 | 在任务启动时绑定授权目标，选择对应的执行后端并保留输入租约。 | DriverPool、任务绑定和驱动工厂。 |
| 设备后端 | 从手机、原生桌面、后台窗口或基准环境采集观测，并执行对应的输入。 | 截图、可选 UI 树、能力声明和执行回执。 |
| Console / Control API | 管理任务和设备，展示执行状态。 | HTTP API、SSE、Timeline 和已保存的截图。 |
| 评测 | 初始化受控任务并独立检查结果。 | 基准适配器与外部成功判定函数。 |

这些是逻辑边界。Control API 和基准评测入口使用同一套任务运行时。普通任务通过 DriverPool 选择本机或远程目标，评测也可直接提供环境适配驱动。角色工具会话随模型调用运行，持久 Session 保存追加记录与可更新的任务快照。

Harness 直接调用设备交互子系统。Executor 和任务编排代码将绑定的 `DeviceDriver` 和 `ObservationBuilder` 交给 `ActionObservationTransaction`，随后用返回的观测与回执推进任务。`DeviceDriver` 是更换平台后端的接口，后端的能力声明用于选择工具和输入模式。 [Executor](../agent/executor.py) · [交互事务](../agent/action_observation.py) · [驱动协议](../shared/protocol.py)

每个任务绑定一个授权目标，并沿用绑定的后端。设备可以是手机、本机或远程桌面，也可以是已经接入的独立 VM。原生前台和 Cua 后台属于桌面执行方式，同一桌面上的两种方式共享输入锁。独立 VM 的可用方式取决于它注册的后端。手机沿用各自的设备驱动，Cua 后台仅在选中对应窗口目标时启用。

目标授权、原生窗口与整桌面的范围、平台能力矩阵和持久恢复边界见 [Computer Use Runtime 详设](computer-use-runtime.zh-CN.md)。

## 任务生命周期

1. Console 或调用方提交指令、模型配置和目标设备。
2. 运行时准备设备、采集观察并恢复任务记录。
3. Planner 选择当前阶段及所需技能。
4. Executor 读取阶段、记忆和当前观察，提交动作或阶段转换。
5. Harness 校验提交、执行动作，保存回执及结果证据。
6. 任务继续执行、返回规划或请求独立审核；结束时保留最终状态与轨迹。

原始指令保留为历史意图，后续经用户确认的修改覆盖其中冲突的要求。模型解释任务含义，确定性检查负责 schema、来源引用、阶段身份、受支持输入的前置条件及预算。

## 角色与转换

Planner 采用滚动细化：只具体化一个当前阶段，未来结果保留为假设路线图。Executor 执行当前阶段并返回结果或偏差，Planner 核对假设后再选择下一阶段；Reviewer 按需处理争议。默认 `plan_executor`，`plan_reviewer` 要求最终审核。规划粒度、角色提交、循环控制、会话和预算统一见[长任务编排详设](task-orchestration.zh-CN.md)。

## 一次设备交互

模型基于当前观测提交动作，Harness 校验调用、目标和预算，Driver 执行并返回回执，后观测进入下一轮。支持的本地索引点击刷新并复核保留节点；定向输入核对字段、焦点并读回。完整时序与配置见[观测与执行一致性](observation-execution-consistency.zh-CN.md)。

## 观测通路

各后端提供截图和可获取的 UI 树。共享观测流程核对目标、坐标和新鲜度，完成归一化、SoM 标注和动作后的重新观测。`snapshot`、`sequence` 和原生 `detail` 按目标能力开放。采集时序、动作绑定和后观测复用见[观测与执行一致性](observation-execution-consistency.zh-CN.md)。

| 执行目标 | 采集与输入 |
| --- | --- |
| Android | scrcpy 像素与 Accessibility Collector 树，ADB 截图回退，ADB 和 IME 执行输入。 |
| iOS | WebDriverAgent 提供截图、树和输入，按配置使用 MJPEG 连续帧。 |
| 原生桌面 | Windows 使用 UIA，macOS 使用 Accessibility，Linux X11 使用可选的 AT-SPI。各系统使用自己的截图和输入接口。 |
| Cua 后台窗口 | 对已授权的桌面窗口取图、取树并执行定向输入，支持的动作由后端声明。 |
| 基准评测 | AndroidWorld、MobileWorld、OSWorld 等复用标准设备驱动或接入环境适配器。评测入口提供初态、预算和独立评分。 |

Android、普通桌面和评测使用相同的角色编排。普通任务从运行配置取模型参数，评测可以固定模型、推理强度和预算。Harness 按目标能力注册工具。桌面文件和命令使用授权工作区，本机自动注册目前覆盖 Windows 和 macOS，评测可注入自己的工作区。连接与性能诊断见 [Android scrcpy](scrcpy-observation.md) 和[原生桌面配置](native-desktop-setup.zh-CN.md)。

## 上下文、记忆与技能

原始记录、版本笔记与来源摘要分层保存，各角色独立组装当前需求、计划、预算、观测和记忆。详见[记忆与上下文](memory-and-context.zh-CN.md)；数据库、文件与进程内存的分工见[Session 与存储](session-storage.zh-CN.md)。

Planner 从目录选择阶段技能，再按应用、设备与角色渐进式交付正文。任务记录保存实际交付的 Skill 版本，供后续学习和回归核对 Agent 当时拿到了什么指导。 [技能交付详设](skill-delivery.zh-CN.md)

## GUI 脚本与 Skills 自学习

勾选「录制脚本」后，单 App Android 任务会为已接受的动作保留可用原图，并另起生成作业。Learner 从实际观测生成声明式图树混合脚本。回放复用共享动作事务，局部异常可由 Agent 有界接管，业务效果不明时先核查。已核验的准备脚本也可用于 Skills 回归。 [GUI 脚本详设](gui-script-design.zh-CN.md)

任务详情的「Skills 自学习」启动单独作业。Learner 从任务轨迹和已核验的脚本接管线索学习，独立 Skill Reviewer 审查候选。默认经授权在原任务设备学习并送审，显式选择配对回归后在专用 Android 模拟器验证，必要时补录初态脚本。符合发布校验的低影响工作流改动可自动发布，高影响改动待审批。 [Skills 自学习详设](skill-evolution.zh-CN.md)

脚本录制和任务详情学习需要显式开启，普通任务沿用既有 Planner 和 Executor 决策链路。另有独立开启的 App 构建版本审查，可在观测到版本变化后分析已结束任务。 [学习策略](skill-learning-policy.zh-CN.md)

## HITL 主动介入与计划更新

Agent 可提问后续接原调用，用户也可通过助手或 API 主动调整要求。持久收件箱区分接收与生效，指令版本／执行代次使未派发旧调用失效；已派发操作保留真实结果，再处理新要求。开关、单一回复入口与并发时序见[双向 HITL 详设](hitl-design.zh-CN.md)，操作见[使用指南](hitl.zh-CN.md)。

## 助手侧只读投屏预览

任务返回 preview/details 链接，宿主可打开并复用任务页面。预览使用已有画面和模型事件，不取得第二份设备 lease，也不创建额外采集或输入通路。断开、慢读或缺帧不改变执行；展示设计见[可观测性](observability.zh-CN.md)，助手注册和使用见[MCP 指南](local-mcp.zh-CN.md)。

## 异常中断恢复

客户端断开与后台崩溃分别处理。干净暂停从安全检查点续跑；异常接管须隔离旧输入、核对回执并恢复原角色。缺少可靠回执保留 unknown，取得最新观测后重新决策，不回放旧动作。状态机、T1/T2/T3、幂等、正文清单和恢复配置统一见[暂停与异常恢复详设](crash-recovery.zh-CN.md)。

<a id="持久化与动作时序"></a>
<a id="恢复状态与上下文"></a>
<a id="入口与主要配置"></a>

## 运行边界

模型负责语义选择，运行时负责结构、引用、执行资格与预算检查。SQLite 提交和设备副作用存在各自的执行边界，图树采集有各自的时间。回执和输入读回提供动作证据，业务完成仍需核对任务结果。基准评分独立于完成报告，验证条件见[评价体系](evaluation-design.zh-CN.md)。

<a id="hitl-评测"></a>

## 模块设计文档

| 核心能力／共享模块 | 独立详设 | 负责的内容 |
| --- | --- | --- |
| 长任务编排 | [详设](task-orchestration.zh-CN.md) | 阶段计划、角色转换、工具会话与预算 |
| 上下文与记忆 | [详设](memory-and-context.zh-CN.md) | 角色上下文、笔记、来源摘要、压缩与回查 |
| Computer Use Runtime | [详设](computer-use-runtime.zh-CN.md) | 设备协议、目标授权、执行方式与平台能力 |
| 观测与执行一致性 | [详设](observation-execution-consistency.zh-CN.md) | 异步图树、动态序列、目标／输入校验与回执时序 |
| 技能复用 | [详设](skill-delivery.zh-CN.md) | 目录、应用／设备作用域与按角色渐进交付 |
| Skills 自学习 | [详设](skill-evolution.zh-CN.md) | 轨迹取证、候选审查、配对回归与版本发布 |
| GUI 脚本 | [详设](gui-script-design.zh-CN.md) | 录制、图树混合定位、校验回放和有界接管 |
| 双向 HITL | [详设](hitl-design.zh-CN.md) | 提问续接、回复桥接、用户介入与在途并发 |
| 暂停与异常恢复 | [详设](crash-recovery.zh-CN.md) | 安全检查点、T1/T2/T3、输入隔离、unknown 与上下文重建 |
| 可观测性 | [详设](observability.zh-CN.md) | Trace 关联、Console、只读预览与指标定义 |
| 评价体系 | [详设](evaluation-design.zh-CN.md) | 独立评分、基准接入、对照与成本／收益口径 |
| Session 与存储 | [详设](session-storage.zh-CN.md) | SQLite、文件、内存、版本引用、原子发布与清理 |

支撑模块与操作指南：

- 助手接入：[MCP 安装与控制](local-mcp.zh-CN.md)；模型路由：[部署配置](deployment.zh-CN.md#model-routing)。
- 采集连接：[scrcpy 通路](scrcpy-observation.md)、[Collector 安装](accessibility-collector-setup.zh-CN.md)。
- 进程部署：[进程拓扑](processes.zh-CN.md)、[部署指南](deployment.zh-CN.md)。
- 操作与复现：[HITL 使用](hitl.zh-CN.md)、[技能编写](../skills/README.zh-CN.md)、[评测运行](evaluation.zh-CN.md)。
- 方案理由：[设计取舍索引](design-decisions.zh-CN.md)；历史证据从各详设进入，不重复维护当前设计。

## 代码映射

| 边界 | 主要实现 |
| --- | --- |
| Harness：运行时与角色循环 | [runtime.py](../agent/runtime.py)、[revisable/orchestrator.py](../agent/revisable/orchestrator.py)、[roles.py](../agent/revisable/roles.py) |
| Harness：工具与决策 | [session.py](../agent/session.py)、[revisable/session.py](../agent/revisable/session.py)、[revisable/tools.py](../agent/revisable/tools.py) |
| Harness：上下文与检索 | [recall.py](../agent/revisable/recall.py)、[context_projection.py](../agent/context_projection.py) |
| Harness：技能管理 | [agent/skills/](../agent/skills/)、[pending.py](../agent/skills/pending.py)；内容位于 [skills/](../skills/) |
| Skills 学习、审查与回归作业 | [learning.py](../agent/skills/learning.py)、[analysis_session.py](../agent/skills/analysis_session.py)、[version_audit.py](../agent/skills/version_audit.py)、[skill_loop_jobs.py](../control_api/skill_loop_jobs.py) |
| GUI 脚本生成与回放 | [script_generation_jobs.py](../agent/skills/script_generation_jobs.py)、[script_schema.py](../agent/skills/script_schema.py)、[script_runner.py](../agent/skills/script_runner.py) |
| Harness：动作与输入控制 | [action_observation.py](../agent/action_observation.py)、[targeted_input.py](../agent/targeted_input.py) |
| 设备发现、绑定和工厂 | [pool.py](../driver/pool.py)、[factory.py](../driver/factory.py)、[desktop_target.py](../driver/desktop_target.py) |
| 手机采集和输入 | [android.py](../driver/android.py)、[ios.py](../driver/ios.py)、[scrcpy_observation.py](../driver/scrcpy_observation.py) |
| 原生桌面与后台窗口 | [native_desktop.py](../driver/native_desktop.py)、[cua_desktop.py](../driver/cua_desktop.py) |
| Harness：模型路由 | [llm_gateway.py](../shared/llm_gateway.py)、[model_router.py](../shared/model_router.py) |
| Session：记录与产物 | [store.py](../agent/revisable/store.py)、[db.py](../shared/db.py)、[artifacts.py](../shared/artifacts.py) |
| Console 与运行时承载 | [control_api/](../control_api/)、[web/](../web/) |
| 基准评测接入 | [评测运行指南](evaluation.zh-CN.md)、[evaluation/](../evaluation/) |
