"""
tools/panasonic_emulator.py — Standalone Panasonic PTZ CGI camera emulator.

Emulates the Panasonic CGI protocol generically (GET /cgi-bin/aw_cam?cmd=...
and GET /cgi-bin/aw_ptz?cmd=...), so any camera module in
camera_plugins/panasonic/ can be pointed at it via the app's Connect form.
Not part of the smart-reset app itself — no changes to web/app.py or
camera_plugins/ needed.

The CGI wire format is identical across all Panasonic PTZ/studio models
(set: "cmd=O<sub>[:addr]:<data>&res=1", query: "cmd=Q<sub>[:addr]&res=1"),
so one generic key/value store handles every model in the registry —
switching models only changes what QID reports and resets the store.

Two servers in one process:
  - Control UI (always listening on --ui-port) — pick a model and a port,
    then Start/Stop the emulated camera. Stopping actually releases the
    camera port, so a Connect attempt while stopped gets a real
    connection-refused, same as an unplugged camera.
  - Camera CGI server (--port) — only listening while "started".

Run:
    python tools/panasonic_emulator.py [--ui-port 8080] [--port 8081]
Then open http://127.0.0.1:<ui-port>/ to pick a model and start the camera.
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from core.registry import PluginRegistry

registry = PluginRegistry()
registry.load_package("camera_plugins.panasonic", module_prefix="aw_")
registry.load_package("camera_plugins.panasonic", module_prefix="ak_")
MODEL_IDS = registry.registered_camera_ids()

if not MODEL_IDS:
    print("No Panasonic camera modules found in camera_plugins/panasonic/.")
    raise SystemExit(1)


class EmulatorState:
    def __init__(self, model_id: str):
        self.model_id = model_id
        self.values: dict[str, str] = {}
        self.prefixes: dict[str, str] = {}
        self.log: list[str] = []
        # Registered update-notification listeners: my_port -> client host.
        # Populated/cleared by GET /cgi-bin/event (connect=start/stop), see
        # "Camera information update notification" in the interface specs.
        self.listeners: dict[int, str] = {}

    def record(self, command: str) -> None:
        self.log.append(command)
        self.log = self.log[-50:]

    def reset(self, model_id: str) -> None:
        self.model_id = model_id
        self.values.clear()
        self.prefixes.clear()
        self.log.clear()
        self.listeners.clear()


state = EmulatorState(MODEL_IDS[0])


def _handle_command(command: str) -> str:
    """Generic Panasonic CGI dispatch — same logic for every model."""
    command = (command or "").strip().upper()
    if not command:
        return "ER1:00"

    state.record(command)

    if command == "QID":
        # Spec-bestaetigtes Antwortformat ist "OID:<Modell>", nicht
        # "AWTYPE:" (siehe AW-UE160_InterfaceSpecification, Kap. 9, sowie
        # C:\PTZ_Control\tools\panasonic_emulator.py). detect_model() in
        # camera_plugins/panasonic/transport.py sucht per Regex nach
        # "(AW|AK)-[A-Z0-9]+" irgendwo im Body, matcht also unveraendert.
        return f"OID:{state.model_id}"

    # Doppelpunkt-lose ptz-Befehle (#AXI/#GI/#R...) -- die generische
    # Doppelpunkt-Dispatch-Logik unten (Zeile "parts = body.split(':')")
    # deckt sie nicht ab, da sie keinen ":" enthalten; sie wuerden sonst nur
    # unveraendert zurueckechot statt korrekt beantwortet. Aktuell nutzt kein
    # Modul in diesem Repo #AXI/#GI/#R, ergaenzt fuer funktionale Gleichheit
    # mit C:\PTZ_Control\tools\panasonic_emulator.py (Iris-Steuerung dort).
    if command.startswith("#AXI") and len(command) == 7:
        state.values["AXI"] = command[4:]
        return f"axi{command[4:].lower()}"
    if command == "#GI":
        pos = state.values.get("AXI", "AAA")
        mode = state.values.get("RS", "0")  # Auto-Iris-Flag, per ORS/QRS gesetzt
        return f"gi{pos.lower()}{mode}"
    if command.startswith("#R") and len(command) == 4 and command[2:].isdigit():
        return f"s{command[2:]}"

    if command.startswith("Q"):
        key = command[1:]
        value = state.values.get(key, "0")
        prefix = state.prefixes.get(key, "O")
        return f"{prefix}{key}:{value}"

    # Set/trigger command — leading action letter varies (O, D, #, ...).
    # Query responses mirror the same leading letter back (verified for "O"
    # commands, e.g. control "OSL:45:1" / query "QSL:45" -> response "OSL:45:1";
    # tracked per-address here so any prefix family echoes correctly).
    prefix = command[0]
    body = command[1:]
    parts = body.split(":")
    if len(parts) >= 2:
        key = ":".join(parts[:-1])
        state.values[key] = parts[-1]
        state.prefixes[key] = prefix

    return command


# ---------------------------------------------------------------------------
# UDP discovery responder — makes the emulator show up in the app's
# "Scan Network" (Easy-IP-Setup discovery, see smart_reset/discovery.py).
# Standalone reimplementation for this standalone test tool: builds just
# enough of a response datagram to satisfy this app's own reader
# (discover_cameras()/_parse_camera_configuration()), not a full protocol
# implementation — no checksum trailer, no write-side (Set IP/DHCP reset)
# support. See CLAUDE.md, "Panasonic network configuration" for the
# app-side format this mirrors.
# ---------------------------------------------------------------------------

_DISCOVERY_REQUEST_PORT = 10670


def _tlv(field_id: int, value: bytes) -> bytes:
    return bytes([
        (field_id >> 8) & 0xFF, field_id & 0xFF,
        (len(value) >> 8) & 0xFF, len(value) & 0xFF,
    ]) + value


def _emulator_mac(port: int) -> bytes:
    """Locally-administered placeholder MAC; last two bytes derived from the
    CGI port so that if this tool is ever run as more than one instance,
    the app's MAC-keyed discovery dedup doesn't merge them."""
    return bytes([0x02, 0x00, 0x00, 0x00, (port >> 8) & 0xFF, port & 0xFF])


def _build_discovery_response(model_id: str, ip: str, port: int) -> bytes:
    """
    Builds a UDP discovery-response datagram matching what this app's
    smart_reset/discovery.py._parse_camera_configuration() requires: the
    hardcoded header b"\\x00\\x01\\x01\\x75", then TLV fields starting at
    byte 58 — IP/netmask/gateway doubled at their primary+alternate field
    IDs, DNS, port doubled, model, camera name. All of those are mandatory
    there; a response missing any of them is silently discarded by the app.
    """
    mac = _emulator_mac(port)
    try:
        ip_bytes = bytes(int(octet) for octet in ip.split("."))
        if len(ip_bytes) != 4:
            raise ValueError
    except ValueError:
        ip_bytes = bytes([127, 0, 0, 1])
    netmask_bytes = bytes([255, 255, 255, 0])
    gateway_bytes = bytes([ip_bytes[0], ip_bytes[1], ip_bytes[2], 1])
    dns_bytes = bytes(8)  # 0.0.0.0 primary + secondary
    port_bytes = bytes([(port >> 8) & 0xFF, port & 0xFF])
    model_bytes = model_id.encode("ascii", errors="ignore") + b"\x00"
    name_bytes = f"{model_id} (emulator)".encode("ascii", errors="ignore") + b"\x00"

    header = (bytes([0x00, 0x01, 0x01, 0x75, 0x00, 0x00]) + mac + ip_bytes).ljust(58, b"\x00")

    tlv = b"".join([
        _tlv(0x20, ip_bytes), _tlv(0xA0, ip_bytes),
        _tlv(0x21, netmask_bytes), _tlv(0xA1, netmask_bytes),
        _tlv(0x22, gateway_bytes), _tlv(0xA2, gateway_bytes),
        _tlv(0x23, dns_bytes),
        _tlv(0x25, port_bytes), _tlv(0x44, port_bytes),
        _tlv(0xA8, model_bytes),
        _tlv(0xA7, name_bytes),
    ])
    return header + tlv


def _discovery_responder_loop(stop_event: threading.Event, host: str, cgi_port: int, model_id: str) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", _DISCOVERY_REQUEST_PORT))
        sock.settimeout(0.5)
    except OSError:
        sock.close()
        return

    try:
        while not stop_event.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 2 or data[:2] != b"\x00\x01":
                continue
            response = _build_discovery_response(model_id, host, cgi_port)
            try:
                sock.sendto(response, addr)
            except OSError:
                pass
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# Camera CGI server — only listens while "started"
# ---------------------------------------------------------------------------

cgi_app = FastAPI()


@cgi_app.get("/cgi-bin/aw_cam")
async def aw_cam(cmd: str = "") -> PlainTextResponse:
    return PlainTextResponse(_handle_command(cmd))


@cgi_app.get("/cgi-bin/aw_ptz")
async def aw_ptz(cmd: str = "") -> PlainTextResponse:
    return PlainTextResponse(_handle_command(cmd))


@cgi_app.get("/cgi-bin/event")
async def cgi_event(request: Request, connect: str = "", my_port: int = 0, uid: int = 0) -> Response:
    """Update-notification registration (see interface specs, "Camera
    information update notification"): connect=start registers my_port to
    receive a TCP push on every future setting change; connect=stop
    deregisters it. Both are answered with 204 No Content, per spec."""
    host = request.client.host if request.client else "127.0.0.1"
    if connect == "start" and my_port:
        state.listeners[my_port] = host
        state.record(f"event?connect=start&my_port={my_port}")
    elif connect == "stop" and my_port:
        state.listeners.pop(my_port, None)
        state.record(f"event?connect=stop&my_port={my_port}")
    return Response(status_code=204)


def _push_notification(host: str, my_port: int, command: str) -> None:
    """Open a short-lived TCP connection to a registered listener and push
    one update-notification frame, per the spec's byte layout:
    Reserve(22B) Size(2B) Reserve(4B) info(<=504B) Reserve(24B), where
    info = "\\r\\n" + command + "\\r\\n". The Size field's byte order isn't
    documented anywhere in the spec PDFs; big-endian is used here as an
    arbitrary but consistent choice — the app's own parser doesn't rely on
    this field at all, only on locating the CRLF-delimited command by content."""
    info = b"\r\n" + command.encode("ascii", errors="replace") + b"\r\n"
    frame = b"\x00" * 22 + struct.pack(">H", len(info) + 8) + b"\x00" * 4 + info + b"\x00" * 24
    try:
        with socket.create_connection((host, my_port), timeout=2.0) as sock:
            sock.sendall(frame)
    except OSError:
        pass


class ServerManager:
    """Starts/stops the camera CGI server (uvicorn) and the UDP discovery
    responder together, in background threads."""

    def __init__(self) -> None:
        self.server: uvicorn.Server | None = None
        self.thread: threading.Thread | None = None
        self.host: str = "127.0.0.1"
        self.port: int | None = None
        self.error: str | None = None
        self.discovery_thread: threading.Thread | None = None
        self.discovery_stop_event: threading.Event | None = None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, host: str, port: int, model_id: str) -> None:
        if self.running:
            return
        self.error = None
        state.reset(model_id)

        config = uvicorn.Config(cgi_app, host=host, port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        self.server = server
        self.host = host
        self.port = port
        thread.start()
        self.thread = thread

        for _ in range(60):
            if server.started or not thread.is_alive():
                break
            time.sleep(0.05)

        if not server.started:
            self.error = f"Port {port} konnte nicht gebunden werden (belegt?)."
            self.thread = None
            self.server = None
            self.port = None
            return

        # UDP discovery responder — same lifecycle as the CGI server, so the
        # emulator only shows up in "Scan Network" while actually running.
        stop_event = threading.Event()
        discovery_thread = threading.Thread(
            target=_discovery_responder_loop,
            args=(stop_event, host, port, model_id),
            daemon=True,
        )
        self.discovery_stop_event = stop_event
        discovery_thread.start()
        self.discovery_thread = discovery_thread

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout=5)
        self.server = None
        self.thread = None
        self.port = None

        if self.discovery_stop_event:
            self.discovery_stop_event.set()
        if self.discovery_thread:
            self.discovery_thread.join(timeout=2)
        self.discovery_thread = None
        self.discovery_stop_event = None


manager = ServerManager()


# ---------------------------------------------------------------------------
# Control UI — always listening
# ---------------------------------------------------------------------------

control_app = FastAPI()

_PAGE = """<!doctype html>
<html><head><title>Panasonic PTZ Emulator</title>
<style>
body {{ font-family: sans-serif; max-width: 700px; margin: 2rem auto; padding: 0 1rem; }}
table {{ border-collapse: collapse; width: 100%; margin-bottom: 1.5rem; }}
td, th {{ border: 1px solid #ccc; padding: 4px 8px; text-align: left; font-size: 0.85em; }}
form {{ margin: 1rem 0; }}
label {{ display: block; margin: 0.5rem 0; }}
.error {{ color: #b00020; }}
</style></head>
<body>
<h1>Panasonic PTZ Emulator</h1>
{status_block}
{log_state_block}
</body></html>"""

_STOPPED_BLOCK = """<form method="post" action="/start">
<label>Kamera-Modell:
<select name="model_id">{options}</select>
</label>
<label>Port:
<input type="number" name="port" value="{port}" min="1" max="65535">
</label>
<button type="submit">Server starten</button>
</form>
{error}
<p>Status: <b>gestoppt</b> &mdash; unter dieser Adresse ist aktuell keine Kamera erreichbar.</p>"""

_RUNNING_BLOCK = """<p>Status: <b>läuft</b> &mdash; Modell <b>{model_id}</b> auf <code>{host}:{port}</code></p>
<p>Über "Scan Network" in smart-reset auffindbar (UDP-Discovery-Antwort aktiv, Port 10670). Das eigentliche Ändern von IP/DHCP wird vom Emulator nicht beantwortet.</p>
<form method="post" action="/stop"><button type="submit">Server stoppen</button></form>
<h2>Update-Notification-Listener</h2>
<p>{listeners}</p>
<form method="post" action="/simulate-change">
<label>Befehl als externe Änderung simulieren (z.&nbsp;B. über die Kamera-Web-UI geändert):
<input type="text" name="command" placeholder="OSA:0D:1" style="width: 220px;">
</label>
<button type="submit">Senden</button>
</form>"""

_LOG_STATE_BLOCK = """<h2>Letzte Befehle</h2>
<table><tr><th>#</th><th>Command</th></tr>{log_rows}</table>
<h2>Gespeicherter Zustand</h2>
<table><tr><th>Key</th><th>Value</th></tr>{state_rows}</table>
<p><a href="/">Aktualisieren</a></p>"""


def _render() -> str:
    if manager.running:
        listeners = (
            ", ".join(f"{host}:{port}" for port, host in state.listeners.items())
            or "keine registriert"
        )
        status_block = _RUNNING_BLOCK.format(
            model_id=state.model_id, host=manager.host, port=manager.port, listeners=listeners
        )
        log_rows = "".join(
            f"<tr><td>{i + 1}</td><td>{cmd}</td></tr>"
            for i, cmd in enumerate(reversed(state.log))
        ) or "<tr><td colspan='2'>&mdash;</td></tr>"
        state_rows = "".join(
            f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in sorted(state.values.items())
        ) or "<tr><td colspan='2'>&mdash;</td></tr>"
        log_state_block = _LOG_STATE_BLOCK.format(log_rows=log_rows, state_rows=state_rows)
    else:
        options = "".join(
            f'<option value="{mid}"{" selected" if mid == state.model_id else ""}>{mid}</option>'
            for mid in MODEL_IDS
        )
        error = f'<p class="error">{manager.error}</p>' if manager.error else ""
        status_block = _STOPPED_BLOCK.format(
            options=options, port=manager.port or 8081, error=error
        )
        log_state_block = ""

    return _PAGE.format(status_block=status_block, log_state_block=log_state_block)


@control_app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return _render()


@control_app.post("/start")
async def start(model_id: str = Form(...), port: int = Form(...)) -> RedirectResponse:
    if model_id in MODEL_IDS:
        manager.start(manager.host, port, model_id)
    return RedirectResponse("/", status_code=303)


@control_app.post("/stop")
async def stop() -> RedirectResponse:
    manager.stop()
    return RedirectResponse("/", status_code=303)


@control_app.post("/simulate-change")
async def simulate_change(command: str = Form(...)) -> RedirectResponse:
    """Stand-in for "someone changed a setting via the camera's own web UI":
    applies the command to the emulator's own state (same as a real external
    change would persist camera-side) and pushes it to every registered
    update-notification listener."""
    command = command.strip()
    if command and manager.running:
        _handle_command(command)
        for my_port, host in list(state.listeners.items()):
            _push_notification(host, my_port, command)
    return RedirectResponse("/", status_code=303)


def main() -> None:
    parser = argparse.ArgumentParser(description="Panasonic PTZ CGI camera emulator")
    parser.add_argument("--host", default="127.0.0.1", help="Bind-Adresse für UI und Kamera-Server")
    parser.add_argument("--ui-port", type=int, default=8080, help="Port der Steuer-UI")
    parser.add_argument("--port", type=int, default=8081, help="Vorbelegter Kamera-Port im Start-Formular")
    parser.add_argument("--model", default=None, help="Vorausgewähltes Kamera-Modell")
    args = parser.parse_args()

    manager.host = args.host
    manager.port = args.port
    if args.model:
        if args.model not in MODEL_IDS:
            print(f"Unknown model '{args.model}'. Available: {', '.join(MODEL_IDS)}")
            raise SystemExit(1)
        state.model_id = args.model

    print(f"Panasonic PTZ Emulator UI: http://{args.host}:{args.ui_port}/")
    print(f"Available models: {', '.join(MODEL_IDS)}")
    uvicorn.run(control_app, host=args.host, port=args.ui_port, log_level="warning")


if __name__ == "__main__":
    main()
