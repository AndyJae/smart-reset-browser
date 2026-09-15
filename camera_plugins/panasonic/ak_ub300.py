"""
camera_plugins/panasonic/ak_ub300.py — Panasonic AK-UB300

Studio box 4K camera (B4 lens mount).
Distinct features vs PTZ line: selectable gain regions (LOW/MID/HIGH),
Super Gain, dual matrix tables (A/B), skin tone detail, haze reduction,
HLG gamma modes, and 4K crop area selection.
Commands from Panasonic HD/4K Integrated Camera Interface Specifications v1.12 (2020).
Helper functions come from camera_plugins/panasonic/base.py.
"""

from camera_plugins.panasonic.base import (
    PROTOCOL,
    apply_reset_commands as _apply_reset_commands,
    build_entries as _build_entries,
    ensure_dropdown_value as _ensure_dropdown_value,
    filter_entries as _filter_entries,
    skip_reset_commands as _skip_reset_commands,
)

CAMERA_ID         = "AK-UB300"
CAMERA_ID_ALIASES = ["AK-UB300GJ", "AK-UB300EJ"]
DISPLAY_NAME      = "Panasonic AK-UB300"
SUPPORTS_OSD_TOGGLE = True

# ---------------------------------------------------------------------------
# RESET_COMMANDS
# ---------------------------------------------------------------------------

RESET_COMMANDS = [
    # Gain — AK-UB300 uses OGS to select the active gain region (L/M/H) and
    # a separate per-region level command for each (OSA:50/51/52 = LOW/MID/
    # HIGH), not the generic OGU used by every other Panasonic module here.
    # Spec-verified (HDIntegratedCamera_InterfaceSpecifications-E.pdf §3.2.6,
    # "Gain select"/"LOW gain"/"MID gain"/"HIGH gain" — all four commands
    # marked "Only enabled for the AK-UB300"; OGU has no AK-UB300 entry in
    # that spec at all). Reset to GAIN SELECT=M and 0dB (0x7C) in all three
    # regions, so the region select doesn't matter for the reset outcome.
    ("GAIN SELECT",                      "OGS", "01", "1"),    # 0=LOW 1=MID 2=HIGH
    ("LOW GAIN",                         "OSA", "50", "7C"),   # 0dB
    ("MID GAIN",                         "OSA", "51", "7C"),   # 0dB
    ("HIGH GAIN",                        "OSA", "52", "7C"),   # 0dB
    ("SUPER GAIN",                       "OSI", "28", "0"),    # Super Gain OFF
    # Gamma
    ("GAMMA MODE",                       "OSG", "86", "0"),    # 0=HD
    ("BLACK GAMMA",                      "OSA", "07", "80"),
    ("BLACK GAMMA RANGE",                "OSJ", "1B", "1"),
    # Matrix — table A is active; table select via OSE:50 (0=A, 1=B).
    # No "MATRIX TYPE" (OSE:31) entry here — that command is spec-verified
    # as "Only supported by the AW-HE120/AW-HE130/AW-HR140/AW-HE40/AW-UE70/
    # AW-HE42/AW-UE150" (§3.2.7.3), AK-UB300 is not in that list. AK-UB300
    # has its own, differently-shaped "Color matrix" On/Off toggle
    # (OSG:A0) instead — not wired in here, see _run_reset_sequence.
    ("MATRIX TABLE",                     "OSE", "50", "0"),    # 0=A 1=B
    # DRS
    ("DRS",                              "OSE", "33", "0"),
    # Chroma
    ("CHROMA LEVEL",                     "OSD", "B0", "80"),
    # Knee
    ("KNEE MODE",                        "OSA", "2D", "1"),
    ("KNEE POINT",                       "OSA", "20", "80"),
    ("KNEE SLOPE",                       "OSA", "24", "63"),
    ("KNEE MODE",                        "OSA", "2D", "0"),
    # Detail
    ("DNR",                              "OSD", "3A", "00"),
    ("MASTER DETAIL",                    "OSA", "30", "80"),
    ("KNEE APERTURE LEVEL",              "OSG", "3F", "02"),
    ("DETAIL GAIN (+)",                  "OSA", "38", "80"),
    ("DETAIL GAIN (-)",                  "OSA", "39", "80"),
    # Haze reduction (box camera feature)
    ("HAZE REDUCTION",                   "OSI", "50", "0"),    # 0=OFF
    # 12-zone colour correction — saturation
    ("COLOR CORRECTION G SATURATION",    "OSD", "8E", "80"),
    ("COLOR CORRECTION G_CY SATURATION", "OSD", "90", "80"),
    ("COLOR CORRECTION CY SATURATION",   "OSD", "92", "80"),
    ("COLOR CORRECTION CY_B SATURATION", "OSD", "94", "80"),
    ("COLOR CORRECTION B SATURATION",    "OSD", "96", "80"),
    ("COLOR CORRECTION B_MG SATURATION", "OSD", "80", "80"),
    ("COLOR CORRECTION MG SATURATION",   "OSD", "82", "80"),
    ("COLOR CORRECTION MG_R SATURATION", "OSD", "84", "80"),
    ("COLOR CORRECTION R SATURATION",    "OSD", "86", "80"),
    ("COLOR CORRECTION R_YE SATURATION", "OSD", "88", "80"),
    ("COLOR CORRECTION YE SATURATION",   "OSD", "8A", "80"),
    ("COLOR CORRECTION YE_G SATURATION", "OSD", "8C", "80"),
    # 12-zone colour correction — phase
    ("COLOR CORRECTION G PHASE",         "OSD", "8F", "80"),
    ("COLOR CORRECTION G_CY PHASE",      "OSD", "91", "80"),
    ("COLOR CORRECTION CY PHASE",        "OSD", "93", "80"),
    ("COLOR CORRECTION CY_B PHASE",      "OSD", "95", "80"),
    ("COLOR CORRECTION B PHASE",         "OSD", "97", "80"),
    ("COLOR CORRECTION B_MG PHASE",      "OSD", "81", "80"),
    ("COLOR CORRECTION MG PHASE",        "OSD", "83", "80"),
    ("COLOR CORRECTION MG_R PHASE",      "OSD", "85", "80"),
    ("COLOR CORRECTION R PHASE",         "OSD", "87", "80"),
    ("COLOR CORRECTION R_YE PHASE",      "OSD", "89", "80"),
    ("COLOR CORRECTION YE PHASE",        "OSD", "8B", "80"),
    ("COLOR CORRECTION YE_G PHASE",      "OSD", "8D", "80"),
    # Picture level
    ("PICTURE LEVEL",                    "OSD", "48", "32"),
    # Skin tone detail
    ("SKIN TONE DETAIL",                 "OSA", "40", "1"),
    ("SKIN DETAIL EFFECT",               "OSD", "A3", "80"),
    ("SKIN TONE DETAIL",                 "OSA", "40", "0"),
]

# ---------------------------------------------------------------------------
# UI definition
# ---------------------------------------------------------------------------

UI_BUTTONS = {
    "auto_iris":   {"on": "ORS:1",    "off": "ORS:0"},
    "awb_black":   {"cmd": "OAS"},
    "aww_white":   {"cmd": "OWS"},
    "drs":         {"on": "OSE:33:1", "off": "OSE:33:0"},
    "knee":        {"on": "OSA:2D:1", "off": "OSA:2D:0"},
    "super_gain":  {"on": "OSI:28:1", "off": "OSI:28:0"},
    "osd":         {"on": "DUS:1",    "off": "DUS:0"},
}

UI_BUTTON_LABELS = {
    "auto_iris":   "Auto Iris",
    "drs":         "DRS",
    "knee":        "Knee",
    "awb_black":   "ABB (Black)",
    "aww_white":   "AWW (White)",
    "super_gain":  "Super Gain",
    "osd":         "OSD",
}

UI_LAYOUT = [
    ("knee", "drs",        "auto_iris", "gamma"),
    (None,   "super_gain", None,        "color_temp"),
    (None,   None,         None,        "gain_select"),
]

UI_DROPDOWNS = {
    "color_temp": [
        ("White Balance is AWB A",        "OAW:1"),
        ("White Balance is AWB B",        "OAW:2"),
        ("White Balance is Preset 3200K", "OAW:4"),
        ("White Balance is Preset 5600K", "OAW:5"),
        ("White Balance is VAR",          "OAW:9"),
        ("White Balance is ATW",          "OAW:0"),
    ],
    "gamma": [
        ("Gamma is HD",         "OSG:86:0"),
        ("Gamma is FILMLIKE 1", "OSG:86:1"),
        ("Gamma is FILMLIKE 2", "OSG:86:2"),
        ("Gamma is FILMLIKE 3", "OSG:86:3"),
        ("Gamma is FILM REC",   "OSG:86:4"),
        ("Gamma is VIDEO REC",  "OSG:86:5"),
    ],
    "gain_select": [
        ("Gain Region is LOW",  "OGS:01:0"),
        ("Gain Region is MID",  "OGS:01:1"),
        ("Gain Region is HIGH", "OGS:01:2"),
    ],
}

AWW_REQUIRED_OPTIONS = ["White Balance is AWB A", "White Balance is AWB B"]

BALANCE_COMPLETION_QUERIES = {
    "awb_black": "QAW",
    "aww_white": "QAW",
}

UI_FEATURE_QUERIES = {
    "auto_iris":  "QRS",
    "drs":        "QSE:33",
    "knee":       "QSA:2D",
    "super_gain": "QSI:28",
    "osd":        "QUS",
}

UI_DROPDOWN_QUERIES = {
    "color_temp":  "QAW",
    "gamma":       "QSG:86",
    "gain_select": "QGS:01",
}

POST_RESET_FEATURE_STATES = [
    ("auto_iris",  True),
    ("drs",        False),
    ("knee",       False),
    ("super_gain", False),
]

POST_RESET_DROPDOWN_DEFAULTS = {
    "color_temp":  "White Balance is ATW",
    "gamma":       "Gamma is HD",
    "gain_select": "Gain Region is MID",
}

POST_RESET_STATUS_QUERIES = [
    ("Auto Iris",    "QRS"),
    ("DRS",          "QSE:33"),
    ("Knee",         "QSA:2D"),
    ("Super Gain",   "QSI:28"),
    ("White Balance Mode", "QAW"),
    ("Gamma Mode",   "QSG:86"),
    ("Gain Region",  "QGS:01"),
]

# ---------------------------------------------------------------------------
# Command key sets
# ---------------------------------------------------------------------------

_COLOR_CORRECT_KEYS = {
    ("OSD", "80"), ("OSD", "81"), ("OSD", "82"), ("OSD", "83"),
    ("OSD", "84"), ("OSD", "85"), ("OSD", "86"), ("OSD", "87"),
    ("OSD", "88"), ("OSD", "89"), ("OSD", "8A"), ("OSD", "8B"),
    ("OSD", "8C"), ("OSD", "8D"), ("OSD", "8E"), ("OSD", "8F"),
    ("OSD", "90"), ("OSD", "91"), ("OSD", "92"), ("OSD", "93"),
    ("OSD", "94"), ("OSD", "95"), ("OSD", "96"), ("OSD", "97"),
}

# ---------------------------------------------------------------------------
# Reset logic
# ---------------------------------------------------------------------------

def _prepare_reset_environment(context) -> dict:
    prep = {
        "gain_select_mid": False,
        "super_gain_off":  False,
        "nd_through":      False,
        "gamma_mode_hd":   False,
    }

    context.logging.info("Reset prep: setting GAIN SELECT to MID")
    prep["gain_select_mid"] = _ensure_dropdown_value(
        context, "GAIN SELECT", "QGS:01", "OGS:01", "1"
    )

    context.logging.info("Reset prep: setting SUPER GAIN OFF")
    prep["super_gain_off"] = _ensure_dropdown_value(
        context, "SUPER GAIN", "QSI:28", "OSI:28", "0"
    )

    context.logging.info("Reset prep: setting ND FILTER THROUGH")
    prep["nd_through"] = _ensure_dropdown_value(
        context, "ND FILTER", "QFT", "OFT", "0"
    )

    context.logging.info("Reset prep: setting GAMMA MODE to HD")
    prep["gamma_mode_hd"] = _ensure_dropdown_value(
        context, "GAMMA MODE", "QSG:86", "OSG:86", "0"
    )

    return prep


def _run_reset_sequence(context, prep: dict) -> None:
    entries = _build_entries(RESET_COMMANDS)

    color_correct = _filter_entries(entries, _COLOR_CORRECT_KEYS)

    handled: set[int] = set()

    def _mark(*groups):
        for g in groups:
            for e in g:
                handled.add(e["index"])

    gamma_blocker = not prep.get("gamma_mode_hd", False)
    if color_correct:
        if gamma_blocker:
            _skip_reset_commands(
                context, color_correct,
                "GAMMA MODE could not be confirmed as HD",
            )
        else:
            _apply_reset_commands(context, color_correct)
        _mark(color_correct)

    remaining = [e for e in entries if e["index"] not in handled]
    _apply_reset_commands(context, remaining)


def run_reset(context) -> None:
    prep = _prepare_reset_environment(context)
    _run_reset_sequence(context, prep)
