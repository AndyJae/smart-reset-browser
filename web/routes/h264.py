"""web.routes.h264 -- built-in camera (JPEG-snapshot) live video/waveform/
vectorscope WebSocket stream. Mirrors web.routes.ndi's /ws/ndi 1:1 (same 3-
message framing, same measurement pipeline) -- only the frame source
differs. See h264/h264_input.py's docstring for why this polls the camera's
own snapshot CGI instead of decoding RTSP/H.264."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

router = APIRouter()


@router.get("/api/h264/status")
async def h264_status():
    """Return whether the built-in camera video source is available."""
    try:
        from h264.h264_input import is_available, _LOAD_ERROR
        return JSONResponse({"available": is_available(), "error": _LOAD_ERROR})
    except Exception as exc:
        logging.error(f"Built-in camera video availability check failed: {exc}")
        return JSONResponse({"available": False, "error": str(exc)})


_WAVEFORM_MODES = {"parade", "overlay", "luma"}

@router.websocket("/ws/h264")
async def h264_monitor(
    websocket: WebSocket,
    url: str = Query(...),
    mode: str = Query("parade"),
):
    """Stream video + waveform + vectorscope JPEGs from the camera's built-in
    snapshot view (`url` is the camera's base HTTP URL, e.g. http://<ip>).

    Binary messages are prefixed with a 1-byte type tag:
        0x01 = video JPEG
        0x02 = waveform JPEG
        0x03 = vectorscope JPEG

    The client can send a text message ("parade" | "overlay" | "luma") at any
    time to switch the waveform mode without reconnecting.
    """
    await websocket.accept()
    loop = asyncio.get_running_loop()

    from h264.h264_input import H264FrameStream
    from ndi.ndi_input import encode_jpeg
    from ndi.scopes import waveform, vectorscope

    scope_mode = [mode if mode in _WAVEFORM_MODES else "parade"]

    async def _receive_messages():
        """Background task: listen for mode-change messages from the client."""
        try:
            while True:
                text = await websocket.receive_text()
                if text in _WAVEFORM_MODES:
                    scope_mode[0] = text
        except Exception:
            pass

    recv_task = asyncio.create_task(_receive_messages())

    # Dedicated executor for this session -- same rationale as ndi.py's
    # ndi_executor: a tight per-frame loop on the shared _executor would
    # queue camera-control commands (feature toggles etc.) behind video
    # frame work (see CLAUDE.md "NDI monitor executor isolation").
    h264_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="h264")

    stream = H264FrameStream(url)
    try:
        await loop.run_in_executor(h264_executor, stream.open)
    except Exception as exc:
        await websocket.send_text(f"ERROR: {exc}")
        await websocket.close()
        recv_task.cancel()
        h264_executor.shutdown(wait=False)
        return

    def _process(frame, current_mode):
        # No video encode here -- the raw JPEG straight from the camera is
        # sent as-is (see h264_input.H264FrameStream.next_frame's docstring)
        # to avoid a lossy re-encode + resolution halving for no benefit.
        wave_img = waveform(frame, mode=current_mode, out_w=640, out_h=360)
        wave_jpg = encode_jpeg(wave_img, width=640, quality=85)
        vec_img = vectorscope(frame, out_size=512)
        vec_jpg = encode_jpeg(vec_img, width=512, quality=85)
        return wave_jpg, vec_jpg

    try:
        while True:
            result = await loop.run_in_executor(h264_executor, stream.next_frame)
            if result is not None:
                video_jpg, frame = result
                current_mode = scope_mode[0]
                wave_jpg, vec_jpg = await loop.run_in_executor(
                    h264_executor, lambda: _process(frame, current_mode)
                )
                await websocket.send_bytes(b"\x01" + video_jpg)
                await websocket.send_bytes(b"\x02" + wave_jpg)
                await websocket.send_bytes(b"\x03" + vec_jpg)
            else:
                await asyncio.sleep(0.05)
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        recv_task.cancel()
        await loop.run_in_executor(h264_executor, stream.close)
        h264_executor.shutdown(wait=False)
