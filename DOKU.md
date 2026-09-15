# DOKU — smart-reset-browser

**Last updated:** 2026-09-14

Technical architecture and implementation reference.

---

## Overview

FastAPI server running on `localhost:8765`. The browser is the UI — no desktop GUI framework required. All camera communication is HTTP; real-time UI updates via WebSocket.

```
web_main.py → uvicorn → web/app.py (camera control + plugin loader)
                       → web/routes/{common,h264,ndi,network,system}.py
                       → camera_plugins/ + ndi/ + h264/
                     ↕ WebSocket
                   browser (HTMX + Vanilla JS)
```

`web/app.py` still owns the core camera-control routes (connect/disconnect/state/panel, reset, delete-presets, feature/cycle/trigger/dropdown, balance) plus the plugin loader and shared helpers (`_do_reset`, `_sync_feature_states`, the update-notification listener). `web/routes/*.py` holds the routes that were split out — `common.py` (shared `_session`/`_registry`/`_render_panel` helpers, no `web.app` import so both directions can import it), `h264.py` (built-in camera view), `ndi.py` (NDI monitor), `network.py` (scan, Configure IP, reboot, camera title), `system.py` (file logging, `/ws/logs`) — each an `APIRouter` mounted via `app.include_router(...)` in `web/app.py`'s module-level setup.

---

## Project Structure

```
smart-reset-browser/
├── web_main.py              # Entry point: uvicorn + system tray + browser open
├── requirements.txt         # Python dependencies
│
├── core/
│   ├── interfaces.py        # CameraProtocol ABC, CameraModule Protocol
│   ├── exceptions.py        # CameraError, PluginError, ...
│   ├── models.py            # DiscoveredCamera, ResetResult, ResetContext
│   ├── registry.py          # PluginRegistry — loads modules and transports
│   └── reset_engine.py      # ResetEngine — dispatches run_reset(context)
│
├── camera_plugins/
│   ├── panasonic/
│   │   ├── transport.py     # HTTP CGI, UDP discovery, model detection (AW- and AK- series), update-notification (de)registration
│   │   ├── notify.py        # Parse/match update-notification pushes (external-change detection)
│   │   ├── base.py          # Shared helpers (incl. delete_presets())
│   │   ├── aw_*.py          # Per-model reset modules (AW- series)
│   │   └── ak_*.py          # Per-model reset modules (AK- series)
│   ├── birddog/
│   │   ├── transport.py     # REST/JSON, parallel subnet scan, port 8080
│   │   ├── base.py          # Shared helpers
│   │   └── p*.py            # Per-model reset modules
│   └── p2/
│       ├── transport.py     # Raw TCP :49152, XML <P2Control> framing, MD5 auth, /24 port scan
│       ├── base.py          # PROTOCOL="p2"; enable_remote/disable_remote/get_scene_file/put_scene_file
│       └── p2_varicam35.py  # Only registered P2 module — VariCam 35 (reset is a no-op until DEFAULT_SCENE_FILE is populated from real hardware)
│
├── smart_reset/
│   ├── camera_state.py      # CameraSession — singleton session state
│   └── discovery.py         # Panasonic UDP discovery
│
├── ndi/
│   ├── ndi_input.py         # NDI 6 SDK ctypes wrapper
│   └── scopes.py            # Waveform + vectorscope computation (BT.709) — shared by ndi/ and h264/
│
├── h264/
│   └── h264_input.py        # Built-in camera view: JPEG-snapshot polling over plain HTTP (no RTSP/H.264 despite the name — see its docstring)
│
├── lib/ndi/                 # Bundled Processing.NDI.Lib.x64.dll
│
├── docs/specs/              # Official manufacturer interface-spec PDFs (per camera family)
│                            #   — source of truth for camera_plugins/panasonic/*.py commands
│
└── web/
    ├── app.py               # Core camera-control routes: connect/disconnect/state/panel/
    │                        #   reset/delete-presets/feature/cycle/trigger/dropdown/balance,
    │                        #   plugin loader + shared helpers, startup/shutdown
    ├── ws_manager.py        # WebSocketManager + WebSocketLogHandler
    ├── routes/
    │   ├── common.py        # Shared _session/_registry/_render_panel helpers
    │   ├── h264.py          # /api/h264/status, /ws/h264 — built-in camera view
    │   ├── ndi.py           # /api/ndi/sources, /ws/ndi — NDI monitor
    │   ├── network.py       # Scan, Configure IP, Reboot, camera title
    │   └── system.py        # /api/logging, /ws/logs
    ├── templates/
    │   ├── base.html        # Layout, all JS, modals
    │   ├── index.html       # Main page content
    │   └── partials/
    │       ├── camera_panel.html   # HTMX fragment — full camera controls
    │       └── feature_btn.html    # HTMX fragment — single toggle button
    └── static/
        └── style.css
```

---

## State

`CameraSession` (`smart_reset/camera_state.py`) is the **only** runtime state container.  
Stored as a singleton in `app.state.session`. Never duplicated elsewhere.

Key fields:
- `ip`, `port`, `connected`, `camera_id`, `session_id`
- `reset_in_progress`, `preset_delete_in_progress`, `balance_in_progress`, `connect_in_progress`, `scan_in_progress`
- `balance_token: int` — incremented to cancel stale ABB/AWW completion polls
- `feature_states: dict[str, bool]` — toggle button states
- `dropdown_selections: dict[str, str]` — current dropdown selections (plugin modules)
- `c_temp_command_map`, `gamma_command_map`, `lmatrix_command_map: dict[str, str]` — label→command maps for legacy color-temp/gamma/linear-matrix dropdowns, paired with `c_temp_selection`, `gamma_selection`, `lmatrix_selection: str`
- `discovered_cameras: list[dict]` — results of last network scan
- `notify_server` (`asyncio.Server | None`), `notify_port: int` — Panasonic update-notification listener for the current connection (see "Update-notification listener" below)

`reset_connection()` clears all connection-specific fields on disconnect/failed connect, **except** `notify_server`/`notify_port` — closing the listener is async, so the caller (`disconnect_camera`) calls `_stop_notification_listener()` explicitly first.

---

## Routes

| Method | Path | Response | Description |
|--------|------|----------|-------------|
| `GET` | `/` | HTML | Main page |
| `GET` | `/api/camera/panel` | HTML fragment | Current camera panel |
| `GET` | `/api/camera/state` | JSON | Session state (debug) |
| `POST` | `/api/camera/scan` | HTML fragment | Start network scan |
| `POST` | `/api/camera/connect` | HTML fragment | Connect (body: `ip`, `port`) |
| `POST` | `/api/camera/disconnect` | HTML fragment | Disconnect |
| `POST` | `/api/camera/reset` | HTML fragment | Start reset sequence |
| `POST` | `/api/camera/delete-presets` | HTML fragment | Delete presets in range (Panasonic UE-series only, see `CHANGELOG.md`'s "Preset deletion") |
| `POST` | `/api/camera/discovered/select` | HTML fragment | Record which discovered camera is selected in the dropdown, by list index (see `CHANGELOG.md`'s "Panasonic network configuration") |
| `POST` | `/api/camera/network/set` | HTML fragment | Change IP on a discovered Panasonic camera; Netmask/Gateway editable, Port fixed (see `CHANGELOG.md`'s "Panasonic network configuration") |
| `POST` | `/api/camera/network/reset-dhcp` | HTML fragment | Reset to DHCP — backend only, **not wired to any UI button currently** (see `CHANGELOG.md`'s "Panasonic network configuration") |
| `POST` | `/api/camera/reboot` | HTML fragment | Reboot a Panasonic camera by IP; requires admin username/password via a popup modal (see `CHANGELOG.md`'s "Camera reboot") |
| `POST` | `/api/camera/set-title` | HTML fragment | Set the connected camera's name/title (see `CHANGELOG.md`'s "Camera title (name)") |
| `POST` | `/api/camera/feature/{key}` | HTML fragment | Toggle feature (body: `enabled`) |
| `POST` | `/api/camera/cycle/{key}` | HTML fragment | Advance an N-state cycle button to its next state |
| `POST` | `/api/camera/trigger/{key}` | HTML fragment | One-shot command |
| `POST` | `/api/camera/dropdown/{key}` | HTML fragment | Set dropdown (body: `label`) |
| `POST` | `/api/camera/balance/{key}` | HTML fragment | Start ABB / AWW |
| `POST` | `/api/logging` | JSON | Enable/disable file logging |
| `GET` | `/api/ndi/sources` | JSON | NDI sources on the network |
| `GET` | `/api/h264/status` | JSON | Whether the built-in camera view is available (always `true` — no optional SDK) |
| `WS` | `/ws/logs` | WebSocket | Live logs + camera events |
| `WS` | `/ws/ndi?source=NAME&mode=parade` | WebSocket binary | NDI video + scopes |
| `WS` | `/ws/h264?url=http://IP&mode=parade` | WebSocket binary | Built-in camera view (JPEG snapshot polling) + scopes — same framing as `/ws/ndi` |
| `GET` | `/api/matching/status` | JSON | Plugin health check (only if `SMART_RESET_PLUGIN` loaded) |
| `POST` | `/api/matching/capture` | JSON | Reset → grab → sample → save (only if plugin loaded) |
| `POST` | `/api/matching/correct` | JSON | Perform matching correction (only if plugin loaded) |

---

## WebSocket Events (`/ws/logs`)

All messages are JSON.

| Event type | Fields | Trigger |
|------------|--------|---------|
| `log` | `text` | Every log line |
| `reset_done` | `status`, `ok`, `failed` | Reset complete |
| `preset_delete_done` | `status`, `ok`, `failed` | Preset delete complete (own route/task, independent of reset — see Reset flow) |
| `balance_done` | — | ABB/AWW complete |
| `camera_connected` | `ip`, `camera_id` | Successful connect |
| `camera_disconnected` | — | Disconnect |
| `feature_sync_done` | — | Post-connect feature/dropdown poll finished, **or** a Panasonic update-notification push was matched and applied — see `CHANGELOG.md`'s "Update-notification listener" |
| `new_ip_confirmed` | `ip` | Change IP's watchdog (`_watch_for_new_ip`) confirmed the camera is reachable at its new address — shows a toast and triggers a panel refresh (see `CHANGELOG.md`'s "Panasonic network configuration") |
| `new_ip_unconfirmed` | `ip` | Same watchdog, but the camera never responded at the new address within 15s — shows a warning-styled toast |

Client reacts:
- `reset_done` / `balance_done` / `preset_delete_done` / `feature_sync_done` → `htmx.trigger('#camera-panel', 'refreshPanel')`
- `camera_connected` → `h264AutoStart(ip)` (default), or `ndiSyncConnect(ip)` if the "Enable NDI" checkbox is checked
- `camera_disconnected` → `h264AutoStop()` (default), or `ndiSyncDisconnect()` if NDI is enabled
- `new_ip_confirmed` / `new_ip_unconfirmed` → `showToast(...)` (top-center, auto-dismissing) + panel refresh

A page refresh opens a fresh `/ws/logs` connection but the camera doesn't reconnect, so `camera_connected` never fires again even though the camera is still connected — `ws.onopen` covers this (and the "Enable NDI" checkbox being toggled while already connected) via a shared `_autoStartIfConnected()` helper that checks `/api/camera/state` directly and starts the right source kind immediately if `connected` is already `true`.

---

## Video Monitor (`ndi/` + `h264/`)

Two selectable video sources feed the same live video/waveform/vectorscope panel — "Enable NDI" (unchecked by default) picks which one `camera_connected`/`_autoStartIfConnected()` starts automatically. Both are consumed through the identical streaming-loop shape in their respective `web/routes/*.py` module: `stream.open()` → repeated `stream.next_frame()` → JPEG-encode → send, each step in a dedicated per-session `ThreadPoolExecutor` (see "Threading Model" below).

### Built-in camera view — `h264/h264_input.py` (default source, Panasonic only)

Despite the module/route naming (`h264.py`, `/ws/h264` — kept as-is to avoid a mechanical rename, see its docstring), this does **not** decode RTSP/H.264. It polls the camera's own web-UI snapshot endpoint (`/cgi-bin/view.cgi`, Panasonic-specific) over plain HTTP — the exact mechanism the camera's own web UI (`/js/pc/liveview.js`) uses for its live view, extracted from that JavaScript, not guessed.

**Not gated to Panasonic in code:** `camera_connected` broadcasts unconditionally for every camera protocol, so `h264AutoStart()` also fires for BirdDog/P2 connections. `H264FrameStream.open()` doesn't check the response status, and `next_frame()` swallows request failures (`except requests.RequestException: return None`) — so against a BirdDog/P2 camera this endpoint simply 404s/times out forever and the video panel just never shows an image (no error, no crash). Not currently worth a real protocol check for — NDI already covers those cameras — but worth knowing if a BirdDog/P2 user reports a permanently empty video panel with "Enable NDI" unchecked.

```python
is_available() -> bool                                 # always True -- no optional native dependency
H264FrameStream(base_url)                               # context manager, continuous
    .next_frame(timeout_ms=1000) -> tuple[bytes, np.ndarray] | None   # (raw camera JPEG, decoded RGB array)
```

`open()`/`close()` call `GET /cgi-bin/view.cgi?action=start`/`action=stop`; `next_frame()` calls `GET /cgi-bin/view.cgi?action=snapshot&resolution=0&n=<counter>`, one full JPEG per request. Verified live against a real AW-UE160: ~75–95ms per snapshot round-trip, ~1280×720 JPEG. No Windows/native-SDK dependency (`requests` + Pillow only) — the built-in view works cross-platform, unlike the NDI monitor.

`next_frame()` returns both the camera's **original, unmodified** JPEG bytes and a decoded `np.ndarray` — `web/routes/h264.py` forwards the raw bytes as-is for the video image and only uses the decoded array for waveform/vectorscope. An earlier version decoded then re-encoded the video image too (reusing `encode_jpeg`), which halved the resolution and re-compressed it for no benefit; forwarding the original bytes fixed both a visible quality drop and shaved one encode step off the per-frame cost.

An even earlier implementation (removed 2026-09-14) decoded the camera's native RTSP output via Windows Media Foundation/COM — see CLAUDE.md's "Built-in camera video monitor" section for why that was replaced.

### NDI monitor — `ndi/ndi_input.py`

ctypes wrapper around `Processing.NDI.Lib.x64.dll` (NDI 6 SDK).  
Loaded from `lib/ndi/` — no SDK installation required. Windows-only.

Public API:
```python
is_available() -> bool
list_sources(timeout_ms=50) -> list[dict]            # {name, ip} — reads a warm, process-lifetime finder
grab_frame(ndi_name, timeout_ms=5000) -> np.ndarray   # (H, W, 3) RGB uint8
NDIFrameStream(ndi_name)                               # context manager, continuous
encode_jpeg(frame, width=640, quality=70) -> bytes
```

`list_sources()` reads a live snapshot off a single `NDIlib_find_v2` finder created once at module import and kept alive for the process lifetime, instead of creating/destroying a finder per call — cuts typical response time from up to 5s (cold discovery) to ~0.2s (warm snapshot). See `CHANGELOG.md`'s "NDI source discovery" section for details.

NDI connection takes ~3–4 seconds for the first frame — normal SDK behaviour. The built-in camera view above has no such delay (~0.2–0.3s).

### `scopes.py` — shared by both sources

All computations in **BT.709 / Rec. 709**.

**Waveform** — `waveform(frame, mode, out_w=640, out_h=360) -> np.ndarray (H, W, 3)`

| Mode | Description |
|------|-------------|
| `"parade"` | R, G, B channels side by side (213 px each) |
| `"overlay"` | R, G, B on the same axes |
| `"luma"` | Y = 0.2126·R + 0.7152·G + 0.0722·B, grey trace |

Algorithm: NumPy `bincount` column histogram — single pass, no loops.  
Graticule at 0, 25, 50, 75, 100 IRE.

**Vectorscope** — `vectorscope(frame, out_size=512) -> np.ndarray (H, W, 3)`

BT.709 YCbCr:
```
Cb = (−102·R − 346·G + 450·B) / 1024 + 128
Cr = (+450·R − 408·G −  40·B) / 1024 + 128
```

Graticule: saturation rings every 10 %, crosshair at neutral (128, 128),  
75 % colour-bar target boxes for Y, Cy, G, Mg, R, B.

### `/ws/ndi` and `/ws/h264` binary protocol

Identical framing on both — each WebSocket message is prefixed with 1 byte:

| Prefix | Content |
|--------|---------|
| `0x01` | Video JPEG — NDI: re-encoded 640×360 quality 70; built-in view: the camera's original ~1280×720 JPEG, unmodified |
| `0x02` | Waveform JPEG (640×360, quality 85) |
| `0x03` | Vectorscope JPEG (512×512, quality 85) |

Client sends plain text (`"parade"` / `"overlay"` / `"luma"`) to switch waveform mode without reconnecting.

---

## Camera Plugin System

### Plugin fields (per module)

| Field | Type | Description |
|-------|------|-------------|
| `CAMERA_ID` | `str` | Primary model identifier |
| `CAMERA_ID_ALIASES` | `list[str]` | Additional IDs resolved to this module |
| `DISPLAY_NAME` | `str` | Human-readable model name |
| `PROTOCOL` | `str` | `"panasonic"`, `"birddog"`, or `"p2"` (default: `"panasonic"`) |
| `UI_LAYOUT` | `list[tuple]` | `[(btn1, btn2, btn3, dropdown_key), ...]` per row |
| `UI_BALANCE_DROPDOWN` | `str \| None` | Dropdown key to render in the trailing slot of the ABB/AWW balance-button row, next to AWW (optional, default `None`) |
| `UI_BUTTONS` | `dict` | Toggle: `{key: {"on": cmd, "off": cmd}}` / Trigger: `{key: {"cmd": cmd}}` / Cycle: `{key: {"cycle": [{"label": str, "cmd": [cmd, ...]}, ...]}}` |
| `UI_BUTTON_LABELS` | `dict` | Display names |
| `UI_BUTTON_CONDITIONS` | `dict` | Trigger enable condition: `{key: {"dropdown": k, "value": v}}` |
| `UI_BUTTON_DROPDOWN_SYNC` | `dict` | `{btn: {True: {dd: label}, False: {dd: label}}}` |
| `UI_DROPDOWN_CONDITIONS` | `dict` | `{dropdown_key: [button_key, ...]}` — dropdown disabled unless at least one listed button's feature state is `True` |
| `UI_LAYOUT` dropdown order | — | Convention (not a field): all Panasonic modules order their `UI_LAYOUT` dropdown column top-to-bottom as Gamma/Gamma Mode → Matrix Preset/Matrix Type → Linear Matrix → Color Temp, including only the types that module actually has. See `CHANGELOG.md`'s "Advanced Controls dropdown order" section. |
| `UI_DROPDOWNS` | `dict` | `{key: [(label, cmd), ...]}` |
| `UI_FEATURE_QUERIES` | `dict` | Poll current feature state on connect |
| `UI_FEATURE_RESPONSE_MAP` | `dict` | Parse poll response |
| `UI_DROPDOWN_QUERIES` | `dict` | Poll current dropdown on connect |
| `UI_DROPDOWN_RESPONSE_MAP` | `dict` | Parse poll response |
| `SUPPORTS_PRESET_DELETE` | `bool` | Panasonic UE-series + HE-series/HR140 (not AK-UB300) — enables the Delete Presets range/all controls + button next to Reset Camera; gates `start_delete_presets()` in `web/app.py` |
| `SUPPORTS_PRESET_DELETE_NAME_THUMBNAIL` | `bool` | UE-series only — also delete Preset Name/Thumbnail (`OSJ:36/37/3A/3B`), not just Preset Memory (`#C[nn]`); passed explicitly to `base.delete_presets()` |
| `SUPPORTS_OSD_TOGGLE` | `bool` | Panasonic only — stateful ON/OFF OSD button (`DUS:1`/`DUS:0` + `QUS` query) via the generic feature-toggle machinery |
| `SUPPORTS_OSD_TRIGGER` | `bool` | BirdDog only — stateless "Toggle OSD" button (no query endpoint exists) via the generic trigger route |
| `run_reset(context)` | `function` | Optional custom reset flow |

Panasonic `RESET_COMMANDS`/`UI_BUTTONS`/`UI_DROPDOWNS` values must be verifiable against the official interface-spec PDFs in `docs/specs/` — see `CHANGELOG.md`'s "Panasonic command verification pass" section for the full cross-check and what was fixed/flagged.

### Plugin loader (optional matching-plugin extension)

`web/app.py`'s `on_startup` checks the `SMART_RESET_PLUGIN` env var; if set, it adds that path to `sys.path`, imports a module named `matching_plugin`, and mounts `matching_plugin.router` on the app (`app.include_router(...)`). The plugin reads `app.state.session`/`app.state.registry` directly — no other core changes. Its routes (`/api/matching/status`, `/api/matching/capture`, `/api/matching/correct`) are **not** part of this repo's route table; they only exist when the env var is set.

### Connect flow

1. `POST /api/camera/connect`
2. All transports attempt `query_camera_id(ip, port)` in parallel
3. First response wins — camera module loaded from `PluginRegistry`
   - Unknown BirdDog model → falls back to `_BirdDog_Generic`
   - Unknown Panasonic model → returns an error; session stays disconnected
4. Port corrected for transport if needed (BirdDog: 8080)
5. `_sync_feature_states()` polls all feature/dropdown states in executor
6. Panasonic only: `_start_notification_listener()` opens a TCP listener and registers it with the camera for live external-change detection — see "Update-notification listener" below
7. `camera_connected` WS event broadcast

### Reset flow

1. `POST /api/camera/reset`
2. `session.reset_in_progress = True`; background task via `ThreadPoolExecutor`
3. `ResetEngine.run()` → `module.run_reset(context)` (plugin path) — clears `reset_in_progress` itself in its own `finally` block
4. `_sync_feature_states()` re-polls camera
5. `reset_done` WS event broadcast

Post-reset target feature states (`POST_RESET_FEATURE_STATES` per module) send every Panasonic camera to Auto Iris = ON and Auto Focus = ON after reset. See `CHANGELOG.md`'s "Post-reset target state" section for the AW-UE150A DRS/Knee corrections and why AK-UB300 has no Auto Focus entry.

### Preset delete flow (independent of reset)

1. `POST /api/camera/delete-presets` — `_parse_preset_range(form)` reads the range/all fields; route returns an error fragment if the module lacks `SUPPORTS_PRESET_DELETE`
2. `session.preset_delete_in_progress = True`; both `reset_in_progress` and `preset_delete_in_progress` are checked on entry to `start_reset()`/`start_delete_presets()` so the two actions can't overlap; background task via `ThreadPoolExecutor`
3. `base.delete_presets(transport, ip, port, start, end, should_abort, include_name_thumbnail)` runs in the executor — `include_name_thumbnail` derived from `SUPPORTS_PRESET_DELETE_NAME_THUMBNAIL`
4. `session.preset_delete_in_progress = False` (unless the session went stale in the meantime)
5. `preset_delete_done` WS event broadcast with `ok`/`failed`/`status`

### Update-notification listener (Panasonic — live external-change detection)

Detects when a setting changes from something other than this app (e.g. the camera's own web UI) and reflects it live, without polling. A documented Panasonic CGI feature ("Camera information update notification", present in every Panasonic spec PDF in `docs/specs/`), gated on `PROTOCOL == "panasonic"` only — BirdDog/P2 don't support it.

1. On connect, `_start_notification_listener()` (`web/app.py`) opens `asyncio.start_server("0.0.0.0", 0)` and registers the resulting ephemeral port with the camera via `PanasonicTransport.register_notifications()` (`GET /cgi-bin/event?connect=start&my_port=<port>&uid=0`, `204` = success; best-effort, never blocks connect).
2. The camera opens a short-lived TCP connection to that port on every setting change (any client, including its own web UI) and pushes a frame: `Reserve(22B) Size(2B) Reserve(4B) info(<=504B) Reserve(24B)`, `info = "\r\n" + <command> + "\r\n"`.
3. `notify.parse_notification_frame()` extracts the command by locating the CRLF-delimited string by content — the `Size` field's byte order is undocumented in every spec checked, so it's never relied on.
4. `notify.match_notification()` compares the command against the connected module's `UI_BUTTONS`/`UI_DROPDOWNS`/cycle states; a match writes `session.feature_states`/`dropdown_selections`/`cycle_states` (same fields `_sync_feature_states` writes) and broadcasts `feature_sync_done` — no new WS event type, reuses the existing panel-refresh path.
5. Same Hard Rule #12 staleness guard as every other background worker (`session.connected`/`session_id`/`ip`/`port` captured at listener-start time, re-checked before every write).
6. `disconnect_camera` calls `_stop_notification_listener()` (best-effort deregister + `server.close()`) before `reset_connection()`; `on_shutdown` closes the listener without deregistering (keeps shutdown fast).

`tools/panasonic_emulator.py` was extended with `GET /cgi-bin/event` and a "simulate external change" control-UI form (`POST /simulate-change`) so this whole pipeline is testable without real hardware — see `CHANGELOG.md`'s "Update-notification listener" section for what was verified and the known limitations (undocumented byte order, firewall/NAT requirement, no periodic fallback resync).

---

## P2 Protocol (Panasonic Device Control — Varicam/AJ-series)

`camera_plugins/p2/` — a third transport alongside HTTP-based Panasonic/BirdDog, registered under `PROTOCOL = "p2"`.

**Transport is stateless per-call:** every `send_command()` opens a fresh TCP connection to port **49152**, does the full cycle, then closes (no persistent session/cookie like the HTTP transports).

**Login/auth handshake** (`transport.py`):
1. Connect → send `<P2Control><Login>{user}</Login></P2Control>`
2. Response carries `<Realm>`/`<Nonce>` → `auth = MD5(MD5(f"{user}:{realm}:{pass}"):{nonce})`
3. Send `<P2Control><Auth>{auth}</Auth>{command}</P2Control>` → read until a closing `</P2Control>` appears in the buffer (capped 16 KB, 5s connect/read timeouts) → close
4. Error detection: `<Result>NG</Result>` or an `<Error>` element in the response

**Discovery:** local `/24` derived from a UDP dummy-connect to `8.8.8.8:80`; `ThreadPoolExecutor(max_workers=64)` probes port 49152 (0.4s connect timeout) across the subnet, then `query_camera_id()` (full login/auth + `<Query Type="env"/>`) extracts `<ModelName>` for each responding host.

**Reset sequence** (module-level `run_reset()`, e.g. `p2_varicam35.py`): `enable_remote()` → abort with no rollback if it fails → `get_scene_file()` (read-only, logged) → `put_scene_file(DEFAULT_SCENE_FILE)` only if non-empty → `disable_remote()` always in a `finally` block. Remote mode auto-cancels after 10 s without a keep-alive `nop` — no `nop` call exists yet, so long scene-file operations could theoretically race this.

**Current state:** only `VariCam 35` is registered (`CAMERA_ID = "VariCam 35"`), with `DEFAULT_SCENE_FILE = ""` still unpopulated — reset is a documented no-op (logs a warning) until real hardware is used to capture scene-file defaults. No `UI_BUTTONS`/`UI_DROPDOWNS` exist yet for this camera.

---

## Threading Model

- **Asyncio event loop** — FastAPI routes, WebSocket, state mutations
- **ThreadPoolExecutor** (`_executor`, `web/routes/common.py`, 4 workers) — all camera-control blocking I/O (HTTP, UDP)
- **Per-session dedicated executors for video** — `/ws/ndi` and `/ws/h264` each create their own `ThreadPoolExecutor(max_workers=2)` for the lifetime of that WebSocket connection instead of using the shared `_executor`. A tight per-frame streaming loop on the shared pool would otherwise queue camera-control commands (feature toggles etc.) behind video frame work — see CLAUDE.md's "NDI monitor executor isolation" section.
- **`asyncio.start_server`** — one per active Panasonic connection, for the update-notification listener (camera-initiated pushes); torn down on disconnect/shutdown
- **Thread → loop callbacks** — `ws_manager.broadcast_from_thread()` via `asyncio.run_coroutine_threadsafe()`
- **Stale worker protection** — `session_id`, `connected`, and `ip/port` all checked before state mutations in background workers; `expected_sid` is captured by the caller before submitting to the executor so the check cannot drift

---

## Frontend

- **HTMX** — all button/form interactions; server responds with HTML fragments
- **Jinja2** — server-side rendering; no client-side state
- **WebSocket** — real-time logs and events; reconnects automatically on drop
- **Video source sync** — `localStorage` key `ndiSyncCamera` (the "Enable NDI" checkbox, default off i.e. built-in camera view); auto-start/stop on `camera_connected` / `camera_disconnected`, plus `_autoStartIfConnected()` for page-refresh and checkbox-toggle-while-connected (see WebSocket Events above)
- **Themes** — dark/light, `localStorage` key `theme`
- **No build step** — no npm, no bundler

---

## File Logging

`POST /api/logging` — adds or removes a `FileHandler` on the root logger at runtime.  
Log path: `Path.home() / "smart-reset.log"` → typically `C:\Users\username\smart-reset.log`.  
Enabling shows a popup with the exact path and a mailto link to support.

---

## PyInstaller Notes

- `sys.frozen` check in `web/app.py`'s `on_startup` — explicit frozen-module-name lists per `registry.load_package(...)` call, one pass each for Panasonic AW- (`aw_*`), Panasonic AK- (`ak_*`), BirdDog (`p*`), and P2 (`p2_*`); `web_main.py` itself has no plugin-module knowledge
- Templates, static files, and `lib/ndi/` embedded via `--add-data`
- Single-instance enforced via Windows named mutex
- System tray via `pystray`; stdout/stderr redirected to `/dev/null` when frozen

---

## Releases

The `releases/` folder holds the built exe and release notes. Nothing in this repo is gitignored — everything, including `releases/`, may be committed and pushed to GitHub.

| File | Description |
|------|-------------|
| `releases/smart-reset.exe` | Built by `build.bat` via PyInstaller |
| `releases/RELEASE.txt` | Release notes |

Distribution happens via **GitHub Releases** at `https://github.com/AndyJae/smart-reset-browser/releases`.

When generating or updating release notes (`RELEASE.txt`), always write them to `releases/RELEASE.txt`.
When referencing the shipped executable in docs or instructions, always link to `https://github.com/AndyJae/smart-reset-browser/releases/latest` — never to the local path.
