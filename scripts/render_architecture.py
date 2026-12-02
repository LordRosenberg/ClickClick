"""Regenerate the bilingual ClickClick architecture overview."""
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs/assets"
WIDTH, HEIGHT = 1600, 1348
INK, MUTED = "#263449", "#586575"
BLUE, GREEN, PURPLE = "#456B96", "#287568", "#80618E"
BLUE_BG, GREEN_BG, PURPLE_BG = "#F1F6FC", "#EFF7F3", "#F6F1F8"

ENGLISH = {
    "系统架构": "System architecture",
    "普通任务入口": "Standard task entry",
    "任务提交 · 状态与只读预览": "Task submission · status and read-only preview",
    "基准评测": "Benchmarks",
    "初态准备 · 模型与预算 · 独立评分": "Environment setup · models and budgets · independent scoring",
    "共享 Agent Harness": "Shared agent harness",
    "Reviewer · 按需": "Reviewer · on demand",
    "模型路由与上下文": "Model routing and context",
    "按角色选择模型，组装任务和历史": "Select models by role and assemble task context",
    "按应用、设备与阶段加载 Skills": "Load skills by application, device and stage",
    "工具与权限": "Tools and permissions",
    "按能力注册 GUI、文件与命令工具": "GUI, file and command tools by capability",
    "动作前校验 · 权限 Hook · HITL": "Pre-dispatch validation · permission hooks · HITL",
    "阶段推进与重规划": "Stage progression and replanning",
    "依据设备证据判断阶段进度": "Judge stage progress from device evidence",
    "按结果推进、重规划或复核": "Advance, replan or review based on results",
    "任务生命周期与恢复": "Task lifecycle and recovery",
    "预算 · 暂停 · 检查点": "Budgets · pause · checkpoints",
    "恢复时隔离旧执行": "Fence prior execution during recovery",
    "Session 与存储": "Session and storage",
    "任务状态 · 检查点": "Task state · checkpoints",
    "笔记 · 执行回执": "Notes · execution receipts",
    "产物": "Artifacts",
    "轨迹 · 截图 · UI 树": "Traces · screenshots · UI trees",
    "恢复清单 · Skill 快照": "Recovery manifests · skill snapshots",
    "内存中的运行副本": "In-memory runtime state",
    "角色会话 · 当前观测": "Role sessions · current observation",
    "运行缓存": "Runtime cache",
    "Computer Use Runtime · 设备交互": "Computer Use Runtime",
    "观测包": "Observation package",
    "新鲜截图 · 可选 UI 树": "Fresh pixels · optional UI tree",
    "SoM · 坐标映射 · 连续帧": "SoM · geometry · sequences",
    "动作派发与回执": "Action dispatch and receipts",
    "目标 · 坐标 · 焦点校验": "Target · coordinates · focus checks",
    "操作 ID · 执行日志 · 回执": "Operation ID · journal · receipt",
    "状态校验": "State verification",
    "回执 · 动作后观测": "Receipt and post-action state",
    "未知结果 · 重新观测再决策": "Unknown result · reobserve",
    "DeviceDriver 协议": "DeviceDriver interface",
    "执行目标与方式路由": "Execution target and mode routing",
    "评测可直接提供设备适配器": "Benchmarks can supply a device adapter directly",
    "执行目标": "Execution target",
    "DriverPool · 本机或远程设备，含已接入的独立 VM": "DriverPool · local or remote devices, including enrolled VMs",
    "任务启动时绑定一个授权目标": "Bind one authorized target when the task begins",
    "执行方式": "Execution mode",
    "手机原有驱动 · 原生桌面前台 · 可选 Cua 后台窗口": "Existing mobile driver · native desktop foreground · optional Cua window",
    "同一桌面的原生与后台入口共享输入锁": "Native and background routes share a desktop input lock",
    "设备后端": "Device backends",
    "scrcpy / ADB 截图": "scrcpy / ADB capture",
    "WDA 图、树与输入": "WDA capture and input",
    "可选 MJPEG 连续帧": "Optional MJPEG frames",
    "窗口或授权整屏": "Window or display",
    "原生窗口": "Native window",
    "X11 · 可选 AT-SPI": "X11 · optional AT-SPI",
    "桌面后台窗口": "Background window",
    "图树与定向输入": "Capture · scoped input",
    "Skills 自学习": "Skill self-learning",
    "任务轨迹 → 候选 → 独立审查": "Task evidence → candidate → independent review",
    "专用 Android 环境配对回归，按影响发布": "Paired Android regression · publication by impact",
    "GUI 脚本": "GUI scripts",
    "单 Android App · 按需录制、生成与复验": "Single Android app · record, draft and verify",
    "失败时支持有界接管，初态脚本可复用": "Bounded takeover on failure · reusable setup scripts",
}


def render_figure(language="en"):
    title, description = (
        ("ClickClick system architecture",
         "Standard tasks and benchmarks enter a shared agent harness with an internal Computer Use Runtime. "
         "Task binding selects the environment and an authorized execution backend. "
         "Durable records support task recovery, skill learning and GUI scripts.")
        if language == "en" else
        ("ClickClick 系统架构",
         "普通任务和基准评测共用 Agent Harness，其中 Computer Use Runtime 负责设备交互。"
         "任务绑定选定环境与授权后端，持久记录支持任务恢复、Skills 学习和 GUI 脚本。")
    )
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
        f'viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-labelledby="title desc">',
        f'<title id="title">{escape(title)}</title>',
        f'<desc id="desc">{escape(description)}</desc>',
        '<defs>',
    ]
    arrow_colors = {"control": INK, "evidence": GREEN, "optional": PURPLE}
    for name, color in arrow_colors.items():
        parts.append(
            f'<marker id="{name}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" '
            f'markerHeight="6" orient="auto-start-reverse"><path d="M0 1L9 5L0 9Z" fill="{color}"/></marker>'
        )
    parts += ['</defs>', f'<rect width="{WIDTH}" height="{HEIGHT}" fill="white"/>']

    def text(x, y, value, size=19, color=INK, weight=400):
        label = ENGLISH.get(value, value) if language == "en" else value
        parts.append(
            f'<text x="{x}" y="{y}" font-family="Segoe UI, Microsoft YaHei, Arial, sans-serif" '
            f'font-size="{size}" font-weight="{weight}" fill="{color}">{escape(label)}</text>'
        )

    def rect(x, y, width, height, color=BLUE, fill="white", dash=False):
        dash_attr = ' stroke-dasharray="6 5"' if dash else ""
        parts.append(
            f'<rect x="{x}" y="{y}" width="{width}" height="{height}" rx="10" fill="{fill}" '
            f'stroke="{color}" stroke-width="1.4"{dash_attr}/>'
        )

    def arrow(path, kind="control", both=False):
        marker_start = f' marker-start="url(#{kind})"' if both else ""
        dash = ' stroke-dasharray="6 5"' if kind == "optional" else ""
        parts.append(
            f'<path d="{path}" fill="none" stroke="{arrow_colors[kind]}" stroke-width="1.8" '
            f'stroke-linejoin="round" marker-end="url(#{kind})"{marker_start}{dash}/>'
        )

    def card(x, y, width, height, heading, details, color=BLUE, fill="white"):
        rect(x, y, width, height, color, fill)
        text(x + 18, y + 30, heading, 22, color, 600)
        for index, detail in enumerate(details):
            text(x + 18, y + 56 + index * 23, detail, 19, MUTED)

    def section(x, y, width, height, heading, color, fill):
        rect(x, y, width, height, color, fill)
        text(x + 24, y + 37, heading, 27, color, 600)

    text(48, 57, "CLICKCLICK", 35, INK, 700)
    text(288, 57, "系统架构", 28, MUTED)

    card(48, 92, 832, 101, "普通任务入口", (
        "Console / MCP → Control API", "任务提交 · 状态与只读预览",
    ), BLUE, BLUE_BG)
    card(920, 92, 632, 101, "基准评测", (
        "AndroidWorld · MobileWorld · OSWorld", "初态准备 · 模型与预算 · 独立评分",
    ), PURPLE, PURPLE_BG)
    arrow("M464 193V234")
    arrow("M1236 193V213H911V234", "optional")

    section(48, 234, 1058, 553, "共享 Agent Harness", BLUE, BLUE_BG)
    rect(72, 286, 1010, 60)
    text(100, 324, "Planner", 23, INK, 600)
    text(452, 324, "Executor", 23, INK, 600)
    text(799, 324, "Reviewer · 按需", 23, PURPLE, 600)
    arrow("M240 316H418", both=True)
    arrow("M606 316H769", "optional")

    card(72, 366, 488, 91, "模型路由与上下文", (
        "按角色选择模型，组装任务和历史", "按应用、设备与阶段加载 Skills",
    ))
    card(584, 366, 498, 91, "工具与权限", (
        "按能力注册 GUI、文件与命令工具", "动作前校验 · 权限 Hook · HITL",
    ))
    card(72, 477, 488, 91, "阶段推进与重规划", (
        "依据设备证据判断阶段进度", "按结果推进、重规划或复核",
    ))
    card(584, 477, 498, 91, "任务生命周期与恢复", (
        "预算 · 暂停 · 检查点", "恢复时隔离旧执行",
    ))

    section(72, 604, 1010, 162, "Computer Use Runtime · 设备交互", GREEN, GREEN_BG)
    card(90, 656, 312, 92, "观测包", (
        "新鲜截图 · 可选 UI 树", "SoM · 坐标映射 · 连续帧",
    ), GREEN)
    card(421, 656, 312, 92, "动作派发与回执", (
        "目标 · 坐标 · 焦点校验", "操作 ID · 执行日志 · 回执",
    ), GREEN)
    card(752, 656, 312, 92, "状态校验", (
        "回执 · 动作后观测", "未知结果 · 重新观测再决策",
    ), GREEN)

    section(1142, 234, 410, 553, "Session 与存储", GREEN, GREEN_BG)
    card(1166, 286, 362, 126, "SQLite", ("任务状态 · 检查点", "笔记 · 执行回执"), GREEN)
    card(1166, 449, 362, 126, "产物", ("轨迹 · 截图 · UI 树", "恢复清单 · Skill 快照"), GREEN)
    card(1166, 612, 362, 126, "内存中的运行副本", ("角色会话 · 当前观测", "运行缓存"), GREEN)
    arrow("M1106 501H1142", "evidence", both=True)
    arrow("M577 787V819", both=True)
    text(596, 809, "DeviceDriver 协议", 19, MUTED)

    section(48, 819, 1504, 161, "执行目标与方式路由", BLUE, BLUE_BG)
    text(1030, 856, "评测可直接提供设备适配器", 19, PURPLE)
    card(72, 872, 708, 91, "执行目标", (
        "DriverPool · 本机或远程设备，含已接入的独立 VM", "任务启动时绑定一个授权目标",
    ))
    card(820, 872, 708, 91, "执行方式", (
        "手机原有驱动 · 原生桌面前台 · 可选 Cua 后台窗口", "同一桌面的原生与后台入口共享输入锁",
    ))
    arrow("M800 980V1012", both=True)

    section(48, 1012, 1504, 163, "设备后端", BLUE, BLUE_BG)
    backends = [
        ("Android", ("scrcpy / ADB 截图", "Collector · ADB / IME")),
        ("iOS", ("WDA 图、树与输入", "可选 MJPEG 连续帧")),
        ("Windows", ("UIA · Win32", "窗口或授权整屏")),
        ("macOS", ("AX · ScreenCaptureKit", "原生窗口")),
        ("Linux", ("X11 · 可选 AT-SPI", "原生窗口")),
        ("Cua", ("桌面后台窗口", "图树与定向输入")),
    ]
    for index, (heading, details) in enumerate(backends):
        color = PURPLE if heading == "Cua" else BLUE
        card(72 + index * 245, 1065, 228, 93, heading, details, color)

    card(48, 1211, 732, 100, "Skills 自学习", (
        "任务轨迹 → 候选 → 独立审查", "专用 Android 环境配对回归，按影响发布",
    ), BLUE, BLUE_BG)
    card(820, 1211, 732, 100, "GUI 脚本", (
        "单 Android App · 按需录制、生成与复验", "失败时支持有界接管，初态脚本可复用",
    ), GREEN, GREEN_BG)

    return "\n".join(parts + ["</svg>"]) + "\n"


def main():
    for language, suffix in (("en", ""), ("zh-CN", ".zh-CN")):
        output = ASSETS / f"clickclick-architecture{suffix}.svg"
        output.write_text(render_figure(language), encoding="utf-8")
        print(output)


if __name__ == "__main__":
    main()
