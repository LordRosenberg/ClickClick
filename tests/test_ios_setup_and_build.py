from hashlib import sha256
from io import BytesIO
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from driver import ios_setup, usbmux_forward, wda
from scripts import build_desktop


@pytest.mark.parametrize("ready", [True, False])
async def test_operator_forward_checks_wda_and_always_closes(monkeypatch, ready):
    calls = []

    class Relay:
        def __init__(self, udid):
            calls.append(("bind_device", udid))

        async def start(self, *, port):
            calls.append(("requested_port", port))
            return 18100

        async def close(self):
            calls.append("close_relay")

    class WDA:
        def __init__(self, url):
            calls.append(("check_endpoint", url))

        async def status(self):
            return {"ready": ready}

        async def close(self):
            calls.append("close_wda_check")

    async def hold(udid, url):
        calls.append(("hold", udid, url))

    monkeypatch.setattr(usbmux_forward, "USBMuxForward", Relay)
    monkeypatch.setattr(wda, "WDAClient", WDA)
    monkeypatch.setattr(ios_setup, "hold_endpoint", hold)
    args = SimpleNamespace(command="forward", udid="ABCD", port=0)
    if ready:
        await ios_setup.execute(args)
        assert ("hold", "ABCD", "http://127.0.0.1:18100") in calls
    else:
        with pytest.raises(RuntimeError, match="WDA is not ready"):
            await ios_setup.execute(args)
        assert not any(isinstance(call, tuple) and call[0] == "hold" for call in calls)
    assert calls[:3] == [
        ("bind_device", "ABCD"), ("requested_port", 0), ("check_endpoint", "http://127.0.0.1:18100"),
    ]
    assert "close_wda_check" in calls
    assert calls[-1] == "close_relay"


def test_desktop_ios_cli_loads_profile_and_preserves_relative_tool_paths(tmp_path, monkeypatch):
    from desktop import main

    calls = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv",
        ["clickclick", "--home", "profile", "ios", "--go-ios", "custom-ios", "doctor", "--udid", "ABCD"],
    )
    monkeypatch.setattr(main, "activate", lambda home: calls.append(home))
    monkeypatch.setattr(
        ios_setup, "run", lambda args: calls.append((args.command, args.udid, args.go_ios)),
    )
    main.main()
    assert calls == [
        tmp_path / "profile", ("doctor", "ABCD", str(tmp_path / "custom-ios")),
    ]


@pytest.mark.parametrize("valid_digest", [True, False])
def test_pinned_go_ios_is_verified_before_extracting(tmp_path, monkeypatch, valid_digest):
    binary_name = "ios.exe" if sys.platform == "win32" else "ios"
    zipped = BytesIO()
    with ZipFile(zipped, "w") as archive:
        archive.writestr(binary_name, b"binary")
        archive.writestr("../unrelated.txt", b"ignored")
    zipped = zipped.getvalue()
    digest = sha256(zipped).hexdigest()
    monkeypatch.setitem(
        build_desktop.GO_IOS_ARCHIVES, sys.platform,
        ("go-ios.zip", digest if valid_digest else "0" * 64, binary_name),
    )
    monkeypatch.setattr(build_desktop, "runtime_architecture", lambda: "x86_64")
    calls = []

    def open_url(url, *, timeout):
        calls.append(url)
        return BytesIO(b"MIT License\n" if url.endswith("/LICENSE") else zipped)

    monkeypatch.setattr(build_desktop.urllib.request, "urlopen", open_url)
    destination = tmp_path / "download"
    if not valid_digest:
        with pytest.raises(ValueError, match="archive digest mismatch"):
            build_desktop.fetch_pinned_go_ios(destination)
        assert len(calls) == 1
        assert not destination.exists()
        return
    binary, actual_sha = build_desktop.fetch_pinned_go_ios(destination)
    assert actual_sha == sha256(b"binary").hexdigest()
    assert binary.read_bytes() == b"binary"
    assert {path.name for path in destination.iterdir()} == {binary_name, "LICENSE"}
