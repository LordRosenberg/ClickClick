"""UDID-scoped go-ios process ownership; never signs or changes phone settings."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from driver.processes import background_process_kwargs
from driver.usbmux_forward import USBMuxForward


WDA_MJPEG_DEVICE_PORT = 9100


def resolve_executable(configured: str = "") -> str:
    name = "ios.exe" if os.name == "nt" else "ios"
    candidates = (
        [Path(configured)]
        if configured
        else [
            Path(__file__).resolve().parents[1] / "tools" / "go-ios" / name,
            Path(__file__).resolve().parents[2] / "tools" / "go-ios" / name,
        ]
    )
    for path in candidates:
        if path.is_file():
            return str(path.resolve())
    found = shutil.which(name) if not configured else None
    if found:
        return found
    raise FileNotFoundError("go-ios missing: set CLICKCLICK_IOS_GO_IOS_PATH (see iOS setup guide)")


def _tunnel_info_port() -> int:
    # go-ios needs a numeric port and binds its own control listener. Its first
    # userspace data listener starts at the next port, so leave headroom for retries.
    for _ in range(8):
        with socket.socket() as candidate:
            candidate.bind(("127.0.0.1", 0))
            port = candidate.getsockname()[1]
        if port <= 65519:
            return port
    raise RuntimeError("could not select a go-ios tunnel control port")


class GoIOSBridge:
    def __init__(self, executable: str = "", *, spawn=None, relay_factory=USBMuxForward):
        self.executable = executable
        self.spawn = spawn or asyncio.create_subprocess_exec
        self.owned = []
        self._relay_factory = relay_factory
        self._relay = None
        self._mjpeg_relay = None
        self._mjpeg_url = ""
        self._managed_udid = ""
        self._lifecycle = asyncio.Lock()

    async def _spawn(self, args, *, capture=False):
        executable = resolve_executable(self.executable)
        env = os.environ.copy()
        # Inherited overrides must not expose a listener or choose a different USB daemon.
        env.pop("GO_IOS_PPROF", None)
        env.pop("USBMUXD_SOCKET_ADDRESS", None)
        env["GO_IOS_AGENT_HOST"] = "127.0.0.1"
        options = {
            "stdout": subprocess.PIPE if capture else subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": env,
        }
        options.update(background_process_kwargs())
        return await asyncio.wait_for(self.spawn(executable, *args, **options), 5)

    @staticmethod
    async def _stop(process):
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await asyncio.wait_for(process.wait(), 3)

    async def run(self, args: list[str], *, udid: str = "", timeout: float = 10):
        if udid:
            args = [*args, f"--udid={udid}"]
        process = await self._spawn(args, capture=True)
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
        except BaseException:
            await self._stop(process)
            raise
        if process.returncode:
            raise RuntimeError(f"go-ios {args[0]} exited {process.returncode}; run doctor")
        return json.loads(stdout.decode("utf-8")) if stdout.strip() else None

    async def devices(self):
        data = await self.run(["list"])
        entries = data.get("deviceList", []) if isinstance(data, dict) else data
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise ValueError("go-ios list returned an invalid device list")
        udids = []
        for item in entries:
            udid = (item.get("udid") or item.get("UDID")) if isinstance(item, dict) else item
            if isinstance(udid, str) and udid and all(c in "0123456789abcdefABCDEF-" for c in udid):
                udids.append(udid)
        return udids

    async def apps(self, udid: str):
        return list(await self.app_labels(udid))

    async def usb_connected(self, udid: str) -> bool:
        try:
            await self._relay_factory(udid).check_device(timeout=2)
        except (OSError, RuntimeError):
            return False
        return True

    async def app_labels(self, udid: str):
        data = await self.run(["apps", "--all"], udid=udid)
        if isinstance(data, dict):
            data = data.get("apps", data.get("Applications", []))
        return {
            str(item.get("CFBundleIdentifier") or item.get("bundleId")): [
                str(item[key]) for key in ("CFBundleDisplayName", "CFBundleName") if item.get(key)
            ]
            for item in data or []
            if isinstance(item, dict) and (item.get("CFBundleIdentifier") or item.get("bundleId"))
        }

    async def start(
        self, udid: str, *, bundle_id: str, runner_id: str, xctest: str, pair_records: Path
    ):
        if not udid or not bundle_id or not runner_id or not xctest:
            raise ValueError("managed WDA requires explicit UDID and signed runner identifiers")
        if any(c not in "0123456789abcdefABCDEF-" for c in udid):
            raise ValueError("invalid iPhone UDID")
        async with self._lifecycle:
            if self.owned or self._relay is not None or self._mjpeg_relay is not None:
                raise RuntimeError("bridge already owns a runtime")
            pair_records.mkdir(parents=True, exist_ok=True)
            self._relay = self._relay_factory(udid)
            try:
                # go-ios `forward` has no loopback bind in the supported release.
                host_port = await self._relay.start()
                common = [
                    f"--udid={udid}",
                    "--tunnel-info-host=127.0.0.1",
                    f"--tunnel-info-port={_tunnel_info_port()}",
                ]
                tunnel = await self._spawn([
                    "tunnel", "start", "--userspace", f"--pair-record-path={pair_records}", *common,
                ])
                self.owned.append(tunnel)
                await self._wait_for_tunnel(tunnel, common, udid)
                runner = await self._spawn([
                    "runwda",
                    f"--bundleid={bundle_id}",
                    f"--testrunnerbundleid={runner_id}",
                    f"--xctestconfig={xctest}",
                    "--env=USE_PORT=8100",
                    *common,
                ])
                self.owned.append(runner)
                self._managed_udid = udid
                # The owner checks WDA readiness with a bounded /status probe.
                return f"http://127.0.0.1:{host_port}"
            except BaseException:
                await self._close()
                raise

    async def mjpeg_endpoint(self, udid: str) -> str:
        """Attach a loopback listener to the running task's authorized USB device."""
        async with self._lifecycle:
            if udid != self._managed_udid or not self.owned or any(
                process.returncode is not None for process in self.owned
            ):
                raise RuntimeError("managed iPhone MJPEG runtime is unavailable")
            if self._mjpeg_relay is None:
                relay = self._relay_factory(udid, device_port=WDA_MJPEG_DEVICE_PORT)
                port = await relay.start()
                self._mjpeg_relay = relay
                self._mjpeg_url = f"http://127.0.0.1:{port}"
            return self._mjpeg_url

    async def _wait_for_tunnel(self, process, common, udid):
        deadline = time.monotonic() + 20
        while True:
            if process.returncode is not None:
                raise RuntimeError("go-ios tunnel exited; check host permissions and pairing")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("go-ios tunnel not ready; use explicit operator preparation/attach")
            try:
                tunnels = await self.run(["tunnel", "ls", *common], timeout=min(2, remaining))
                if isinstance(tunnels, list) and any(
                    row.get("udid") == udid for row in tunnels if isinstance(row, dict)
                ) and process.returncode is None:
                    return
            except (TimeoutError, RuntimeError, ValueError):
                pass
            await asyncio.sleep(min(0.25, remaining))

    async def close(self):
        async with self._lifecycle:
            await self._close()

    async def _close(self):
        self._managed_udid = ""
        errors = []
        for relay_attr in ("_mjpeg_relay", "_relay"):
            relay = getattr(self, relay_attr)
            if relay is None:
                continue
            try:
                await relay.close()
            except Exception as exc:
                errors.append(exc)
            else:
                setattr(self, relay_attr, None)
        if self._mjpeg_relay is None:
            self._mjpeg_url = ""
        for process in reversed(self.owned.copy()):
            try:
                await self._stop(process)
            except Exception as exc:
                errors.append(exc)
            else:
                self.owned.remove(process)
        if errors:
            raise RuntimeError("could not fully close the managed iOS runtime") from errors[0]
