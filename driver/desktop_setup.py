"""Diagnose the configured desktop target or explicitly request macOS access."""

import argparse
import asyncio
import json

from driver.desktop_target import configured_desktop_serial, desktop_host_platform
from shared.config import get_settings


async def execute(command: str):
    settings = get_settings()
    if command == "request-access":
        if desktop_host_platform() != "macos":
            raise ValueError("request-access is for the local macOS desktop")
        from driver.macos_desktop import MacOSDesktopBackend

        return await MacOSDesktopBackend(settings.desktop_macos_helper_path).request_permissions()
    serial = configured_desktop_serial(settings)
    if not serial:
        return {
            "status": "degraded", "platform": desktop_host_platform(),
            "reason": "Enable local desktop control and configure an authorized application",
        }
    from driver.factory import _build_desktop_driver

    return await _build_desktop_driver(settings, serial=serial).readiness()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("doctor", "request-access"))
    print(json.dumps(asyncio.run(execute(parser.parse_args().command)), ensure_ascii=False))


if __name__ == "__main__":
    main()
