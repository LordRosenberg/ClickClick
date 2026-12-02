"""Translate a desktop process request into argv for the target operating system."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class DesktopShell:
    platform: Literal["linux", "windows", "macos"]
    executable: str

    def argv(self, command: str | Sequence[str], *, interactive: bool = False) -> list[str]:
        if isinstance(command, str):
            if not command.strip() or "\0" in command:
                raise ValueError("A shell command must be nonempty and contain no NUL characters.")
            if self.platform == "windows":
                options = [] if interactive else ["-NonInteractive"]
                return [self.executable, "-NoProfile", *options, "-Command", command]
            return [self.executable, "-c", command]
        if not command or not command[0].strip() or any("\0" in value for value in command):
            raise ValueError("An argument array must start with an executable and contain no NUL characters.")
        return list(command)
