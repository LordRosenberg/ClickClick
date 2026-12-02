"""Single `get_driver()` factory that selects the `DeviceDriver` transport.

This is the only place that decides which transport the Agent uses:
- fixture mode enabled            -> `FixtureDriver` (tests / offline)
- remote driver URL configured    -> `DriverClient` HTTP RPC adapter (remote lab)
- otherwise                       -> in-process platform driver (local ADB-direct)

Both entrypoints (`agent.main`, `control_api.main`) share this factory so the
selection logic lives in exactly one place. The standalone `clickclick-driver`
process reuses `_build_android_driver()` for its own `build_driver`.

Multi-device Control API prefers ``driver.pool.DriverPool`` over a process-wide
singleton; ``get_driver`` remains for CLI one-shots and tests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from driver.android import AndroidDriver
from driver.desktop_target import DESKTOP_LABELS, configured_desktop_serial, is_desktop_binding
from driver.environment import AndroidProvisioningOptions
from driver.fixture import FixtureDriver
from driver.stubs import WindowsDriver

if TYPE_CHECKING:
    from shared.app_resolver import NameResolver
    from shared.config import Settings
    from shared.protocol import DeviceDriver


def _build_android_driver(
    settings: "Settings | None" = None,
    *,
    serial: str | None = None,
) -> AndroidDriver:
    """Construct an `AndroidDriver` and best-effort connect to a device.

    When ``serial`` is provided, connect to that ADB device. Otherwise connect
    only succeeds when exactly one device is online (CLI convenience).
    A connect failure is non-fatal: the driver still returns and surfaces the
    error on the next device I/O call (e.g. `health()` / `get_frame()`). When
    A `NameResolver` is injected for deterministic alias/cache resolution and
    installed-package discovery; it never starts an LLM call.
    """
    resolver: NameResolver | None = None
    if settings is not None:
        from shared.app_resolver import build_default_resolver

        try:
            resolver = build_default_resolver(settings)
        except Exception as exc:  # noqa: BLE001
            print(f"[driver] app-resolver build warning: {exc}")
            resolver = None
    resolved_serial = serial
    if settings is not None and resolved_serial is None:
        # CLI one-shots legitimately omit a serial when exactly one device is
        # online. Resolve it before provider construction so this convenience
        # path does not silently lose the normal scrcpy-first pixel source.
        try:
            from driver import adb

            resolved_serial = adb.sole_online_device()
        except Exception:  # noqa: BLE001
            resolved_serial = None
    stream_provider = None
    if settings is not None and resolved_serial:
        # Provider order is a runtime invariant: construct the shared scrcpy
        # consumer and let health determine automatic ADB fallback.
        from driver.scrcpy_stream import REGISTRY
        from driver.scrcpy_observation import ScrcpyObservationProvider
        stream_provider = ScrcpyObservationProvider(REGISTRY, resolved_serial)
    provisioning = AndroidProvisioningOptions(
        collector_apk_path=settings.accessibility_collector_apk_path if settings else "",
        ime_apk_path=settings.ime_apk_path if settings else "",
        stay_awake_while_plugged=(
            settings.device_stay_awake_while_plugged if settings else False
        ),
    )
    drv = AndroidDriver(
        serial=resolved_serial,
        resolver=resolver,
        stream_provider=stream_provider,
        ime_auto_setup=settings.ime_auto_setup if settings is not None else True,
        collector_enabled=(
            settings.accessibility_collector_enabled if settings is not None else True
        ),
        provisioning=provisioning,
    )
    try:
        drv.connect(resolved_serial)
    except Exception as exc:  # noqa: BLE001
        print(f"[driver] ADB connect warning: {exc}")
    return drv


def _build_ios_driver(settings: Settings, *, serial: str | None = None):
    from driver.go_ios import GoIOSBridge
    from driver.ios import IOSDriver
    from shared.app_resolver import NameResolver

    if not serial or not serial.startswith("ios:"):
        raise ValueError("iOS requires an explicit ios:<udid> device binding")
    udid = serial.removeprefix("ios:")
    if not udid or any(c not in "0123456789abcdefABCDEF-" for c in udid):
        raise ValueError("invalid iPhone UDID")
    endpoints = _ios_wda_endpoints(settings.ios_wda_urls_json)
    mjpeg_endpoints = _ios_wda_endpoints(settings.ios_mjpeg_urls_json, service="MJPEG")
    if mjpeg_endpoints.keys() - endpoints.keys():
        raise ValueError("configure an attached WDA endpoint for each explicit iPhone MJPEG URL")
    wda_ports = {urlsplit(endpoint).port for endpoint in endpoints.values()}
    if any(urlsplit(endpoint).port in wda_ports for endpoint in mjpeg_endpoints.values()):
        raise ValueError("WDA and MJPEG endpoints must use distinct loopback ports")
    bridge = GoIOSBridge(settings.ios_go_ios_path)
    async def packages(device):
        return await bridge.apps(device)
    async def labels(device):
        return await bridge.app_labels(device)
    resolver = NameResolver(list_packages=packages,
        seed_path=Path(__file__).resolve().parents[1] / "shared/app_aliases_ios.json",
        cache_path=settings.data_dir / "app_aliases_ios_cache.json", list_app_labels=labels)
    runner = ({"bundle_id": settings.ios_wda_bundle_id,
               "runner_id": settings.ios_wda_runner_id, "xctest": settings.ios_wda_xctest}
              if settings.ios_wda_bundle_id and settings.ios_wda_runner_id and settings.ios_wda_xctest else {})
    return IOSDriver(udid, url=endpoints.get(udid.casefold(), ""),
                     mjpeg_url=mjpeg_endpoints.get(udid.casefold(), ""), bridge=bridge,
                     resolver=resolver, runner=runner, data_dir=settings.data_dir)


def _ios_wda_endpoints(raw: str, *, service: str = "WDA") -> dict[str, str]:
    from driver.wda import canonical_wda_endpoint

    endpoints = json.loads(raw or "{}")
    if not isinstance(endpoints, dict):
        raise ValueError(f"iOS {service} configuration must map UDIDs to loopback URLs")
    configured: dict[str, str] = {}
    ports: set[int | None] = set()
    for udid, url in endpoints.items():
        if not udid or any(c not in "0123456789abcdefABCDEF-" for c in udid):
            raise ValueError(f"invalid iPhone UDID in {service} configuration")
        device = udid.casefold()
        if device in configured:
            raise ValueError(f"iOS {service} configuration contains a duplicate iPhone UDID")
        if not isinstance(url, str):
            raise ValueError(f"iOS {service} endpoint must be a loopback URL string")
        endpoint = canonical_wda_endpoint(url)
        port = urlsplit(endpoint).port
        if port in ports:
            raise ValueError(f"each iPhone must have a distinct {service} forwarding port")
        ports.add(port)
        configured[device] = endpoint
    return configured


def _build_desktop_driver(settings: Settings, *, serial: str):
    from driver.desktop_target import desktop_input_lock_path
    from driver.native_desktop import DesktopDriver
    from shared.protocol import UnsupportedPlatformError

    if not serial or serial != configured_desktop_serial(settings):
        raise UnsupportedPlatformError("Native desktop control requires an enabled target on this host")
    display = None
    scope = getattr(settings, "desktop_scope", "window")
    if serial == "desktop:windows":
        from driver.windows_desktop import WindowsBackend, windows_display

        if scope == "display":
            display = windows_display()
        backend = WindowsBackend(display=display) if display is not None else WindowsBackend()
    elif scope == "display":
        raise UnsupportedPlatformError("Native full-desktop control is available on Windows")
    elif serial == "desktop:macos":
        from driver.macos_desktop import MacOSDesktopBackend

        backend = MacOSDesktopBackend(settings.desktop_macos_helper_path)
    else:
        from driver.linux_desktop import LinuxDesktopBackend

        backend = LinuxDesktopBackend()
    driver = DesktopDriver(
        backend, display=display, target_app="" if display else settings.desktop_target_app.strip(),
        target_title="" if display else settings.desktop_target_title, focus_timeout_s=settings.desktop_focus_wait_s,
        binding_dir=settings.data_dir / "desktop-window-bindings",
        resource_lock_path=desktop_input_lock_path(settings),
    )
    if serial in {"desktop:windows", "desktop:macos"} and getattr(settings, "desktop_execution_enabled", False):
        driver.rebind_task_session_on_recovery = True
    return driver


def get_driver(settings: "Settings", *, serial: str | None = None) -> "DeviceDriver":
    """Return a `DeviceDriver` selected by configuration.

    Selection order: fixture override > remote URL > in-process platform driver.
    """
    if settings.use_fixture_driver:
        return FixtureDriver()
    if settings.driver_url:
        # Lazy import keeps the standalone driver process from pulling in the
        # agent package (and httpx client) when it only needs a local driver.
        from agent.driver_client import DriverClient

        return DriverClient(settings.driver_url, serial=serial)
    platform = (settings.platform or "android").lower()
    native_serial = configured_desktop_serial(settings)
    if is_desktop_binding(serial) or (serial is None and native_serial and platform in DESKTOP_LABELS):
        return _build_desktop_driver(settings, serial=serial or native_serial)
    if (serial and serial.startswith("ios:")) or platform == "ios":
        return _build_ios_driver(settings, serial=serial)
    if platform == "android":
        return _build_android_driver(settings, serial=serial)
    if platform == "windows":
        return WindowsDriver()
    if platform in DESKTOP_LABELS:
        return _build_desktop_driver(settings, serial="")
    raise SystemExit(f"unknown platform: {platform}")
