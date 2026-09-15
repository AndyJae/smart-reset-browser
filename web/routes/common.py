"""web.routes.common -- shared foundations for the split-out route modules.

No dependency on web.app, so route modules and app.py can both import from
here without a circular import.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from core.registry import PluginRegistry
from smart_reset.camera_state import CameraSession

BASE_DIR = Path(__file__).parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_executor = ThreadPoolExecutor(max_workers=4)

# Panasonic UDP discovery (Scan Network) and the Easy-IP-Setup network-config
# protocol (Set IP / Reset to DHCP) share fixed, SO_REUSEADDR-bound UDP ports
# (10669/10670) on the camera's own wire protocol -- if both run at the same
# time, a real camera's reply can be delivered to the wrong socket and the
# scan silently reports no camera found. This lock serializes the two so
# they never have live sockets on those ports simultaneously.
_panasonic_udp_lock = asyncio.Lock()

# Background "watchdog" tasks polling a camera's newly-set IP until it
# responds (see web.routes.network._watch_for_new_ip). asyncio.create_task()
# doesn't keep a strong reference on its own -- tracked here so a task can't
# be garbage collected mid-poll after the triggering HTTP request has already
# returned.
_watchdog_tasks: set[asyncio.Task] = set()


def _session(request: Request) -> CameraSession:
    return request.app.state.session


def _registry(request: Request) -> PluginRegistry:
    return request.app.state.registry


_DEFAULT_UI_LAYOUT = [
    ("knee",       "flare",   "gamma",         "gamma"),
    ("drs",        "auto_iris","auto_focus",    "color_temp"),
    ("white_clip", "matrix",  "linear_matrix", "linear_matrix"),
]

_DEFAULT_UI_BUTTONS = {
    "knee":          {"on": "", "off": ""},
    "flare":         {"on": "", "off": ""},
    "gamma":         {"on": "", "off": ""},
    "drs":           {"on": "", "off": ""},
    "auto_iris":     {"on": "", "off": ""},
    "auto_focus":    {"on": "", "off": ""},
    "white_clip":    {"on": "", "off": ""},
    "matrix":        {"on": "", "off": ""},
    "linear_matrix": {"on": "", "off": ""},
    "awb_black":     {"cmd": ""},
    "aww_white":     {"cmd": ""},
}


def _render_panel(request: Request, **extra):
    session: CameraSession = _session(request)
    module = _registry(request).resolve_module(session.camera_id)
    ui_buttons = getattr(module, "UI_BUTTONS", {}) if module else _DEFAULT_UI_BUTTONS
    ui_dropdowns = getattr(module, "UI_DROPDOWNS", {}) if module else {}

    ui_dropdowns_sync = set(getattr(module, "UI_BUTTON_DROPDOWN_SYNC", {}).keys()) if module else set()
    ui_button_labels = getattr(module, "UI_BUTTON_LABELS", {}) if module else {}
    ui_button_conditions = getattr(module, "UI_BUTTON_CONDITIONS", {}) if module else {}
    ui_dropdown_conditions = getattr(module, "UI_DROPDOWN_CONDITIONS", {}) if module else {}
    for _gate_keys in ui_dropdown_conditions.values():
        ui_dropdowns_sync.update(_gate_keys)
    ui_layout = getattr(module, "UI_LAYOUT", None) if module else None
    if ui_layout is None:
        ui_layout = _DEFAULT_UI_LAYOUT
    ui_balance_dropdown = getattr(module, "UI_BALANCE_DROPDOWN", None) if module else None
    ctx = {
        "request": request,
        "session": session,
        "ui_buttons": ui_buttons,
        "ui_dropdowns": ui_dropdowns,
        "ui_dropdowns_sync": ui_dropdowns_sync,
        "ui_button_labels": ui_button_labels,
        "ui_button_conditions": ui_button_conditions,
        "ui_dropdown_conditions": ui_dropdown_conditions,
        "ui_layout": ui_layout,
        "ui_balance_dropdown": ui_balance_dropdown,
        "supports_preset_delete": bool(module and getattr(module, "SUPPORTS_PRESET_DELETE", False)),
        "supports_osd_toggle": bool(module and getattr(module, "SUPPORTS_OSD_TOGGLE", False)),
        "supports_osd_trigger": bool(module and getattr(module, "SUPPORTS_OSD_TRIGGER", False)),
        "supports_camera_title": bool(module and getattr(module, "SUPPORTS_CAMERA_TITLE", False)),
        **extra,
    }
    return templates.TemplateResponse("partials/camera_panel.html", ctx)
