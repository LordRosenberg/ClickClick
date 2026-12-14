<div align="center">

# ClickClick

**在对话中派发任务，让 AI 助手操作手机和桌面应用。**

开源 Computer Use Agent · 实时交互与调整 · 执行轨迹复盘 · 脚本生成、回放与自愈 · Skills 自学习

**支持的执行平台** · Android · iOS · Windows · macOS · Linux

[下载安装](https://github.com/LordRosenberg/ClickClick/releases) · [快速开始](#快速开始) · [看看演示](#效果演示) · [基准评测](#基准评测) · [架构](#架构) · [English](README.en.md)

[![MobileWorld GUI-only](https://img.shields.io/badge/MobileWorld%20GUI--only-95.73%25%20%28112%2F117%29-14866d)](https://lordrosenberg.github.io/ClickClick/mobileworld/)
[![MobileWorld User-Int.](https://img.shields.io/badge/MobileWorld%20HITL-77.27%25%20%2834%2F44%29-14866d)](https://lordrosenberg.github.io/ClickClick/mobileworld/?category=hitl#explore)
[![AndroidWorld](https://img.shields.io/badge/AndroidWorld-99.14%25%20%28115%2F116%29-14866d)](https://lordrosenberg.github.io/ClickClick/androidworld/)
[![OSWorld](https://img.shields.io/badge/OSWorld-92.60%25%20%28360%20tasks%29-14866d)](https://lordrosenberg.github.io/ClickClick/osworld/)
[![Python](https://img.shields.io/badge/Python-%3E%3D3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License](https://img.shields.io/badge/License-Apache--2.0-green)](LICENSE)

</div>

![ClickClick 工作台中的任务对话、执行轨迹与设备画面](docs/assets/clickclick-workbench.png)

## 效果演示

| 核对团队进度<br>汇报项目风险 | 对照日历<br>处理预订冲突 | 归档旧文件<br>邮件发送清单 |
| --- | --- | --- |
| [![核对团队进度并汇报项目风险](docs/assets/demos/mobileworld/project-risk-matrix.gif)](docs/assets/demos/mobileworld/project-risk-matrix.mp4) | [![对照日历处理资源预订冲突](docs/assets/demos/mobileworld/resource-conflicts.gif)](docs/assets/demos/mobileworld/resource-conflicts.mp4) | [![筛选和归档旧文件并发送清单](docs/assets/demos/mobileworld/archive-old-files.gif)](docs/assets/demos/mobileworld/archive-old-files.mp4) |
| 区分正常、有风险和已卡住的事项。 | 无冲突就创建预订，有冲突就私信申请人，再邮件汇总。 | 筛出一年以上的文件，压缩归档后删除原件。 |

**项目风险演示的示例指令**

> 对照三个团队的群聊和日历里程碑，给项目经理发风险报告，为卡住的事项安排跟进，并在项目群汇总。

点击动图观看完整任务。 [更多录屏和任务指令](docs/demos.md)

## 基准评测

| 基准 | 成绩 | 详情 |
| --- | ---: | --- |
| AndroidWorld | **99.14%**（115/116） | [逐题成绩](https://lordrosenberg.github.io/ClickClick/androidworld/) |
| MobileWorld · 纯 GUI | **95.73%**（112/117） | [澄清版逐题成绩](https://lordrosenberg.github.io/ClickClick/mobileworld/) |
| MobileWorld · 人机交互 | **77.27%**（34/44） | [交互任务成绩](https://lordrosenberg.github.io/ClickClick/mobileworld/?category=hitl#explore) |
| OSWorld · 桌面 | **92.60%**（360 道题，含部分得分） | [逐题成绩和轨迹](https://lordrosenberg.github.io/ClickClick/osworld/) · [计分口径](docs/osworld-results.zh-CN.md) |


## 你可以用它做什么

- **在对话里交办跨 App 任务。** 通过 MCP 接入电脑上的 AI 助手，也可以直接在 Console 发起任务。
- **边看边调整。** 随时查看设备画面和执行步骤，回答 Agent 的问题，或在任务跑到一半时补充要求。也可以暂停、恢复或取消。 [任务控制](docs/hitl.zh-CN.md)
- **把跑过的流程留作下次回放。** 发起单 Android App 任务前勾选「录制脚本」，可从成功轨迹生成控件树和截图混用的脚本。回放会检查目标和结果，遇到支持的异常可由 Agent 接管。 [GUI 脚本详设](docs/gui-script-design.zh-CN.md)
- **把有效经验留给下次。** 在任务详情发起「Skills 自学习」，让 ClickClick 验证并保留可复用的改进。 [Skills 自学习详设](docs/skill-evolution.zh-CN.md)

<a id="通过-mcp-接入-pc-端-ai-助手"></a>
<a id="部署"></a>
<a id="deployment"></a>
<a id="quick-start"></a>

## 快速开始

1. [下载 Windows 或 macOS 安装器](https://github.com/LordRosenberg/ClickClick/releases)，也可以[让本地助手安装](docs/desktop-setup.zh-CN.md#两种首次安装入口)或[从源码启动](docs/deployment.zh-CN.md)。
2. 在 Console 配置模型，接入并选择任务的执行目标。 [Android 接入](docs/desktop-setup.zh-CN.md) · [iOS 接入](docs/ios-setup.zh-CN.md) · [桌面接入](docs/native-desktop-setup.zh-CN.md)
3. 在 Console 发起任务，或[通过 MCP 接入电脑上的助手](docs/local-mcp.zh-CN.md)。 [任务示例](docs/task-examples.zh-CN.md)

## 架构

Android、iOS 和桌面任务共用一套 Agent Harness。Harness 内的 Computer Use Runtime 通过 `DeviceDriver` 接口观测已绑定的设备、派发动作并复核结果。各基准评测复用同一套 Harness，并负责环境准备与独立评分。 [架构与详设索引](docs/architecture.zh-CN.md) · [Runtime 与平台支持](docs/computer-use-runtime.zh-CN.md)

![ClickClick 系统架构，展示共享 Harness、内部的 Computer Use Runtime 和设备路由边界](docs/assets/clickclick-architecture.zh-CN.svg)

## 文档导航

| 主题 | 文档 |
| --- | --- |
| 系统设计 | [架构与详设索引](docs/architecture.zh-CN.md) · [技术概览](docs/reliability-design.zh-CN.md) · [设计取舍](docs/design-decisions.zh-CN.md) |
| Skills 自学习 | [学习、回归与发布](docs/skill-evolution.zh-CN.md) |
| GUI 脚本 | [录制、回放与接管](docs/gui-script-design.zh-CN.md) |
| 接入与排查 | [MCP 接入](docs/local-mcp.zh-CN.md) · [可观测性](docs/observability.zh-CN.md) |
| 评测与复现 | [评价体系](docs/evaluation-design.zh-CN.md) · [评测复现](docs/evaluation.zh-CN.md) |
| 编写 Skill | [Skill 编写指南](skills/README.zh-CN.md) |

[Apache 2.0](LICENSE) · [第三方许可证](THIRD_PARTY_NOTICES.md)

## 项目趋势

<a href="https://www.star-history.com/?repos=LordRosenberg%2FClickClick&amp;type=date&amp;legend=top-left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=LordRosenberg/ClickClick&amp;type=date&amp;theme=dark&amp;legend=top-left" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=LordRosenberg/ClickClick&amp;type=date&amp;legend=top-left" />
    <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=LordRosenberg/ClickClick&amp;type=date&amp;legend=top-left" />
  </picture>
</a>

<a href="https://github.com/LordRosenberg/ClickClick/releases">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/LordRosenberg/ClickClick/codex/androidworld-gallery/stats/installer-downloads-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/LordRosenberg/ClickClick/codex/androidworld-gallery/stats/installer-downloads.svg" />
    <img alt="ClickClick installer downloads" src="https://raw.githubusercontent.com/LordRosenberg/ClickClick/codex/androidworld-gallery/stats/installer-downloads.svg" />
  </picture>
</a>
