"""
Built-in camera video input -- JPEG snapshot polling over plain HTTP.

Mirrors ndi/ndi_input.py's shape (H264FrameStream ~ NDIFrameStream) so
web/routes/h264.py's streaming loop pattern matches web/routes/ndi.py's.

This used to decode the camera's native RTSP/H.264 output via Windows Media
Foundation (ctypes/comtypes COM interop). That path worked but had a fixed
network-source startup delay (~1.7-2.3s after disabling Media Foundation's
default 5s startup buffering, MFNETSOURCE_BUFFERINGTIME) and added real
implementation complexity (COM apartment-threading constraints, manual
vtable definitions).

Replaced 2026-09-14 after inspecting the camera's own web UI: its live view
(`/live/index.html`, driven by `/js/pc/liveview.js`) does not use RTSP at
all -- it repeatedly polls `GET /cgi-bin/view.cgi?action=snapshot&resolution=
0&n=<counter>`, each request returning one full JPEG frame, with `action=
start`/`action=stop` bracketing the session (see liveview.js's `CLiveview`
object, `request_start`/`request_snapshot`/`request_stop`). This is not a
documented command in docs/specs/ (those PDFs cover the aw_cam control CGI,
not the web UI's own internal endpoints) -- it was extracted directly from
the camera's own served JavaScript, i.e. its real, live behavior, not
guessed. Verified live against a real AW-UE160 (192.168.0.100): each
snapshot request takes ~93-98ms end to end and returns a real 1280x720 JPEG
frame, no COM/Media-Foundation overhead and no fixed startup buffering.
"""

from __future__ import annotations

import io

import numpy as np
import requests
from PIL import Image

_LOAD_ERROR: str | None = None


def is_available() -> bool:
    """Return True -- no optional native SDK/DLL dependency for this path."""
    return True


class H264FrameStream:
    """Persistent JPEG-snapshot-polling reader, same shape as
    ndi_input.NDIFrameStream::

        with H264FrameStream("http://<ip>") as stream:
            raw_jpeg, frame = stream.next_frame()   # bytes, np.ndarray (H, W, 3) RGB -- or None

    Unlike NDIFrameStream, next_frame() also returns the camera's original
    JPEG bytes: the camera already hands us a real JPEG, so re-decoding and
    re-encoding it just for display would both lose quality (halving
    resolution and adding a second lossy compression pass) and cost CPU time
    per frame for no benefit -- the decoded array is only needed for the
    waveform/vectorscope math. web/routes/h264.py forwards `raw_jpeg`
    untouched for the video image and only uses `frame` for the scopes.
    """

    def __init__(self, base_url: str):
        self._base_url = base_url.rstrip("/")
        self._session: "requests.Session | None" = None
        self._counter = 0

    def open(self) -> None:
        self._session = requests.Session()
        # Matches the camera's own web UI (liveview.js: `request_start`) --
        # tells the camera to start its live-view JPEG encoder.
        self._session.get(f"{self._base_url}/cgi-bin/view.cgi?action=start", timeout=5)

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.get(f"{self._base_url}/cgi-bin/view.cgi?action=stop", timeout=2)
            except requests.RequestException:
                pass
            self._session.close()
            self._session = None

    def next_frame(self, timeout_ms: int = 1000) -> "tuple[bytes, np.ndarray] | None":
        if self._session is None:
            raise RuntimeError("H264FrameStream is not open")

        self._counter += 1
        # resolution=0 -- the same value the camera's own top-level live view
        # requests (liveview.js: `giResol` from CLiveview.start(iResol, ...)),
        # returns the full 1280x720 frame.
        url = (
            f"{self._base_url}/cgi-bin/view.cgi"
            f"?action=snapshot&resolution=0&n={self._counter}"
        )
        try:
            resp = self._session.get(url, timeout=timeout_ms / 1000)
            resp.raise_for_status()
        except requests.RequestException:
            return None
        raw_jpeg = resp.content
        frame = np.array(Image.open(io.BytesIO(raw_jpeg)).convert("RGB"))
        return raw_jpeg, frame

    def __enter__(self) -> "H264FrameStream":
        self.open()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
