"""web.routes.network -- Camera scan (network discovery) and Panasonic
Easy-IP-Setup network configuration (Set IP / Reset to DHCP / Reboot).

Independent of the connect flow on purpose: Easy-IP-Setup targets a
discovered-but-not-yet-connected camera (see smart_reset/discovery.py).
"""

import asyncio
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from core.exceptions import CameraDiscoveryError
from smart_reset.camera_state import CameraSession
from web.routes.common import (
    _executor,
    _panasonic_udp_lock,
    _registry,
    _render_panel,
    _session,
    _watchdog_tasks,
)
from web.ws_manager import manager as ws_manager

router = APIRouter()


async def _watch_for_new_ip(
    session: CameraSession,
    mac: str,
    ip: str,
    port: str,
    transport,
    netmask: str = "",
    gateway: str = "",
    dns1: str = "",
    dns2: str = "",
) -> None:
    """
    Polls a camera's newly-configured IP (via a plain CGI query, not the UDP
    protocol) until it responds, then notifies the UI over the WebSocket log
    stream. A successful config-commit ack only means the camera accepted
    the change -- its network interface may take a few seconds to actually
    switch over, so this confirms the address is really reachable rather
    than leaving the user to guess or manually re-scan.

    On confirmation, also updates the IP/netmask/gateway/DNS fields and the
    selected-discovery "Old ..." row to the new values (so Change IP /
    Reboot can be used again right away, reflecting what was actually just
    set, without a manual re-scan) -- the top IP field is skipped while a
    real Connect session is active, so this background task can't clobber
    the Connected-status IP display out from under it.
    """
    loop = asyncio.get_running_loop()
    deadline = time.time() + 15.0
    while time.time() < deadline:
        model = await loop.run_in_executor(_executor, transport.query_camera_id, ip, port)
        if model:
            if not session.connected:
                session.ip = ip
                session.port = port
            if session.selected_discovery and session.selected_discovery.get("mac", "").upper() == mac.upper():
                session.selected_discovery["ip"] = ip
                session.selected_discovery["port"] = port
                if netmask:
                    session.selected_discovery["netmask"] = netmask
                if gateway:
                    session.selected_discovery["gateway"] = gateway
                if dns1:
                    session.selected_discovery["dns_primary"] = dns1
                if dns2:
                    session.selected_discovery["dns_secondary"] = dns2
                session.selected_discovery["label"] = f"{model} ({ip}:{port})"
            await ws_manager.broadcast_json({"type": "new_ip_confirmed", "ip": ip})
            return
        await asyncio.sleep(1.0)
    await ws_manager.broadcast_json({"type": "new_ip_unconfirmed", "ip": ip})


# ---------------------------------------------------------------------------
# Routes — Camera scan
# ---------------------------------------------------------------------------

@router.post("/api/camera/scan", response_class=HTMLResponse)
async def scan_cameras(request: Request):
    session = _session(request)
    if session.scan_in_progress:
        return _render_panel(request)
    session.scan_in_progress = True

    loop = asyncio.get_running_loop()
    transports = list(_registry(request).all_transports().items())

    async def _discover_one(name: str, transport):
        def _run():
            try:
                return transport.discover()
            except CameraDiscoveryError as exc:
                logging.error(f"Network scan [{name}] failed: {exc}")
                return []
            except Exception as exc:
                logging.error(f"Network scan [{name}] error: {exc}")
                return []
        if name == "panasonic":
            async with _panasonic_udp_lock:
                return await loop.run_in_executor(_executor, _run)
        return await loop.run_in_executor(_executor, _run)

    logging.info(f"Network scan started ({len(transports)} transport(s))...")
    try:
        results_list = await asyncio.gather(
            *[_discover_one(n, t) for n, t in transports]
        )
        # Merge results, deduplicate by IP. Tag each entry with the
        # transport name that found it -- the Configure-IP UI (Set IP /
        # Reboot Camera) only works for Panasonic, so it needs to know
        # which discovered cameras are eligible.
        seen_ips: set[str] = set()
        merged: list[dict] = []
        for (name, _transport), results in zip(transports, results_list):
            for cam in results:
                if cam["ip"] not in seen_ips:
                    seen_ips.add(cam["ip"])
                    cam["protocol"] = name
                    merged.append(cam)
        session.discovered_cameras = merged
        session.selected_discovery = None
        session.selected_discovery_index = None
        logging.info(f"Network scan complete: {len(merged)} camera(s) found.")
    except Exception as exc:
        logging.error(f"Network scan error: {exc}")
        session.discovered_cameras = []
        session.selected_discovery = None
        session.selected_discovery_index = None
    finally:
        session.scan_in_progress = False

    return _render_panel(request)


# ---------------------------------------------------------------------------
# Routes — Network configuration (set static IP / reset to DHCP)
#
# Independent of the connect flow on purpose: Easy-IP-Setup targets a
# discovered-but-not-yet-connected camera (see smart_reset/discovery.py).
# ---------------------------------------------------------------------------

def _find_discovered_camera(session: CameraSession, mac: str) -> dict | None:
    for cam in session.discovered_cameras:
        if cam.get("mac", "").upper() == mac.upper():
            return cam
    return None


def _parse_mac(mac: str) -> list[int] | None:
    try:
        parts = [int(p, 16) for p in mac.replace("-", ":").split(":")]
    except ValueError:
        return None
    return parts if len(parts) == 6 else None


@router.post("/api/camera/discovered/select", response_class=HTMLResponse)
async def select_discovered_camera(request: Request):
    """
    Records which discovered camera is picked in the Configure-IP dropdown,
    so the selection (and the Old IP / MAC / netmask / … fields derived
    from it) survives any subsequent full-panel re-render, e.g. Connect.

    Identified by list index rather than MAC: BirdDog/P2 discovery results
    have no "mac" field at all (only Panasonic's does), so MAC can't serve
    as a universal selection key.
    """
    session = _session(request)
    form = await request.form()
    idx_raw = (form.get("idx") or "").strip()
    cam = None
    idx = None
    if idx_raw.isdigit():
        i = int(idx_raw)
        if 0 <= i < len(session.discovered_cameras):
            idx = i
            cam = session.discovered_cameras[i]
    session.selected_discovery = cam
    session.selected_discovery_index = idx
    if cam:
        session.ip = cam.get("ip", "")
        session.port = cam.get("port", "")
    return _render_panel(request)


@router.post("/api/camera/network/set", response_class=HTMLResponse)
async def set_camera_network(request: Request):
    session = _session(request)
    if session.network_config_in_progress:
        return _render_panel(request)

    form = await request.form()
    mac = (form.get("mac") or "").strip()
    current_ip = (form.get("current_ip") or "").strip()
    ip = (form.get("ip") or "").strip()
    netmask = (form.get("netmask") or "").strip()
    gateway = (form.get("gateway") or "").strip()
    dns1 = (form.get("dns1") or "0.0.0.0").strip()
    dns2 = (form.get("dns2") or "0.0.0.0").strip()
    port_raw = (form.get("port") or "80").strip()

    mac_bytes = _parse_mac(mac)
    if not mac_bytes or not current_ip or not ip or not netmask or not gateway:
        return _render_panel(
            request, error="MAC, current IP, IP, netmask and gateway are required."
        )
    try:
        port = int(port_raw)
    except ValueError:
        return _render_panel(request, error=f"Invalid port: {port_raw}")

    transport = _registry(request).resolve_transport("panasonic")
    if transport is None:
        return _render_panel(request, error="Panasonic transport not available.")

    discovered = _find_discovered_camera(session, mac)
    extra_tlvs = discovered.get("extra_tlvs") if discovered else None

    session.network_config_in_progress = True
    logging.info(f"Setting static network config on {mac} ({current_ip} -> {ip})...")
    loop = asyncio.get_running_loop()
    try:
        async with _panasonic_udp_lock:
            result = await loop.run_in_executor(
                _executor,
                lambda: transport.set_static_network(
                    mac_bytes, current_ip, ip, netmask, gateway, dns1, dns2, port,
                    extra_tlvs=extra_tlvs,
                ),
            )
    except Exception as exc:
        logging.error(f"Network config error: {exc}")
        result = {"success": False, "ack_statuses": [], "error": str(exc)}
    finally:
        session.network_config_in_progress = False

    if not result.get("success"):
        error = result.get("error")
        if not error:
            if not result.get("ack_statuses"):
                error = (
                    'Camera did not respond -- likely outside the 20-minute '
                    'Easy-IP-Setup window after boot. Click "Reboot Camera" to '
                    'refresh it, then try again.'
                )
            else:
                error = (
                    f"Camera did not accept the new configuration "
                    f"(ack: {result.get('ack_statuses')})."
                )
        logging.error(f"Network config failed for {mac}: {error}")
        return _render_panel(request, error=error)

    logging.info(f"Network config accepted for {mac}: {ip}")
    watchdog = asyncio.create_task(
        _watch_for_new_ip(
            session, mac, ip, port_raw, transport,
            netmask=netmask, gateway=gateway, dns1=dns1, dns2=dns2,
        )
    )
    _watchdog_tasks.add(watchdog)
    watchdog.add_done_callback(_watchdog_tasks.discard)
    return _render_panel(request)


@router.post("/api/camera/set-title", response_class=HTMLResponse)
async def set_camera_title(request: Request):
    """
    Sets the connected camera's name/title (OSJ:5C) -- a standalone action,
    independent of Configure IP. Intended workflow: find camera -> set IP ->
    connect + Reset Camera -> set name (see CLAUDE.md, "Camera title").
    """
    session = _session(request)
    if not session.connected:
        return _render_panel(request)

    form = await request.form()
    name = (form.get("name") or "").strip()
    if not name:
        return _render_panel(request, error="Enter a camera name.")

    module = _registry(request).resolve_module(session.camera_id) if session.camera_id else None
    if module is None or not getattr(module, "SUPPORTS_CAMERA_TITLE", False):
        return _render_panel(
            request, error="This camera model does not support setting the camera title."
        )

    transport = _registry(request).resolve_transport_for_module(module)
    if transport is None:
        return _render_panel(request, error="Panasonic transport not available.")

    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(
        _executor, transport.set_camera_title, session.ip, session.port, name
    )
    if not ok:
        logging.error(f"Camera title failed for {session.ip}: {name!r}")
        return _render_panel(request, error=f"Camera did not accept the new title ({name!r}).")

    session.camera_title = name
    logging.info(f"Camera title set for {session.ip}: {name!r}")
    return _render_panel(request)


@router.post("/api/camera/network/reset-dhcp", response_class=HTMLResponse)
async def reset_camera_network_to_dhcp(request: Request):
    session = _session(request)
    if session.network_config_in_progress:
        return _render_panel(request)

    form = await request.form()
    mac = (form.get("mac") or "").strip()
    current_ip = (form.get("current_ip") or "").strip()

    mac_bytes = _parse_mac(mac)
    if not mac_bytes or not current_ip:
        return _render_panel(request, error="MAC and current IP are required.")

    transport = _registry(request).resolve_transport("panasonic")
    if transport is None:
        return _render_panel(request, error="Panasonic transport not available.")

    discovered = _find_discovered_camera(session, mac)
    extra_tlvs = discovered.get("extra_tlvs") if discovered else None

    session.network_config_in_progress = True
    logging.info(f"Resetting {mac} ({current_ip}) to DHCP...")
    loop = asyncio.get_running_loop()
    try:
        async with _panasonic_udp_lock:
            result = await loop.run_in_executor(
                _executor,
                lambda: transport.reset_to_dhcp(mac_bytes, current_ip, extra_tlvs=extra_tlvs),
            )
    except Exception as exc:
        logging.error(f"DHCP reset error: {exc}")
        result = {"success": False, "ack_statuses": [], "error": str(exc)}
    finally:
        session.network_config_in_progress = False

    if not result.get("success"):
        error = result.get("error")
        if not error:
            if not result.get("ack_statuses"):
                error = (
                    'Camera did not respond -- likely outside the 20-minute '
                    'Easy-IP-Setup window after boot. Click "Reboot Camera" to '
                    'refresh it, then try again.'
                )
            else:
                error = (
                    f"Camera did not accept the DHCP reset "
                    f"(ack: {result.get('ack_statuses')})."
                )
        logging.error(f"DHCP reset failed for {mac}: {error}")
        return _render_panel(request, error=error)

    logging.info(f"DHCP reset accepted for {mac}.")
    return _render_panel(request)


@router.post("/api/camera/reboot", response_class=HTMLResponse)
async def reboot_camera(request: Request):
    session = _session(request)
    if session.network_config_in_progress:
        return _render_panel(request)

    form = await request.form()
    current_ip = (form.get("current_ip") or "").strip()
    port_raw = (form.get("port") or "80").strip()
    username = (form.get("reboot_username") or "").strip()
    password = form.get("reboot_password") or ""
    if not current_ip:
        return _render_panel(request, error="Current IP is required.")
    if not username or not password:
        return _render_panel(
            request, error="Admin username and password are required to reboot the camera."
        )

    transport = _registry(request).resolve_transport("panasonic")
    if transport is None:
        return _render_panel(request, error="Panasonic transport not available.")

    session.network_config_in_progress = True
    logging.info(f"Rebooting camera at {current_ip}...")
    loop = asyncio.get_running_loop()
    try:
        ok = await loop.run_in_executor(
            _executor, transport.reboot, current_ip, port_raw, username, password
        )
    finally:
        session.network_config_in_progress = False

    if not ok:
        return _render_panel(
            request,
            error=(
                f"Camera at {current_ip} did not accept the reboot command "
                f"(check admin username/password)."
            ),
        )

    logging.info(f"Reboot accepted for {current_ip}.")
    return _render_panel(request)
