"""Binding keys and host availability for local native desktop control."""

import sys
from pathlib import Path


DESKTOP_LABELS = {
    "windows": "Windows desktop",
    "macos": "macOS desktop",
    "linux": "Linux desktop",
}
DESKTOP_BINDINGS = frozenset(
    f"desktop:{name}{suffix}" for name in DESKTOP_LABELS for suffix in ("", ":cua")
)


def desktop_host_platform() -> str:
    return {"win32": "windows", "darwin": "macos", "linux": "linux"}.get(sys.platform, "")


def is_desktop_binding(key: str | None) -> bool:
    return (key or "").rsplit("/", 1)[-1] in DESKTOP_BINDINGS


def desktop_target_platform(key: str) -> str:
    return key.rsplit("/", 1)[-1].split(":")[1] if is_desktop_binding(key) else ""


def is_cua_binding(key: str) -> bool:
    return is_desktop_binding(key) and key.endswith(":cua")


def configured_cua_serial(settings) -> str:
    platform = desktop_host_platform()
    if not (
        platform and settings.desktop_control_enabled and settings.desktop_device_id
        and settings.desktop_cua_path and settings.desktop_cua_app.strip() and settings.desktop_cua_title.strip()
        and (settings.platform or "android").lower() in {"android", platform}
    ):
        return ""
    executable = Path(settings.desktop_cua_path)
    if not (executable.is_absolute() and executable.is_file()):
        return ""
    return f"desktop:{platform}:cua"


def desktop_input_lock_path(settings) -> Path | None:
    if settings.desktop_device_id:
        return settings.data_dir / "desktop-input" / f"{settings.desktop_device_id}.lock"
    return None


def configured_desktop_serial(settings) -> str:
    host = desktop_host_platform()
    mode = (settings.platform or "android").lower()
    if settings.desktop_control_enabled and host and mode in {"android", host}:
        return f"desktop:{host}"
    return ""
