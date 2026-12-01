# ClickClick 0.3.4

Inspect the evidence behind a recorded step and keep one-time interruptions out of reusable scripts.

- The task workbench shows task history, role and tool details, diagnostics, Skill learning, and script activity together. Select a recorded or replayed script step to compare its saved before and after screenshots side by side. The workbench identifies missing frames.
- Script recording can preserve a successful request while skipping one-time updates, dialogs, and follow-ups that only recover an interrupted result. The compiler checks the retained path against the recorded evidence. A path that skips interruptions is saved as a draft awaiting verification.
- The desktop service warms up the model gateway in the background to reduce first-request startup work.

Downloads are available for Windows x86_64, macOS Apple Silicon, and macOS Intel. Verify the installer against its accompanying SHA-256 file. The macOS packages are unsigned and unnotarized. Gatekeeper may prevent them from opening. [Desktop installation guide](https://github.com/LordRosenberg/ClickClick/blob/desktop-v0.3.4/docs/desktop-setup.zh-CN.md)

---

## 工作台与脚本录制

- 工作台集中展示任务历史、角色与工具调用详情、诊断、Skill 学习和脚本活动。点击录制或回放步骤，可并排查看已保存的操作前后截图。缺失的画面会有提示。
- 脚本录制可以识别一次性升级、弹窗和为补救中断而产生的追问，结合轨迹保留原始请求和必要步骤。省略异常路径后生成的脚本保存为待验证草稿。
- 桌面服务在后台预热模型网关，减少首次请求的启动开销。

提供 Windows x86_64、macOS Apple Silicon 和 macOS Intel 安装器及对应的 SHA-256 文件。macOS 安装包未签名、未公证，可能被 Gatekeeper 阻止打开。[桌面安装指南](https://github.com/LordRosenberg/ClickClick/blob/desktop-v0.3.4/docs/desktop-setup.zh-CN.md)
