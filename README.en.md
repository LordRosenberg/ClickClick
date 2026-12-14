<div align="center">

# ClickClick

**Delegate tasks from chat and let your AI assistant operate mobile and desktop apps.**

Open-source computer use agent · Live interaction and steering · Execution trace review · Script generation, replay and recovery · Skill self-learning

**Supported targets** · Android · iOS · Windows · macOS · Linux

[Download ClickClick](https://github.com/LordRosenberg/ClickClick/releases) · [Quick start](#quick-start) · [Demos](#see-it-in-action) · [Benchmarks](#benchmarks) · [Architecture](#architecture) · [中文](README.md)

[![MobileWorld GUI-only](https://img.shields.io/badge/MobileWorld%20GUI--only-95.73%25%20%28112%2F117%29-14866d)](https://lordrosenberg.github.io/ClickClick/mobileworld/)
[![MobileWorld User-Int.](https://img.shields.io/badge/MobileWorld%20HITL-77.27%25%20%2834%2F44%29-14866d)](https://lordrosenberg.github.io/ClickClick/mobileworld/?category=hitl#explore)
[![AndroidWorld](https://img.shields.io/badge/AndroidWorld-99.14%25%20%28115%2F116%29-14866d)](https://lordrosenberg.github.io/ClickClick/androidworld/)
[![OSWorld](https://img.shields.io/badge/OSWorld-92.60%25%20%28360%20tasks%29-14866d)](https://lordrosenberg.github.io/ClickClick/osworld/)
[![Python](https://img.shields.io/badge/Python-%3E%3D3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License](https://img.shields.io/badge/License-Apache--2.0-green)](LICENSE)

</div>

![ClickClick workbench showing the task conversation, execution trace and device screen](docs/assets/clickclick-workbench.png)

## See it in action

| Assess project risk | Resolve booking conflicts | Archive old files |
| --- | --- | --- |
| [![Reconcile team progress and report project risks](docs/assets/demos/mobileworld/project-risk-matrix.gif)](docs/assets/demos/mobileworld/project-risk-matrix.mp4) | [![Check resource requests for calendar conflicts](docs/assets/demos/mobileworld/resource-conflicts.gif)](docs/assets/demos/mobileworld/resource-conflicts.mp4) | [![Select and archive old files and email the list](docs/assets/demos/mobileworld/archive-old-files.gif)](docs/assets/demos/mobileworld/archive-old-files.mp4) |
| Classify items as on track, at risk or blocked. | Book free slots, message requesters about conflicts and email a summary. | Select files older than a year, zip them, remove the originals and email the list. |

**Example instruction for the project risk demo**

> Check three teams' chat updates against the calendar milestones and email a risk report to the project manager. Schedule follow-ups for blocked items and post the status counts in the project channel.

Click a preview to watch the complete task. [More recordings and task instructions](docs/demos.md)

## Benchmarks

| Benchmark | Result | Details |
| --- | ---: | --- |
| AndroidWorld | **99.14%** (115/116) | [Task results](https://lordrosenberg.github.io/ClickClick/androidworld/) |
| MobileWorld · GUI-only | **95.73%** (112/117) | [Clarified task results](https://lordrosenberg.github.io/ClickClick/mobileworld/) |
| MobileWorld · User interaction | **77.27%** (34/44) | [Interaction task results](https://lordrosenberg.github.io/ClickClick/mobileworld/?category=hitl#explore) |
| OSWorld · Desktop | **92.60%** (360 tasks, including partial credit) | [Task scores and trajectories](https://lordrosenberg.github.io/ClickClick/osworld/) · [Scoring notes](docs/osworld-results.md) |


## What you can do

- **Delegate from your chat.** Send tasks to a connected phone or desktop from an MCP-compatible assistant, or start them directly in Console.
- **See what is happening and steer the task.** Follow the screen and execution steps, answer questions, or change the instructions while a task runs. You can also pause, resume, and cancel. [Task controls](docs/hitl.md)
- **Replay a workflow you already ran.** Turn on **Record script** before a single-app Android task. From a successful run, ClickClick can draft a script with UI-tree and screenshot steps. Replay checks what is on screen and can hand a supported interruption to the agent before continuing. [GUI script design](docs/gui-script-design.md)
- **Keep what works for next time.** Run **Skills self-learning** from task details to test and save useful improvements for future tasks. [Skills self-learning](docs/skill-evolution.md)

<a id="connect-your-pc-ai-assistant-with-mcp"></a>
<a id="deployment"></a>

## Quick start

1. [Download the Windows or macOS installer](https://github.com/LordRosenberg/ClickClick/releases), or follow the [source setup](docs/deployment.md). You can also [ask a local assistant to install it](docs/local-mcp.md#let-a-local-assistant-install-it).
2. Configure a model in Console, then connect and select a task target. [Android setup](docs/local-mcp.md#desktop-setup) · [iOS setup (Chinese)](docs/ios-setup.zh-CN.md) · [Desktop setup (Chinese)](docs/native-desktop-setup.zh-CN.md)
3. Start a task in Console or [connect your PC assistant through MCP](docs/local-mcp.md#register-mcp). [Example tasks](docs/task-examples.md)

## Architecture

Android, iOS, and desktop tasks share one Agent Harness. Its Computer Use Runtime uses the `DeviceDriver` interface to observe a bound device, dispatch actions, and check the results. Benchmark runners use the same harness and handle environment setup and scoring. [Architecture and design index](docs/architecture.md) · [Runtime and platform support](docs/computer-use-runtime.md)

![ClickClick architecture showing the shared Harness, its Computer Use Runtime, and the device routing boundary](docs/assets/clickclick-architecture.svg)

## Documentation

| Topic | Guides |
| --- | --- |
| System design | [Architecture and design index](docs/architecture.md) · [Technical overview](docs/reliability-design.md) · [Design decisions](docs/design-decisions.md) |
| Skills self-learning | [Learning, regression and publication](docs/skill-evolution.md) |
| GUI script replay | [Recording, replay and recovery](docs/gui-script-design.md) |
| Setup and troubleshooting | [Setup and MCP](docs/local-mcp.md) · [Observability](docs/observability.md) |
| Evaluation | [Evaluation design](docs/evaluation-design.md) · [Benchmark reproduction](docs/evaluation.md) |
| Skill authoring | [Skill authoring guide](skills/README.md) |

[Apache 2.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)

## Project trends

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
