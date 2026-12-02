"""Per-device DeviceDriver pool for multi-device / multi-lab concurrent execution.

In-process mobile: lazy-create a driver for each ADB serial or iPhone UDID.
Fixture transport: a single logical ``fixture`` device.
Remote hub(s): one or more ``CLICKCLICK_DRIVER_URL`` / ``DRIVER_URLS_JSON``
hosts; inventory is aggregated and each binding key routes to the right hub.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from driver.desktop_target import (
    DESKTOP_LABELS, configured_cua_serial, configured_desktop_serial, desktop_target_platform,
    is_cua_binding, is_desktop_binding,
)
from driver.fixture import FixtureDriver

if TYPE_CHECKING:
    from shared.config import Settings
    from shared.protocol import DeviceDriver

logger = logging.getLogger(__name__)

FIXTURE_SERIAL = "fixture"
LOCAL_DRIVER_ID = "local"
FIXTURE_DRIVER_ID = "fixture"
IOS_READINESS_MAX_AGE_S = 30.0
IOS_DISCOVERY_REFRESH_S = 5.0
IOS_DISCOVERY_MAX_AGE_S = 10.0
IOS_DISCOVERY_TIMEOUT_S = 15.0


def device_key(driver_id: str, serial: str) -> str:
    """Stable binding key for inventory / task.device_serial / pool routing."""
    if driver_id in (LOCAL_DRIVER_ID, "") or not driver_id:
        return serial
    if driver_id == FIXTURE_DRIVER_ID:
        return FIXTURE_SERIAL
    return f"{driver_id}/{serial}"


def parse_device_key(key: str) -> tuple[str, str]:
    """Return ``(driver_id, serial)`` for a binding key.

    - ``fixture`` → (fixture, fixture)
    - ``lab-a/SERIAL`` → (lab-a, SERIAL)
    - bare ``SERIAL`` → (local, SERIAL)  (in-process ADB / legacy rows)
    """
    key = (key or "").strip()
    if not key:
        raise ValueError("empty device key")
    if key == FIXTURE_SERIAL:
        return FIXTURE_DRIVER_ID, FIXTURE_SERIAL
    if "/" in key:
        driver_id, serial = key.split("/", 1)
        if not driver_id or not serial:
            raise ValueError(f"invalid device key: {key!r}")
        return driver_id, serial
    return LOCAL_DRIVER_ID, key


def _is_ios_binding(key: str) -> bool:
    return parse_device_key(key)[1].startswith("ios:")


def adb_serial_from_key(key: str | None) -> str:
    """ADB serial portion of a binding key (for Live mirror hello, etc.)."""
    if not key:
        return ""
    try:
        return parse_device_key(key)[1]
    except ValueError:
        return key


class DriverPool:
    """Lazy per-key driver sessions + asyncio locks for mutual exclusion."""

    def __init__(
        self,
        settings: "Settings",
        *,
        force_local: bool = False,
    ) -> None:
        self._settings = settings
        # When True (clickclick-driver process), never treat driver_url as
        # remote — that env var only configures the listen address.
        self._force_local = force_local
        self._drivers: dict[str, "DeviceDriver"] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._environment_results: dict[str, dict[str, Any]] = {}
        self._online_keys: set[str] = set()
        self._ios_discovery_task: asyncio.Task[None] | None = None
        self._ios_udids: tuple[str, ...] = ()
        self._ios_discovered_at: float | None = None

    def hubs(self) -> list[dict[str, str]]:
        """Remote hubs visible to this pool (empty when force_local / fixture)."""
        if self._force_local or self._settings.use_fixture_driver:
            return []
        hubs = self._settings.driver_hubs()
        if self._settings.driver_include_local:
            return [hub for hub in hubs if hub["id"] not in {LOCAL_DRIVER_ID, FIXTURE_DRIVER_ID}]
        return hubs

    @property
    def mode(self) -> str:
        if self._settings.use_fixture_driver:
            return "fixture"
        if self.hubs():
            return "mixed" if self._settings.driver_include_local else "remote"
        return self._local_mode

    @property
    def _local_mode(self) -> str:
        platform = (self._settings.platform or "android").lower()
        return platform if platform == "ios" or platform in DESKTOP_LABELS else "android"

    def resource_key(self, key: str) -> str:
        if not is_desktop_binding(key):
            return key
        owner, _ = parse_device_key(key)
        desktop_id = (
            self._settings.desktop_device_id if owner == LOCAL_DRIVER_ID
            else next((hub.get("desktop_id", "") for hub in self.hubs() if hub["id"] == owner), "")
        )
        return f"desktop-resource:{desktop_id}" if desktop_id else key

    def busy_owner(self, key: str, busy: dict[str, str], *, excluding_task: str | None = None) -> str | None:
        owner = busy.get(key)
        if owner is not None and owner != excluding_task:
            return owner
        if not is_desktop_binding(key):
            return None
        resource = self.resource_key(key)
        return next((
            task for binding, task in busy.items()
            if task != excluding_task and self.resource_key(binding) == resource
        ), None)

    def lock_for(self, key: str) -> asyncio.Lock:
        key = self.resource_key(key)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def inventory(self) -> list[dict[str, Any]]:
        """Online devices without busy flags (caller merges busy from DB).

        Each entry includes ``key`` (binding id for create/busy), ``driver_id``
        and the platform's ``serial``. Mixed local inventory uses the latest
        iOS scan without making ADB callers wait for an in-progress scan.
        """
        mode = self.mode
        if mode == "fixture":
            return [
                {
                    "key": FIXTURE_SERIAL,
                    "driver_id": FIXTURE_DRIVER_ID,
                    "serial": FIXTURE_SERIAL,
                    "state": "device",
                    "model": "FixtureDriver",
                    "market_name": "fixture",
                }
            ]
        if mode == "remote":
            return await self._inventory_remote()
        if mode == "mixed":
            local, remote = await asyncio.gather(
                self._inventory_local(), self._inventory_remote(concurrent=True),
            )
            return [*local, *remote]
        return await self._inventory_local()

    async def _inventory_local(self) -> list[dict[str, Any]]:
        mode = self._local_mode
        if mode == "ios":
            return await self.ios_inventory(wait=True)
        desktop = self._desktop_inventory()
        if mode != "android":
            return desktop
        from driver import adb

        if self._settings.ios_enabled:
            self._refresh_ios_inventory()
        out: list[dict[str, Any]] = []
        try:
            android_devices = await adb.describe_devices_async()
        except (OSError, adb.AdbError) as exc:
            logger.debug("Android discovery unavailable: %s", exc)
            android_devices = []
        for d in android_devices:
            serial = d["serial"]
            out.append(
                {
                    **d,
                    "key": device_key(LOCAL_DRIVER_ID, serial),
                    "driver_id": LOCAL_DRIVER_ID,
                }
            )
        out.extend(await self.ios_inventory())
        out.extend(desktop)
        return out

    def _desktop_inventory(self) -> list[dict[str, Any]]:
        if self._force_local and not (
            self._settings.desktop_export_enabled and self._settings.desktop_device_id
        ):
            return []
        serial = configured_desktop_serial(self._settings)
        if not serial:
            return []
        platform = desktop_target_platform(serial)
        row = {
            "key": serial, "serial": serial, "driver_id": LOCAL_DRIVER_ID,
            "platform": platform, "state": "device", "model": DESKTOP_LABELS[platform],
        }
        if desktop_id := self._settings.desktop_device_id:
            row.update(desktop_id=desktop_id, backend="native", scope=self._settings.desktop_scope)
        rows = [row]
        if cua := configured_cua_serial(self._settings):
            rows.append({
                **row, "key": cua, "serial": cua, "backend": "cua",
                "scope": "background_window", "model": self._settings.desktop_cua_app,
            })
        return rows

    async def ios_inventory(self, *, wait: bool = False) -> list[dict[str, Any]]:
        """Read local iPhone discovery, optionally waiting for its active scan."""
        mode = self.mode
        if mode in {"remote", "fixture"}:
            return []
        mode = self._local_mode
        if mode != "ios" and (mode != "android" or not self._settings.ios_enabled):
            return []
        task = self._refresh_ios_inventory()
        if task is not None:
            if wait:
                await asyncio.shield(task)
            elif not task.done():
                # Give a cold scan a turn even when ADB returned synchronously.
                await asyncio.sleep(0)
        discovered_at = self._ios_discovered_at
        if discovered_at is None or time.monotonic() - discovered_at >= IOS_DISCOVERY_MAX_AGE_S:
            return []
        return [
            {"key": f"ios:{udid}", "serial": f"ios:{udid}", "udid": udid,
             "driver_id": LOCAL_DRIVER_ID, "platform": "ios", "state": "device", "model": "iPhone"}
            for udid in self._ios_udids
        ]

    def _refresh_ios_inventory(self) -> asyncio.Task[None] | None:
        task = self._ios_discovery_task
        if task is not None and not task.done():
            return task
        discovered_at = self._ios_discovered_at
        if discovered_at is not None and time.monotonic() - discovered_at < IOS_DISCOVERY_REFRESH_S:
            return None
        task = asyncio.create_task(self._scan_ios_inventory(), name="ios_device_inventory")
        self._ios_discovery_task = task
        return task

    async def _scan_ios_inventory(self) -> None:
        from driver.go_ios import GoIOSBridge

        try:
            async with asyncio.timeout(IOS_DISCOVERY_TIMEOUT_S):
                udids = await GoIOSBridge(self._settings.ios_go_ios_path).devices()
        except (OSError, RuntimeError, TypeError, ValueError, TimeoutError) as exc:
            logger.debug("iPhone discovery unavailable: %s", exc)
            udids = []
        self._ios_udids = tuple(dict.fromkeys(udid for udid in udids if udid))
        self._ios_discovered_at = time.monotonic()

    async def stop_inventory(self) -> None:
        """Release process-owned discovery and optional desktop resources."""
        task = self._ios_discovery_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._ios_discovery_task = None
        closers = [
            close for key, driver in self._drivers.items()
            if is_cua_binding(key) and callable(close := getattr(driver, "close", None))
        ]
        if closers:
            await asyncio.gather(*(close() for close in closers), return_exceptions=True)

    async def _inventory_remote(self, *, concurrent: bool = False) -> list[dict[str, Any]]:
        hubs = self.hubs()
        if concurrent:
            groups = await asyncio.gather(*(self._inventory_hub(hub, timeout_s=2.0) for hub in hubs))
        else:
            groups = [await self._inventory_hub(hub) for hub in hubs]
        return [row for group in groups for row in group]

    async def _inventory_hub(
        self, hub: dict[str, str], *, timeout_s: float | None = None,
    ) -> list[dict[str, Any]]:
        from agent.driver_client import DriverClient

        client = DriverClient(hub["url"])
        try:
            async with asyncio.timeout(timeout_s):
                devices = await client.list_devices()
        except Exception as exc:  # noqa: BLE001
            logger.warning("remote list_devices failed hub=%s url=%s: %s", hub["id"], hub["url"], exc)
            return []
        return [
            {**row, "key": device_key(hub["id"], serial), "driver_id": hub["id"], "serial": serial}
            for row in devices
            if isinstance(row, dict) and isinstance(serial := row.get("serial"), str) and serial
            and (not is_desktop_binding(serial) or (
                hub.get("desktop_id") and row.get("desktop_id") == hub["desktop_id"]
            ))
        ]

    def peek(self, key: str) -> "DeviceDriver | None":
        """Return an existing local Driver only; never connect or resolve a hub."""
        if self.mode in {"fixture", "remote"}:
            return None
        driver_id, _ = parse_device_key(key)
        if driver_id != LOCAL_DRIVER_ID:
            return None
        return self._drivers.get(key)

    def supports_task_preview(self, key: str) -> bool:
        """Static support for a local task frame source, without creating a driver."""
        mode = self.mode
        owner, serial = parse_device_key(key)
        if not serial or owner != LOCAL_DRIVER_ID or mode in {"remote", "fixture"}:
            return False
        if mode == "mixed":
            mode = self._local_mode
        if is_desktop_binding(serial):
            return not self._force_local and serial == configured_desktop_serial(self._settings)
        if not _is_ios_binding(serial):
            return mode == "android"
        if mode not in {"android", "ios"}:
            return False
        from driver.factory import _ios_wda_endpoints

        udid = serial.removeprefix("ios:").casefold()
        try:
            attached = _ios_wda_endpoints(self._settings.ios_wda_urls_json)
            mjpeg = _ios_wda_endpoints(self._settings.ios_mjpeg_urls_json, service="MJPEG")
        except ValueError:
            return False
        if udid in attached:
            return udid in mjpeg
        return all((
            self._settings.ios_wda_bundle_id, self._settings.ios_wda_runner_id,
            self._settings.ios_wda_xctest,
        ))

    def get(self, key: str) -> "DeviceDriver":
        """Return (creating if needed) the driver bound to ``key``."""
        mode = self.mode
        if mode == "fixture":
            if key != FIXTURE_SERIAL:
                raise KeyError(f"fixture pool only serves key={FIXTURE_SERIAL!r}")
            drv = self._drivers.get(FIXTURE_SERIAL)
            if drv is None:
                drv = FixtureDriver()
                self._drivers[FIXTURE_SERIAL] = drv
            return drv

        driver_id, serial = parse_device_key(key)
        if mode == "remote" or (mode == "mixed" and driver_id != LOCAL_DRIVER_ID):
            # Bare serial fallback is only unambiguous in legacy remote-only mode.
            hubs = self.hubs()
            hub = next((h for h in hubs if h["id"] == driver_id), None)
            if hub is None and mode == "remote" and driver_id == LOCAL_DRIVER_ID and len(hubs) == 1:
                hub = hubs[0]
                driver_id = hub["id"]
                key = device_key(driver_id, serial)
            if hub is None:
                raise KeyError(f"unknown driver hub id={driver_id!r} for key={key!r}")
            cached = self._drivers.get(key)
            if cached is not None:
                return cached
            from agent.driver_client import DriverClient

            if is_desktop_binding(serial):
                desktop_id = hub.get("desktop_id")
                if not desktop_id:
                    raise KeyError("Desktop hub requires an enrolled desktop identity")
                client = DriverClient(hub["url"], serial=serial, desktop_id=desktop_id)
            else:
                client = DriverClient(hub["url"], serial=serial)
            self._drivers[key] = client
            return client

        mode = self._local_mode
        cached = self._drivers.get(key)
        if cached is not None:
            return cached
        from driver.factory import _build_android_driver, _build_desktop_driver, _build_ios_driver

        if is_desktop_binding(serial):
            if driver_id != LOCAL_DRIVER_ID or (self._force_local and not (
                self._settings.desktop_export_enabled and self._settings.desktop_device_id
            )):
                raise KeyError("Desktop control is available only on an authorized local host")
            if is_cua_binding(serial):
                if serial != configured_cua_serial(self._settings):
                    raise KeyError("Cua target is not configured on this host")
                from driver.cua_desktop import build_cua_driver

                drv = build_cua_driver(self._settings)
                self._drivers[key] = drv
                return drv
            builder = _build_desktop_driver
        elif mode in DESKTOP_LABELS:
            raise KeyError(f"unknown native desktop binding: {key}")
        else:
            builder = _build_ios_driver if serial.startswith("ios:") or mode == "ios" else _build_android_driver
        drv = builder(self._settings, serial=serial)
        self._drivers[key] = drv
        return drv

    async def ensure_environment(
        self, key: str, *, force: bool = False,
    ) -> dict[str, Any]:
        """Refresh one online device's environment, with platform-specific provisioning."""
        if not (_is_ios_binding(key) or is_desktop_binding(key)) and not self._settings.accessibility_collector_enabled:
            return self.record_environment_result(key, {
                "status": "disabled",
                "reason": "accessibility_collector_disabled",
            })
        cached = self._cached_environment(key)
        if not force and cached is not None:
            return dict(cached)
        async with self.lock_for(key):
            cached = self._cached_environment(key)
            if not force and cached is not None:
                return dict(cached)
            try:
                initialize = getattr(self.get(key), "reconcile_environment", None)
                if not callable(initialize):
                    result: dict[str, Any] = {
                        "status": "unsupported",
                        "reason": "driver does not support environment initialization",
                    }
                else:
                    raw = await initialize()
                    result = raw if isinstance(raw, dict) else {
                        "status": "failed", "reason": "invalid initialization response",
                    }
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                result = {"status": "failed", "reason": str(exc)[:240]}
            return self.record_environment_result(key, result)

    async def reconcile_environments(
        self, *, skip_keys: set[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Refresh devices without a current environment result in parallel."""
        inventory = await self.inventory()
        online = {str(row.get("key") or row.get("serial") or "") for row in inventory}
        online.discard("")
        for offline in self._online_keys - online:
            self._environment_results.pop(offline, None)
        self._online_keys = online
        skipped = {self.resource_key(key) for key in (skip_keys or ())}
        keys = [
            key for key in sorted(online)
            if self.resource_key(key) not in skipped and self._cached_environment(key) is None
        ]
        if keys:
            values = await asyncio.gather(
                *(self.ensure_environment(key) for key in keys),
                return_exceptions=True,
            )
            for key, value in zip(keys, values):
                if isinstance(value, BaseException):
                    self.record_environment_result(key, {
                        "status": "failed",
                        "reason": str(value)[:240],
                    })
        return {
            key: value for key in online if (value := self.environment_status(key)) is not None
        }

    def _cached_environment(self, key: str) -> dict[str, Any] | None:
        cached = self._environment_results.get(key)
        if cached is None:
            return None
        if _is_ios_binding(key) or is_desktop_binding(key):
            if time.monotonic() - cached["checked_monotonic"] < IOS_READINESS_MAX_AGE_S:
                return cached
            return None
        return cached if cached.get("collector_ready") else None

    def environment_status(self, key: str) -> dict[str, Any] | None:
        value = self._environment_results.get(key)
        if value is None:
            return None
        if (_is_ios_binding(key) or is_desktop_binding(key)) and self._cached_environment(key) is None:
            return {
                "platform": value.get("platform", "ios"),
                "status": "unknown",
                "reason": "desktop_readiness_expired" if is_desktop_binding(key) else "ios_readiness_expired",
                "device_ready": False,
                "checked_monotonic": value["checked_monotonic"],
            }
        return dict(value)

    def record_environment_result(
        self, key: str, result: dict[str, Any],
    ) -> dict[str, Any]:
        _, serial = parse_device_key(key)
        if serial.startswith("ios:"):
            reported = result.get("serial")
            if result.get("status") in {"ready", "start_required"} and (
                not isinstance(reported, str) or reported.casefold() != serial.casefold()
            ):
                result = {"status": "failed", "reason": "ios_readiness_identity_unverified"}
            readiness = {"platform": "ios", "device_ready": result.get("status") == "ready"}
        elif is_desktop_binding(serial):
            readiness = {"platform": desktop_target_platform(serial), "device_ready": result.get("status") == "ready"}
        else:
            ready = self._collector_ready(result)
            readiness = {"collector_ready": ready, "device_ready": ready}
        recorded = {
            **result,
            **readiness,
            "checked_monotonic": time.monotonic(),
        }
        self._environment_results[key] = recorded
        return dict(recorded)

    @staticmethod
    def _collector_ready(result: dict[str, Any]) -> bool:
        if result.get("status") == "disabled":
            return True
        if result.get("status") == "ready" and not result.get("steps"):
            return True  # fixture and drivers with one aggregate readiness bit
        steps = result.get("steps")
        if not isinstance(steps, dict):
            return False
        required = (
            "collector_apk",
            "accessibility_service",
            "collector_health",
            "collector_channel",
        )
        return all(
            isinstance(steps.get(name), dict)
            and steps[name].get("status") == "ready"
            for name in required
        )
