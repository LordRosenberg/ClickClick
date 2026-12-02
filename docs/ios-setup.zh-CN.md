# iPhone 接入：Windows / macOS，go-ios + WDA

本实现通过 `DeviceDriver` 接入共享 Computer Use Runtime，复用 Normalizer、ObservationBuilder、Agent 角色编排、动作观测事务与 Session。iOS 驱动负责原生采集、点坐标换算、动作派发和连接生命周期。无需 Appium、用户 Node.js 或 Go 编译环境。 [Computer Use Runtime 详设](computer-use-runtime.zh-CN.md)

**验证范围：当前为离线 mock HTTP / subprocess 合同测试，Windows/macOS 真机验收均待完成。** 首轮目标为最新稳定版 iOS；具体版本由设备连接后读取，不要求用户手动查找。旧系统作为后续兼容矩阵，不能从最新版通过推导为所有版本兼容。设备、iOS、Xcode、WDA、go-ios 版本及二进制 SHA256 应随验收记录。

## 一次性准备（由用户操作）

1. 使用数据线连接 iPhone，解锁并点击“信任此电脑”。Windows 需要 Apple 提供的设备驱动；先确认系统能识别手机。
2. 在手机“设置 → 隐私与安全性 → 开发者模式”启用 Developer Mode，按系统提示重启并确认。若菜单尚未出现，先在 Mac 的 Xcode Devices and Simulators 中配对手机。
3. 准备**已签名的 WebDriverAgentRunner**。WDA 是开源 XCTest 测试运行器，ClickClick 直接使用它的 HTTP 接口。[WebDriverAgent 源码](https://github.com/appium/appium-ios/tree/main/packages/webdriveragent)
4. 首选在 Mac 安装与手机系统兼容的 Xcode，打开 WDA 工程；Xcode Settings → Accounts 中自行登录 Apple 账号，为 runner 选择 Personal Team 或已有开发团队、配置唯一 Bundle ID，并以连接的真机为 destination 执行 runner 的 Test。处理 Xcode 提示的签名/设备注册问题。免费账号可做个人设备开发测试，但 WDA 的实际签名、嵌套 XCTest 与有效期需要现场确认；**先尝试 Personal Team，不必先购买会员**。免费签名通常需要定期重新部署。参见 [Apple 会员比较](https://developer.apple.com/support/compare-memberships/) 和 [在设备运行应用](https://developer.apple.com/documentation/xcode/running-your-app-in-simulator-or-on-a-device)。
5. 根据手机/Xcode 提示信任开发者证书、允许测试自动化。保持设备解锁。ClickClick 不会自动输入锁屏密码、启用安全设置或替用户登录 Apple。

Windows 日常运行不要求 Mac 在线；首次构建签名可在现有 Mac 上完成。需要在 Windows 安装时，应使用包含已正确签名嵌套 XCTest 的 runner IPA/app，不能只重签外层应用。不要把 Apple 密码、P12 私钥、描述文件或配对记录放入仓库、任务提示或反馈消息。纯 Windows 签名链本次不做账号登录封装；用户已有 Mac 时优先使用 Xcode。

## go-ios 二进制

使用 [go-ios](https://github.com/danielpaulus/go-ios) 对应主机架构的发布二进制。源代码部署将其放在 `tools/go-ios/ios.exe`（Windows）或 `tools/go-ios/ios`（macOS），或在 ClickClick 配置中设置 `CLICKCLICK_IOS_GO_IOS_PATH` 的绝对路径。macOS 需要可执行权限。

打包者可使用 `scripts/build_desktop.py --go-ios <binary> --go-ios-version <exact-version> --go-ios-sha256 <digest>` 将指定版本随安装包带上，二进制旁须提供对应上游 `LICENSE`；不提供这些参数时 iOS 工具为可选缺失状态。版本和摘要必须匹配，不自动追随 latest，不包含用户签名资料。实际运行应核对该版本支持下面的 `runwda` 与 per-device tunnel 参数；未经过实机验收的版本不能称为兼容。

也可以用 `--bundle-go-ios` 打包构建脚本固定的 go-ios 版本，由脚本验证发布压缩包的 SHA-256。桌面构建工作流提供 `bundle_go_ios` 选项，正式构建可通过仓库变量 `CLICKCLICK_BUNDLE_GO_IOS` 启用。

在源代码环境使用 ClickClick Python 环境运行（安装为 Python 包后也提供 `clickclick-ios`）：

```text
python -m driver.ios_setup --go-ios <absolute-ios-binary> doctor
python -m driver.ios_setup --go-ios <absolute-ios-binary> install-runner --udid <udid> --signed-runner <signed-ipa-or-app>
```

桌面安装版使用 `clickclick ios`，其参数与 `python -m driver.ios_setup` 相同。

`doctor` 只检查版本和连接；加上 `--udid <udid>` 后按目标手机只读检查设备、Developer Mode 和应用清单。`install-runner` 必须由用户显式执行，只安装已签名成品，不负责签名。不要使用 go-ios 名为 `prepare` 的设备监督/抹除命令。

## 两种连接方式

### Attach：优先用于首次验收

Mac 可用 Xcode Test 启动已签名的 WDA。然后用 ClickClick 的 USB 转发命令为这台 iPhone 创建本机地址，保持命令运行：

```text
clickclick ios forward --udid <udid>
```

命令通过 WDA 的只读 `/status` 检查后输出 `wda_url`。默认使用系统分配端口，也可以传入 `--port <host-port>`。转发只监听 `127.0.0.1`，连接按 USB 设备的 UDID 绑定。Windows 也可以用下文的 `start` 命令先启动已安装的 runner。

源代码部署按 UDID 设置命令输出的独立地址：

```text
CLICKCLICK_IOS_WDA_URLS_JSON={"<udid>":"http://127.0.0.1:<host-port>"}
```

桌面安装版在安装目录的 `data/ios.json` 保存以下配置，然后重启 ClickClick：

```json
{
  "enabled": true,
  "go_ios_path": "<go-ios 的绝对路径>",
  "wda_urls": {
    "<udid>": "http://127.0.0.1:<host-port>"
  }
}
```

已使用随包二进制时可省略 `go_ios_path`。每个 UDID 使用独立本机端口。Attach 模式只释放当前 ClickClick 创建的 WDA 会话。WDA 只有一个活跃会话，请给 ClickClick 使用专用端点。

Attach 模式需要连续画面时，在另一个终端启动同一台 iPhone 的 MJPEG 转发。

```text
clickclick ios forward --udid <udid> --mjpeg
```

把输出的 `mjpeg_url` 按同一个 UDID 填入 `CLICKCLICK_IOS_MJPEG_URLS_JSON`。桌面安装版在 `data/ios.json` 使用与 `wda_urls` 同结构的 `mjpeg_urls`。两条转发使用独立的本机端口。托管模式由 ClickClick 按需转发该设备的 WDA MJPEG，任务结束时关闭连接。MJPEG 帧记录主机收到画面的时间，末帧点击依据仍来自经过对齐检查的 WDA 单张截图。[WDA MJPEG 文档](https://github.com/appium/appium-xcuitest-driver/blob/master/docs/guides/mjpeg.md)

### ClickClick 管理进程

已安装 runner 后，使用实际签名成品的 bundle ID / runner ID / XCTest 配置名启动，不要照抄猜测的名称：

```text
python -m driver.ios_setup --go-ios <absolute-ios-binary> start --udid <udid> --bundle-id <bundle-id> --runner-id <runner-bundle-id> --xctest <xctest-config-name>
```

进程打印已就绪的 WDA URL。保持窗口运行并将地址填入上述配置，Ctrl+C 释放该命令创建的资源。托管模式通过 go-ios 启动该 UDID 的 userspace tunnel 和 runner，由 ClickClick 自己建立回环 USB 转发。若当前主机还需准备开发镜像或系统权限，按 go-ios 官方说明完成后再接入。配对记录保存在本机数据目录。

源代码部署可配置 `CLICKCLICK_IOS_WDA_BUNDLE_ID`、`CLICKCLICK_IOS_WDA_RUNNER_ID` 和 `CLICKCLICK_IOS_WDA_XCTEST`。桌面安装版在 `data/ios.json` 使用 `wda_bundle_id`、`wda_runner_id` 和 `wda_xctest`。托管模式在任务开始时启动运行器，任务结束时释放。后台设备检查只做发现与只读诊断。

## Agent 和 Console

设备键为 `ios:<udid>`；原 Android bare serial 与远程 `hub/serial` 保持兼容。默认本地池同时发现 Android 和 iPhone；`CLICKCLICK_IOS_ENABLED=false` 可关闭 Android 模式下的 iPhone 自动发现。`platform=ios` 只枚举 iPhone。HTTP RPC 仍走相同方法。

混合模式下 iPhone 探测在后台运行，Android 设备列表和任务提交可以先返回。探测完成后，设备列表会显示两个平台。MCP 自动选机时只将 WDA 已就绪或已配置托管启动的 iPhone 计入候选。如果多个设备均可选，请显式指定设备。Console 可以分别给 Android 和 iPhone 提交任务。

支持截图、树、坐标点击/双击/长按、滑动/滚动/拖动、前台已聚焦字段输入与替换、启动已安装 bundle、Home、Enter/Delete、等待。系统 Back、Android 专用键和长按后拖动暂不支持；capabilities 通过已有角色上下文上送，派发前拒绝。无文本内容匹配重试，HTTP 响应丢失不重放动作；clear 成功但 type 失败会保留部分派发阶段记录。

WDA 原生树使用 point，Agent 使用原始截图像素。适配器按实测截图大小和 WDA 窗口大小换算，并在派发前复核画面的应用实例、方向和尺寸。WDA 默认 JSON 缺少独立的树归属证据，当前使用**非索引树 + 图**。树超时或不可用时，只要截图、目标应用和坐标仍可确认，就会交付纯截图观测。WDA 会话失效后重新观测，已提交过的动作保留原回执。

托管模式中，进程恢复会确认对应 iPhone 仍通过 USB 连接，并隔离旧执行，再启动临时 WDA 会话获取新观测。临时会话释放后才将任务重新排队，继续执行时会绑定新会话和画面。远程 Driver 需要支持 iOS 会话代次校验，旧请求无法关闭新代次的会话。

Console 提供历史任务截图和 Timeline。托管模式或已配置 MJPEG 转发的 Attach 模式可以预览活动任务的画面，预览与多帧观测共用采集。iOS 别名和学习缓存按平台保存。内置 Safari 和设置可通过别名打开，其他应用可通过已安装应用检索和用户显式选择学习。

## 真机验收清单（需要用户配合）

分别在 Windows 与 macOS 记录：系统/工具版本、信任与开发模式、启动状态、同一画面的树与截图、竖屏/横屏点像素对齐、点击/双击/长按/滚动/拖动、中文输入/替换、Home/应用启动、树失败降级、锁屏/断线/重连、任务结束自有进程清理、只读 readiness 不改设置、Android + iPhone 同时独立执行。先使用无账户/无支付的测试页面。

记录每次观测与动作后观测耗时；mock 测试不能证明真机性能、签名有效性或 macOS 兼容。失败时保留脱敏错误类型、版本、阶段和时间，反馈中不包含账号密码、签名私钥或完整配对记录。
