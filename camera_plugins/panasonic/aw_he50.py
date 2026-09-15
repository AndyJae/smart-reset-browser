"""
camera_plugins/panasonic/aw_he50.py — Panasonic AW-HE50 series

Older-generation compact HD PTZ camera (circa 2011).
Simpler feature set than HE120/HE130: no filmlike gamma, no adaptive matrix,
no colour correction zones, no knee aperture, no skin tone detail.
Commands from Panasonic HD/4K Integrated Camera Interface Specifications v1.12 (2020).
Helper functions come from camera_plugins/panasonic/base.py.
"""

from camera_plugins.panasonic.base import (
    PROTOCOL,
    apply_reset_commands as _apply_reset_commands,
    build_entries as _build_entries,
    ensure_dropdown_value as _ensure_dropdown_value,
)

CAMERA_ID         = "AW-HE50"
CAMERA_ID_ALIASES = ["AW-HE50H", "AW-HE50E", "AW-HE50S"]
DISPLAY_NAME      = "Panasonic AW-HE50"
SUPPORTS_OSD_TOGGLE = True
SUPPORTS_PRESET_DELETE = True

# ---------------------------------------------------------------------------
# RESET_COMMANDS
# ---------------------------------------------------------------------------

RESET_COMMANDS = [
    # DRS
    ("DRS",           "OSE", "33", "0"),
    # Chroma
    ("CHROMA LEVEL",  "OSD", "B0", "03"),
    # Detail
    ("DNR",           "OSD", "3A", "00"),
    ("MASTER DETAIL", "OSA", "30", "80"),
    # Picture level
    ("PICTURE LEVEL", "OSD", "48", "32"),
]

# ---------------------------------------------------------------------------
# UI definition
# ---------------------------------------------------------------------------

UI_BUTTONS = {
    "auto_focus": {"on": "OAF:1",    "off": "OAF:0"},
    "auto_iris":  {"on": "ORS:1",    "off": "ORS:0"},
    "awb_black":  {"cmd": "OAS"},
    "aww_white":  {"cmd": "OWS"},
    "drs":        {"on": "OSE:33:1", "off": "OSE:33:0"},
    "osd":        {"on": "DUS:1",    "off": "DUS:0"},
}

UI_BUTTON_LABELS = {
    "auto_focus": "Auto Focus",
    "auto_iris":  "Auto Iris",
    "drs":        "DRS",
    "osd":        "OSD",
    "awb_black":  "ABB (Black)",
    "aww_white":  "AWW (White)",
}

UI_LAYOUT = [
    ("drs", "auto_iris", "auto_focus", "color_temp"),
]

UI_DROPDOWNS = {
    "color_temp": [
        ("White Balance is AWB A", "OAW:1"),
        ("White Balance is AWB B", "OAW:2"),
        ("White Balance is ATW",   "OAW:0"),
    ],
}

AWW_REQUIRED_OPTIONS = ["White Balance is AWB A", "White Balance is AWB B"]

BALANCE_COMPLETION_QUERIES = {
    "awb_black": "QAW",
    "aww_white": "QAW",
}

UI_FEATURE_QUERIES = {
    "auto_focus": "QAF",
    "auto_iris":  "QRS",
    "drs":        "QSE:33",
    "osd":        "QUS",
}

UI_DROPDOWN_QUERIES = {
    "color_temp": "QAW",
}

POST_RESET_FEATURE_STATES = [
    ("auto_iris",  True),
    ("auto_focus", True),
    ("drs",        False),
]

POST_RESET_DROPDOWN_DEFAULTS = {
    "color_temp": "White Balance is ATW",
}

POST_RESET_STATUS_QUERIES = [
    ("Auto Iris",  "QRS"),
    ("Auto Focus", "QAF"),
    ("DRS",        "QSE:33"),
    ("White Balance Mode", "QAW"),
]

# ---------------------------------------------------------------------------
# Reset logic
# ---------------------------------------------------------------------------

def _prepare_reset_environment(context) -> dict:
    prep = {"gain_default": False}

    context.logging.info("Reset prep: setting GAIN to 0dB")
    prep["gain_default"] = _ensure_dropdown_value(
        context, "GAIN", "QGU", "OGU", "08"
    )

    return prep


def _run_reset_sequence(context, _prep: dict) -> None:
    entries = _build_entries(RESET_COMMANDS)
    _apply_reset_commands(context, entries)


def run_reset(context) -> None:
    prep = _prepare_reset_environment(context)
    _run_reset_sequence(context, prep)
