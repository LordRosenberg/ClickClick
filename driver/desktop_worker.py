"""Detached supervisor for one native desktop command."""

from __future__ import annotations

from codecs import getincrementaldecoder
from contextlib import ExitStack, suppress
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

import psutil

from desktop.files import read_json, write_json
from driver.execution_journal import ensure_input_job
from shared.file_lock import FileLock


OUTPUT_LIMIT = 16 * 1024 * 1024


def _pump_output(source, output):
    fd = source if isinstance(source, int) else source.fileno()
    with suppress(OSError, ValueError):
        while chunk := os.read(fd, 16384):
            remaining = OUTPUT_LIMIT - output.tell()
            if remaining > 0:
                output.write(chunk[:remaining])


def _input_queue(directory, send, ended):
    while not ended.wait(0.05):
        for message in sorted(directory.glob("*.json")):
            try:
                send(read_json(message)["text"].encode("utf-8"))
                message.unlink()
            except (OSError, ValueError):
                return


def _console_input(stream, send):
    with suppress(OSError, ValueError):
        for line in stream:
            send(line.encode("utf-8"))


def _mirror_console(streams, console, *, final=False):
    for stream, decoder in streams:
        content = stream.read() if final else stream.read(32768)
        console.write(decoder.decode(content, final=final))
    console.flush()


def _stop_command(process):
    if os.name == "posix":
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    else:
        with suppress(psutil.NoSuchProcess):
            for child in reversed(psutil.Process(process.pid).children(recursive=True)):
                with suppress(psutil.NoSuchProcess):
                    child.kill()
        if process.poll() is None:
            process.kill()


def _write_state(path, state):
    for attempt in range(5):
        try:
            write_json(path, state)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 4:
                raise
            time.sleep(0.02)


def _run(directory):
    spec = read_json(directory / "launch.json")
    state_file = directory / "process.json"
    with FileLock(directory / "worker.lock"):
        if state_file.exists():
            return
        identity = {"pid": os.getpid(), "started_at": psutil.Process().create_time()}
        _write_state(state_file, {**identity, "status": "starting"})
        status, exit_code = "failed", None
        ended = threading.Event()
        try:
            if (directory.parent.parent / "closed").exists() or (directory / "cancel").exists():
                status = "cancelled"
                return
            ensure_input_job()
            with ExitStack() as stack:
                stdout = stack.enter_context((directory / "stdout").open("wb", buffering=0))
                stderr = stack.enter_context((directory / "stderr").open("wb", buffering=0))
                streams = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
                terminal = spec["terminal"]
                terminal_fd = None
                if terminal != "none" and os.name == "posix":
                    import pty

                    terminal_fd, slave = pty.openpty()
                    stack.callback(os.close, terminal_fd)
                    streams = dict.fromkeys(("stdin", "stdout", "stderr"), slave)
                elif terminal != "none":
                    streams["stdin"] = subprocess.PIPE
                try:
                    process = subprocess.Popen(
                        spec["argv"], cwd=spec["cwd"], env=spec["environment"],
                        start_new_session=os.name == "posix", **streams,
                    )
                finally:
                    if terminal_fd is not None:
                        os.close(slave)
                if terminal_fd is not None:
                    sources = [(terminal_fd, stdout)]

                    def send(data):
                        while data:
                            data = data[os.write(terminal_fd, data):]
                else:
                    sources = [(process.stdout, stdout), (process.stderr, stderr)]
                    if process.stdin is not None:
                        def send(data):
                            process.stdin.write(data)
                            process.stdin.flush()
                stack.callback(_stop_command, process)
                readers = [threading.Thread(target=_pump_output, args=source, daemon=True) for source in sources]
                for reader in readers:
                    reader.start()
                if terminal != "none":
                    threading.Thread(target=_input_queue, args=(directory / "input", send, ended), daemon=True).start()
                console = None
                if terminal == "visible":
                    if os.name == "nt":
                        console = stack.enter_context(open("CONOUT$", "w", encoding="utf-8"))
                        keyboard = stack.enter_context(open("CONIN$", encoding="utf-8"))
                    else:
                        console, keyboard = sys.stdout, sys.stdin
                    console_streams = [
                        (stack.enter_context((directory / name).open("rb")), getincrementaldecoder("utf-8")(errors="replace"))
                        for name in ("stdout", "stderr")
                    ]
                    threading.Thread(target=_console_input, args=(keyboard, send), daemon=True).start()
                _write_state(state_file, {**identity, "status": "running"})
                while True:
                    if console is not None:
                        _mirror_console(console_streams, console)
                    if (directory / "cancel").exists():
                        _stop_command(process)
                        status = "cancelled"
                        exit_code = process.wait(timeout=5)
                        break
                    exit_code = process.poll()
                    if exit_code is not None:
                        status = "exited"
                        break
                    time.sleep(0.05)
                ended.set()
                _stop_command(process)
                for reader in readers:
                    reader.join(timeout=1)
                if console is not None:
                    _mirror_console(console_streams, console, final=True)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            with (directory / "stderr").open("ab") as stderr:
                stderr.write(str(exc).encode("utf-8", errors="replace"))
        finally:
            ended.set()
            _write_state(state_file, {**identity, "status": status, "exit_code": exit_code})


if __name__ == "__main__":
    _run(Path(sys.argv[1]))
