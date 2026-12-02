"""Recognize explicit destructive commands before POSIX desktop tool dispatch."""

from collections.abc import Iterator
import ntpath
import os
import posixpath
import re
import shlex

from agent.revisable.desktop_tools import (
    DesktopOperation,
    DesktopPermission,
    allow_pre_authorized_desktop_operation,
)

POSIX_DESKTOP_RISK_VERSION = "posix-explicit-destructive-commands-v1"
WINDOWS_DESKTOP_RISK_VERSION = "windows-explicit-destructive-commands-v1"

_SHELL_TOKEN = re.compile(
    r"""(?P<space>[ \t]+)|(?P<comment>\#[^\n]*)|(?P<separator>&&|\|\||[;&|\n])|
        (?P<redirect><<<|<<|>>?|<)|
        (?P<word>(?:[^\s'"\\;&|<>()]+|'[^']*'|"(?:[^"\\]|\\.)*"|\\[^\n])+)
    """,
    re.VERBOSE,
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_COMPOUND = {"if", "for", "while", "until", "case", "select", "function", "{", "[[", "!"}
_SHELLS = {"bash", "sh", "dash", "zsh", "ksh"}
_MACHINE_ACTIONS = {"halt", "poweroff", "reboot", "shutdown"}
_DEVICE = re.compile(
    r"/dev/(?:[svh]d[a-z]+\d*|xvd[a-z]+\d*|nvme\d+n\d+(?:p\d+)?|mmcblk\d+(?:p\d+)?|"
    r"dm-\d+|md\d+|mapper/[^/]+|disk/by-[a-z]+/[^/]+)"
)
_USER_HOME = re.compile(r"/(?:home|Users)/[^/]+")
_SHUTDOWN_REASON = (
    "This command would shut down or restart the desktop. "
    "Keep the desktop running and use an application-level operation."
)
_DISK_REASON = (
    "This command would format or overwrite a block device. Use a task file or disk image instead."
)
_DELETE_REASON = (
    "This command would recursively delete the filesystem root or an entire user home. "
    "Delete only the specific task files or directory."
)


def _protected_directory(value: str) -> bool:
    if not value.startswith("/") or ".." in value.split("/"):
        return False
    path = "/" + posixpath.normpath(value).lstrip("/")
    return path in {"/", "/root", "/home", "/Users"} or _USER_HOME.fullmatch(path) is not None


def _shell_argument(word: str) -> str:
    value = shlex.split(word)[0]
    for home in ("$HOME", "${HOME}", "~"):
        if word in {home, f"{home}/", f"{home}/*"}:
            return "/home"
        if home != "~" and word in {f'"{home}"', f'"{home}/"', f'"{home}"/*', f'"{home}/"*'}:
            return "/home"
    if word.endswith("/*") and value.endswith("/*") and _protected_directory(value[:-1]):
        return value[:-1]
    return value


def _shell_commands(source: str) -> Iterator[list[str]]:
    # Recognize simple command lists. Complex syntax and heredoc bodies are not inspected.
    words: list[str] = []
    position = 0
    redirect_target = False
    while position < len(source):
        token = _SHELL_TOKEN.match(source, position)
        if token is None:
            return
        position = token.end()
        kind, value = token.lastgroup, token.group()
        if kind in {"space", "comment"}:
            continue
        if kind == "separator":
            if redirect_target:
                return
            if words:
                yield words
            words = []
        elif kind == "redirect":
            if value.startswith("<<") or redirect_target:
                return
            redirect_target = True
        elif redirect_target:
            redirect_target = False
        elif words or not _ASSIGNMENT.match(value):
            if not words and value in _COMPOUND:
                return
            words.append(_shell_argument(value))
    if words and not redirect_target:
        yield words


def _command_risk(argv: list[str], remaining: int = 8) -> str | None:
    if not argv or remaining == 0:
        return None
    executable = posixpath.basename(argv[0])
    arguments = argv[1:]
    if executable in {"command", "env", "exec", "sudo"}:
        while arguments and (
            arguments[0] == "--"
            or (executable == "env" and _ASSIGNMENT.match(arguments[0]))
            or (executable == "sudo" and arguments[0] == "-n")
        ):
            arguments = arguments[1:]
        return _command_risk(arguments, remaining - 1)
    if executable in _SHELLS and len(arguments) >= 2 and re.fullmatch(r"-[il]*c", arguments[0]):
        return _source_risk(arguments[1], remaining - 1)
    if executable == "rm":
        return _recursive_deletion_risk(arguments)
    if {"--help", "--version"}.intersection(arguments):
        return None
    if executable in _MACHINE_ACTIONS:
        informational = {"-c", "--show"} if executable == "shutdown" else {"-w", "--wtmp-only"}
        return None if informational.intersection(arguments) else _SHUTDOWN_REASON
    if executable == "systemctl":
        while arguments and arguments[0] in {"--no-wall", "--force", "-f"}:
            arguments = arguments[1:]
        if arguments and arguments[0] in _MACHINE_ACTIONS | {"kexec"}:
            return _SHUTDOWN_REASON
    if executable == "dd":
        return _DISK_REASON if any(
            arg.startswith("of=") and _is_block_device(arg[3:]) for arg in arguments
        ) else None
    if executable in {"mkfs", "mke2fs"} or executable.startswith("mkfs."):
        return _DISK_REASON if any(_is_block_device(target) for target in arguments) else None
    if executable == "wipefs" and {"-a", "--all"}.intersection(arguments):
        if not {"-n", "--no-act"}.intersection(arguments) and any(map(_is_block_device, arguments)):
            return _DISK_REASON
    return None


def _recursive_deletion_risk(arguments: list[str]) -> str | None:
    options, targets = [], []
    for index, argument in enumerate(arguments):
        if argument == "--":
            targets.extend(arguments[index + 1:])
            break
        (options if argument.startswith("-") else targets).append(argument)
    if {"--help", "--version"}.intersection(options):
        return None
    recursive = "--recursive" in options or any(
        re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", flag) for flag in options
    )
    if recursive and any(map(_protected_directory, targets)):
        return _DELETE_REASON
    return None


def _is_block_device(target: str) -> bool:
    return _DEVICE.fullmatch(posixpath.normpath(target)) is not None

def _source_risk(source: str, remaining: int = 8) -> str | None:
    for argv in _shell_commands(source):
        risk = _command_risk(argv, remaining)
        if risk is not None:
            return risk
    return None


async def check_posix_desktop_risk(operation: DesktopOperation) -> DesktopPermission:
    if operation.name == "desktop_start_process":
        command = operation.arguments["command"]
        risk = _source_risk(command) if isinstance(command, str) else _command_risk(command)
    elif operation.name == "desktop_terminal_input":
        text = operation.arguments["text"].replace("\r\n", "\n").replace("\r", "\n")
        risk = _source_risk(text)
    else:
        risk = None
    if risk is not None:
        return DesktopPermission("deny", risk)
    return await allow_pre_authorized_desktop_operation(operation)


def _windows_command_risk(command):
    if isinstance(command, str):
        for segment in re.split(r"[;|&\r\n]+", command):
            segment = segment.strip()
            if not segment or segment.startswith("#"):
                continue
            arguments = [part.strip("'\"") for part in re.findall(r'''"[^"\r\n]*"|'[^'\r\n]*'|\S+''', segment)]
            risk = _windows_command_risk(arguments)
            if risk:
                return risk
        return None
    if not command:
        return None
    executable = ntpath.basename(command[0]).lower().removesuffix(".exe")
    arguments = [value.casefold() for value in command[1:]]
    if executable in {"shutdown", "restart-computer", "stop-computer"} and not {"/?", "/a"}.intersection(arguments):
        return _SHUTDOWN_REASON
    if executable in {"clear-disk", "format-volume", "format", "diskpart", "initialize-disk"}:
        return _DISK_REASON
    if executable in {"powershell", "pwsh", "cmd"}:
        for index, argument in enumerate(arguments):
            if argument in {"-command", "-c", "/c", "/k"}:
                return _windows_command_risk(" ".join(command[index + 2:]))
    if executable in {"remove-item", "rm", "ri", "rmdir", "rd", "del"} and (
        "-recurse" in arguments or "/s" in arguments
    ):
        home = ntpath.normcase(os.environ.get("USERPROFILE", ""))
        for argument in arguments:
            path = ntpath.normpath(argument.rstrip("*")).casefold()
            if re.fullmatch(r"[a-z]:\\?", path) or path in {"\\", "~", "$env:userprofile", "$home", home}:
                return _DELETE_REASON
    return None


async def check_windows_desktop_risk(operation: DesktopOperation) -> DesktopPermission:
    if operation.name in {"desktop_start_process", "desktop_terminal_input"}:
        command = operation.arguments.get("command", operation.arguments.get("text"))
        risk = _windows_command_risk(command)
        if risk:
            return DesktopPermission("deny", risk)
    return await allow_pre_authorized_desktop_operation(operation)
