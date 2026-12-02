# Windows、macOS 和 Linux 原生桌面接入

本机 ClickClick 可以同时列出桌面目标、Android 和 iPhone。默认原生桌面目标绑定当前登录用户下配置的窗口。Windows 另有整桌面执行范围，三种桌面平台均可配置 Cua 后台窗口。Windows 使用 UI Automation 3、Win32 截图和键鼠。macOS 14 及以上使用 AXUIElement、ScreenCaptureKit 和 CGEvent。Linux 原生驱动在 X11 会话中读取窗口可见像素，通过 XTEST 注入键鼠，并通过可选的 AT-SPI 获取辅助功能树。 [Computer Use Runtime 详设](computer-use-runtime.zh-CN.md)

## 启用和诊断

源代码运行使用本地驱动模式，在 `.env` 中清空 `CLICKCLICK_DRIVER_URL` 和 `CLICKCLICK_DRIVER_URLS_JSON`。Windows 在仓库运行 `python -m pip install -e ".[desktop]"` 安装 UI Automation 依赖。

```dotenv
CLICKCLICK_DESKTOP_CONTROL_ENABLED=true
CLICKCLICK_DESKTOP_TARGET_APP=notepad.exe
# CLICKCLICK_DESKTOP_TARGET_TITLE=目标窗口的完整标题
```

macOS 把应用换成 bundle ID，例如 `com.apple.TextEdit`。从源码运行时，在 macOS 编译并签名辅助程序。

```sh
mkdir -p tools/native-desktop
xcrun swiftc -parse-as-library -O -target "$(uname -m)-apple-macosx14.0" driver/native/macos/ClickClickDesktop.swift -o tools/native-desktop/ClickClickDesktop
codesign --force --sign - --identifier com.clickclick.desktop-helper tools/native-desktop/ClickClickDesktop
```

桌面安装版在安装目录的 `data/desktop-target.json` 写入配置并重启后端。目标应用或窗口标题可按上述规则填写。

Windows 整桌面授权可以设置 `CLICKCLICK_DESKTOP_SCOPE=display`。安装版可在同一配置文件设为 `{"enabled": true, "scope": "display"}`。该权限覆盖当前 Windows 登录会话中的可见桌面和所有显示器，锁屏或切换到安全桌面时会停止采集和输入。任务仍选择 `desktop:windows`，任务描述直接填写要做的事。默认的 `window` 模式绑定配置中的应用窗口。

```json
{
  "enabled": true,
  "target_app": "notepad.exe",
  "focus_wait_s": 8
}
```

打开目标窗口后，用 `clickclick desktop doctor` 查看已配置目标是否就绪。源码运行用 `python -m driver.desktop_setup doctor`。macOS 如缺少屏幕录制或辅助功能权限，运行 `clickclick desktop request-access` 并在系统设置完成授权。辅助程序随安装包构建。

### Linux 源码运行

在安装了兼容窗口管理器的本机 Xorg 会话里运行。Ubuntu 登录界面可选择 Ubuntu on Xorg。ClickClick 和目标窗口需要处在同一图形会话和进程命名空间。原生 Linux 驱动要求标准 24 位 TrueColor 画面及 XTEST、X-Resource 扩展，原生 Wayland 会话尚未接入。

使用 Python 3.11 或更新版本运行 ClickClick。Ubuntu 的系统 Python 通过 `python3-pyatspi` 提供可选的辅助功能树。

```sh
sudo apt install python3-pyatspi at-spi2-core
python -m pip install -e ".[desktop]"
```

将 `CLICKCLICK_DESKTOP_TARGET_APP` 设为目标进程的可执行文件名，例如 `mousepad`。打开应用并切到前台，然后在同一会话运行 `python -m driver.desktop_setup doctor`。单独运行桌面任务时可设 `CLICKCLICK_PLATFORM=linux`。同时使用安卓时保留默认平台配置，并在 Console 选中 `desktop:linux`。

## 执行任务

Console 中显式选择 `desktop:windows`、`desktop:macos` 或 `desktop:linux`。通过 MCP 提交时在 `device_ids` 里指定它。窗口模式提交后把目标窗口切到前台，默认有 8 秒切换时间。任务开始时会绑定这个窗口实例，窗口名变化时仍按原实例识别。整桌面模式绑定 Windows 登录会话，可以切换应用。焦点或几何变化会使旧动作失效，后续操作使用新观测。

动作按后端能力开放，常用能力包括点击、滚动、拖动、键盘与聚焦字段输入。Linux 多语言输入可使用临时 X11 选区或兼容的辅助功能插入路径。用户剪贴板已被占用时会保留原内容，能验证编辑器及焦点时可尝试插入。截图按任务绑定的窗口或显示会话校验，缺树时可用经校验的截图。Windows 提权窗口和安全桌面由用户操作。暂停与恢复使用共享检查点，进程崩溃后的接管还依赖具体后端及工作区的恢复能力。

任务运行期间可以从控制台打开只读预览。Windows 和 Linux 共用定时截图的采样逻辑，macOS 通过 ScreenCaptureKit 的 SCStream 采集窗口变化。多帧观测使用同一目标的连续帧或按能力采样，只有通过校验的末帧可作为下一步动作依据。原生 Linux 和 macOS 当前按窗口绑定，Windows 可选择已授权的原生整桌面。

## 多设备和 Cua 后台窗口

默认使用当前设备发现方式。控制台同时接本机和远程设备时，设置 `CLICKCLICK_DRIVER_INCLUDE_LOCAL=true`，并通过 `CLICKCLICK_DRIVER_URLS_JSON` 配置远程驱动节点。旧的本地序列号和远程 `hub/serial` 键可继续使用。

- 每台电脑或 VM 配置唯一的 `CLICKCLICK_DESKTOP_DEVICE_ID`。同一桌面的不同路径使用同一个 ID 和 ClickClick 数据目录，共用输入锁。Windows、macOS 和 Linux 都可按原生窗口方式接入。原生整屏仍按已有平台支持范围配置。
- 导出桌面时，在拥有目标桌面会话的机器上设置 `CLICKCLICK_DESKTOP_EXPORT_ENABLED=true`，并让 `clickclick-driver` 监听环回地址。控制端通过受信任的隧道访问端口。远程节点配置示例为 `[{"id":"office","url":"http://127.0.0.1:18765","desktop_id":"office-win"}]`。其中 `desktop_id` 需与目标机的设备 ID 一致。
- Cua 可选项使用目标机上已安装的 Cua Driver 和 ClickClick 的 `mcp` 依赖。填写 `CLICKCLICK_DESKTOP_CUA_PATH` 的绝对路径、`CLICKCLICK_DESKTOP_CUA_APP` 的应用显示名和 `CLICKCLICK_DESKTOP_CUA_TITLE` 的准确窗口标题。Console 会在同一台设备下面列出 Cua 和原生目标。当前开放截图和可用树、点击及单行输入。Windows 标准 Win32 Edit 已验证后台选中、中文插入及原文字保留。应用或窗口系统拒绝后台动作时返回纠偏反馈。
- 远程桌面导出提供 GUI 操作。Windows、macOS 本机文件与命令通过 Harness 的权限 Hook 和授权工作区使用。按能力保留动作结果未知及重新观测的路径，远程桌面 RPC 当前未开放持久接管。

[Cua Driver 的平台能力和限制](https://cua.ai/docs/cua-driver/concepts/platform-support)
