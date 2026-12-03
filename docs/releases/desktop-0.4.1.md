# ClickClick 0.4.1

ClickClick can now run tasks on phones and desktops through a shared Computer Use Runtime.

- **Connect multiple devices.** Console can list Android, iPhone, Windows, macOS and Linux targets together. Tasks on separate devices can run in parallel. iPhone support is experimental and requires a signed WebDriverAgent. Linux X11 uses source setup.
- **Operate desktop apps.** Windows supports an authorized desktop session or a selected window. macOS and Linux X11 support selected windows. Cua adds optional background interaction for supported windows. Local Windows and macOS tasks can use file and command tools in authorized workspaces.
- **Follow and replay tasks.** Supported devices share live preview and temporal observations. Android script drafts can be tried on a connected device, regenerated from the recording, and reviewed in replay history. The Skills tab brings together learning mode, budget and permissions.

A fresh installation can use the Windows x64, macOS Apple Silicon or macOS Intel package. macOS installers are unsigned and unnotarized. [Platform support and setup](../computer-use-runtime.md)

---

## 多平台 Computer Use

ClickClick 通过统一的 Computer Use Runtime 在手机和桌面上运行任务。

- **同时接入多台设备。** Console 可同时列出 Android、iPhone、Windows、macOS 和 Linux，不同设备的任务可并行。iPhone 接入仍为实验性功能，需要已签名的 WebDriverAgent。Linux X11 通过源码部署接入。
- **操作桌面应用。** Windows 支持授权整桌面或指定窗口，macOS 和 Linux X11 支持指定窗口。可选的 Cua 后端支持部分窗口的后台操作。本机 Windows 和 macOS 任务可在授权工作区使用文件和命令工具。
- **查看轨迹和试跑脚本。** 支持的设备共用实时预览和多帧观测。Android 可将脚本草稿交给已连接设备试跑，也可基于原录制重新生成草稿并查看回放记录。Skills 学习页集中展示学习方式、预算和授权。

提供 Windows x64、macOS Apple Silicon 和 macOS Intel 安装包。macOS 安装包未签名、未公证。 [平台支持与接入](../computer-use-runtime.zh-CN.md)
