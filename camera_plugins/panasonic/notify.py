"""
camera_plugins/panasonic/notify.py — Parsing/matching for Panasonic camera
"update notification" pushes.

Pure functions, no FastAPI/session coupling — the camera opens a TCP
connection to a registered port and pushes a binary frame whenever any
client (including the camera's own web UI) changes a setting. See
docs/specs/AW-UE160_InterfaceSpecification_E.pdf §5-2 and
docs/specs/HDIntegratedCamera_InterfaceSpecifications-E.pdf §4.2 for the
frame format:

    Reserve(22B) Size(2B) Reserve(4B) info(<=504B) Reserve(24B)
    info = "\r\n" + <command-response-string> + "\r\n"   (e.g. "\r\nDCB:1\r\n")

The Size field's byte order is not documented anywhere in the spec PDFs
(checked all camera families in docs/specs/) — parsing here does not rely
on it at all, only on locating the CRLF-delimited command string by content.
"""

from __future__ import annotations

_HEADER_LEN = 22 + 2 + 4  # Reserve + Size + Reserve, before "Update notification information"


def parse_notification_frame(data: bytes) -> "str | None":
    """Extract the pushed command string (e.g. "OSA:0D:1") from a raw frame.

    Returns None if the frame is too short or doesn't contain a
    CRLF-delimited command after the fixed 28-byte header.
    """
    if len(data) <= _HEADER_LEN:
        return None
    parts = data[_HEADER_LEN:].split(b"\r\n", 2)
    if len(parts) < 2:
        return None
    cmd = parts[1].decode("ascii", errors="replace").strip()
    return cmd or None


def match_notification(module, cmd: str) -> "tuple[str, str, object] | None":
    """Match a pushed command string against a module's UI definitions.

    Returns (kind, key, value):
      - ("feature", key, bool)   — UI_BUTTONS[key] is a plain on/off toggle
      - ("dropdown", key, label) — UI_DROPDOWNS[key] contains (label, cmd)
      - ("cycle", key, idx)      — UI_BUTTONS[key]["cycle"][idx] uniquely
                                    contains cmd among that key's own states

    Returns None if cmd doesn't correspond to anything this app tracks
    (expected for most pushes — e.g. pan/tilt/zoom/gain changes this app
    doesn't expose in the UI) or if a cycle match is ambiguous (cmd shared
    by more than one state of the same cycle button).
    """
    ui_buttons = getattr(module, "UI_BUTTONS", {})

    for key, btn_def in ui_buttons.items():
        if not isinstance(btn_def, dict):
            continue
        if "on" in btn_def and "off" in btn_def:
            if cmd == btn_def["on"]:
                return ("feature", key, True)
            if cmd == btn_def["off"]:
                return ("feature", key, False)

    ui_dropdowns = getattr(module, "UI_DROPDOWNS", {})
    for key, entries in ui_dropdowns.items():
        for label, opt_cmd in entries:
            if opt_cmd == cmd:
                return ("dropdown", key, label)

    for key, btn_def in ui_buttons.items():
        if not isinstance(btn_def, dict):
            continue
        cycle = btn_def.get("cycle")
        if not cycle:
            continue
        matches = [idx for idx, state in enumerate(cycle) if cmd in state.get("cmd", [])]
        if len(matches) == 1:
            return ("cycle", key, matches[0])

    return None
