"""Input capabilities shared by desktop backends."""

DESKTOP_KEYS = (
    "enter", "delete", "escape", "tab", "left", "right", "up", "down",
    "home", "end", "page_up", "page_down",
)
_EDIT_SHORTCUT_KEYS = ("a", "c", "d", "f", "s", "v", "x", "z")
_SHIFT_SHORTCUT_KEYS = ("tab", "left", "right", "up", "down", "home", "end")
MAX_LITERAL_TEXT = 4096
X11_LITERAL_INPUT = {
    "mode": "x11_keys_clipboard_or_focused_insert", "unicode": True, "multiline": True, "tabs": True,
    "max_length": MAX_LITERAL_TEXT, "length_unit": "unicode_code_points",
    "clipboard_must_be_unowned": True,
    "tab_and_newline_require_editable_focus": True,
}


def edit_key_chords(primary: str) -> tuple[str, ...]:
    redo = "ctrl+shift+z" if primary == "ctrl" else "shift+meta+z"
    return (
        *(f"{primary}+{key}" for key in _EDIT_SHORTCUT_KEYS),
        *(f"shift+{key}" for key in _SHIFT_SHORTCUT_KEYS),
        redo,
    )


def literal_text_valid(value: str, *, max_length: int, length_unit: str) -> bool:
    if not value or any(
        (char < " " and char not in "\n\t") or "\x7f" <= char <= "\x9f" or "\ud800" <= char <= "\udfff"
        for char in value.replace("\r\n", "\n")
    ):
        return False
    length = len(value.encode("utf-16-le")) // 2 if length_unit == "utf16_code_units" else len(value)
    return length <= max_length


def short_ascii(value: str) -> bool:
    return 0 < len(value) <= 512 and all(32 <= ord(char) <= 126 for char in value)
