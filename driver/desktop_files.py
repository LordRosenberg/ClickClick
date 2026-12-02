"""Structured filesystem operations for the desktop user and OSWorld guest."""

import json
import os
from pathlib import Path
import stat
import sys
import tempfile


OUTPUT_BYTES = 32768
MAX_EDIT_BYTES = 4 * 1024 * 1024


def scoped_path(value, work, roots):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Invalid desktop path")
    if value == "~" or value.startswith("~/") or (os.name == "nt" and value.startswith("~\\")):
        value = str(roots[0]) + value[1:]
    requested = Path(value)
    if os.name == "nt" and ((requested.anchor and not requested.is_absolute())
                            or requested.drive.startswith("\\\\")
                            or any(":" in part for part in requested.parts[1:] if requested.anchor)
                            or (not requested.anchor and ":" in value)):
        raise ValueError("Use a local desktop path without a drive-relative path or alternate data stream")
    path = (work / requested).resolve()
    if not any(path.is_relative_to(root) for root in roots):
        raise ValueError("Path is outside the desktop task workspace and home directory")
    return path


def run_file_action(action, options, work, roots):
    path = scoped_path(options["path"], work, roots)
    if action == "desktop_list_files":
        entries = []
        with os.scandir(path) as children:
            for item in children:
                if len(entries) == 200:
                    return {"entries": entries, "truncated": True}
                kind = "directory" if item.is_dir(follow_symlinks=False) else "file"
                entries.append({"name": item.name, "kind": "symlink" if item.is_symlink() else kind})
        return {"entries": entries, "truncated": False}
    if action == "desktop_read_file":
        offset = options["offset"]
        with path.open("rb") as stream:
            stream.seek(offset)
            chunk = stream.read(OUTPUT_BYTES + 1)
        end = min(len(chunk), OUTPUT_BYTES)
        if len(chunk) > end:
            while end > 0 and chunk[end] & 0xC0 == 0x80:
                end -= 1
        return {"text": chunk[:end].decode("utf-8", errors="replace"), "offset": offset + end,
                "truncated": len(chunk) > end}
    if action == "desktop_search_files":
        matches = []
        visited = 0
        candidates = os.walk(path, followlinks=False) if path.is_dir() else [
            (str(path.parent), [], [path.name]),
        ]
        for parent, folders, files in candidates:
            if os.name == "nt":
                # os.walk on Python 3.11 may follow Windows junctions even with followlinks=False.
                for name in folders[:]:
                    try:
                        attrs = Path(parent, name).lstat().st_file_attributes
                    except OSError:
                        attrs = stat.FILE_ATTRIBUTE_REPARSE_POINT
                    if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        folders.remove(name)
            folders[:] = [name for name in folders if not name.startswith(".")]
            for filename in files:
                visited += 1
                if visited > 2000 or len(matches) >= 100:
                    return {"matches": matches, "truncated": True}
                candidate = Path(parent) / filename
                try:
                    metadata = candidate.lstat()
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_EDIT_BYTES:
                        continue
                    with candidate.open(encoding="utf-8") as stream:
                        for number, line in enumerate(stream, 1):
                            if options["text"] in line:
                                matches.append({"path": str(candidate), "line": number, "text": line.strip()[:512]})
                                if len(matches) >= 100:
                                    return {"matches": matches, "truncated": True}
                except (OSError, UnicodeError):
                    continue
        return {"matches": matches, "truncated": False}
    original = None
    if action == "desktop_edit_file":
        with path.open("rb") as stream:
            original = stream.read(MAX_EDIT_BYTES + 1)
        if len(original) > MAX_EDIT_BYTES:
            raise ValueError("File is too large for an exact text replacement")
        content = original.decode("utf-8")
        if content.count(options["original"]) != 1:
            raise ValueError("Expected the original text at exactly one location")
        updated = content.replace(options["original"], options["text"], 1)
    elif action == "desktop_write_file":
        updated = options["text"]
    else:
        raise ValueError("Unknown desktop file operation")
    data = updated.encode("utf-8")
    if len(data) > MAX_EDIT_BYTES:
        raise ValueError("Replacement exceeds the desktop file tool size limit")
    fd, scratch = tempfile.mkstemp(prefix=".clickclick-write-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if path.exists() and hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), stat.S_IMODE(path.stat().st_mode) & 0o777)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if original is not None and path.read_bytes() != original:
            raise ValueError("The file changed during the edit")
        os.replace(scratch, path)
    finally:
        Path(scratch).unlink(missing_ok=True)
    return {"path": str(path), "bytes_written": len(data)}


if __name__ == "__main__":
    try:
        request = json.load(sys.stdin)
        result = run_file_action(
            request["name"], request["arguments"], Path(request["work"]), tuple(map(Path, request["roots"])),
        )
        print(json.dumps({"status": "succeeded", "data": result}))
    except (ValueError, RuntimeError, OSError) as error:
        print(json.dumps({"status": "precondition_not_met", "error": "desktop_file_error", "summary": str(error)}))
