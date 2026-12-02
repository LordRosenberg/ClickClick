"""Explicit operator CLI, separate from passive device reconciliation."""

from __future__ import annotations

import argparse
import asyncio
import json
from contextlib import aclosing
from pathlib import Path

from driver.go_ios import GoIOSBridge, WDA_MJPEG_DEVICE_PORT, resolve_executable
from driver.ios import IOSDriver
from shared.config import get_settings


async def hold_endpoint(udid: str, url: str, *, mjpeg: bool = False) -> None:
    endpoint_key = "mjpeg_url" if mjpeg else "wda_url"
    endpoint_name = "MJPEG" if mjpeg else "WDA"
    print(
        json.dumps(
            {
                "status": "ready",
                "udid": udid,
                endpoint_key: url,
                "guidance": f"Keep this process running and configure this UDID's {endpoint_name} URL. Ctrl+C releases owned resources.",
            }
        ),
        flush=True,
    )
    await asyncio.Event().wait()


async def execute(args):
    if args.command == "forward":
        from driver.usbmux_forward import USBMuxForward
        from driver.wda import WDAClient

        mjpeg = bool(getattr(args, "mjpeg", False))
        relay = (
            USBMuxForward(args.udid, device_port=WDA_MJPEG_DEVICE_PORT) if mjpeg else USBMuxForward(args.udid)
        )
        try:
            port = await relay.start(port=args.port)
            url = f"http://127.0.0.1:{port}"
            if mjpeg:
                from driver.ios_mjpeg import mjpeg_frames

                async with aclosing(mjpeg_frames(url)) as frames:
                    if await anext(frames, None) is None:
                        raise RuntimeError("WDA MJPEG stream produced no frame")
                await hold_endpoint(args.udid, url, mjpeg=True)
                return None
            client = WDAClient(url)
            try:
                status = await client.status()
                if not isinstance(status, dict) or status.get("ready") is not True:
                    raise RuntimeError("WDA is not ready on this iPhone")
            finally:
                await client.close()
            await hold_endpoint(args.udid, url)
        finally:
            await relay.close()
        return None

    settings = get_settings()
    bridge = GoIOSBridge(args.go_ios or settings.ios_go_ios_path)
    if args.command == "doctor":
        try:
            result = {
                "go_ios": resolve_executable(bridge.executable),
                "version": await bridge.run(["version"]),
                "devices": await bridge.devices(),
                "guide": "docs/ios-setup.zh-CN.md",
                "physical_acceptance": "pending",
            }
            if args.udid:
                for name, command in [
                    ("device_info", ["info"]),
                    ("developer_mode", ["devmode", "get"]),
                    ("installed_apps", ["apps", "--all"]),
                ]:
                    try:
                        value = await bridge.run(command, udid=args.udid)
                        result[name] = (
                            {"status": "read", "value": value}
                            if name == "developer_mode"
                            else {"status": "read"}
                        )
                        if name == "device_info" and isinstance(value, dict):
                            facts = value.get("Value", value)
                            if isinstance(facts, dict):
                                result[name]["versions"] = {
                                    key: str(facts[key])
                                    for key in ("ProductVersion", "BuildVersion", "ProductType")
                                    if facts.get(key)
                                }
                    except (TimeoutError, RuntimeError, ValueError) as exc:
                        result[name] = {"status": "needs_operator", "reason": str(exc)}
            return result
        except (TimeoutError, FileNotFoundError, RuntimeError, ValueError) as exc:
            return {
                "status": "needs_operator",
                "reason": str(exc),
                "guide": "docs/ios-setup.zh-CN.md",
            }
    if args.command == "install-runner":
        path = Path(args.signed_runner).resolve(strict=True)
        # Signing is external; do not accept credentials or guess an Apple identity.
        await bridge.run(["install", f"--path={path}"], udid=args.udid, timeout=120)
        return {"status": "installed", "udid": args.udid, "signature_verified": False}
    driver = IOSDriver(
        args.udid,
        bridge=bridge,
        runner={"bundle_id": args.bundle_id, "runner_id": args.runner_id, "xctest": args.xctest},
        data_dir=settings.data_dir,
    )
    try:
        result = await driver.begin_task_session("operator-wda")
        if result["status"] != "ready":
            raise RuntimeError(result.get("reason") or "WDA unavailable")
        await hold_endpoint(args.udid, str(driver.client.http.base_url))
    finally:
        await driver.end_task_session("operator-wda")


def add_arguments(parser):
    parser.add_argument("--go-ios", default="")
    commands = parser.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor")
    doctor.add_argument("--udid", default="")
    install = commands.add_parser("install-runner", help="Install an already signed runner only")
    install.add_argument("--udid", required=True)
    install.add_argument("--signed-runner", required=True)
    forward = commands.add_parser("forward", help="Forward an already running WDA to loopback")
    forward.add_argument("--udid", required=True)
    forward.add_argument("--port", type=int, default=0)
    forward.add_argument("--mjpeg", action="store_true", help="Forward the WDA video stream instead of control")
    start = commands.add_parser("start", help="Own tunnel/runner/forward until Ctrl+C")
    for name in ("udid", "bundle-id", "runner-id", "xctest"):
        start.add_argument("--" + name, required=True)


def run(args):
    try:
        return asyncio.run(execute(args))
    except KeyboardInterrupt:
        return None


def main():
    parser = argparse.ArgumentParser(description="ClickClick iPhone setup (go-ios + WDA)")
    add_arguments(parser)
    result = run(parser.parse_args())
    if result is not None:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
