"""web.routes.ndi -- NDI source listing and the live video/waveform/
vectorscope WebSocket stream."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from web.routes.common import _executor

router = APIRouter()


@router.get("/api/ndi/sources")
async def ndi_sources():
    """Return available NDI sources and SDK availability."""
    loop = asyncio.get_running_loop()
    try:
        from ndi.ndi_input import is_available, list_sources
        if not is_available():
            from ndi.ndi_input import _LOAD_ERROR
            return JSONResponse({"sources": [], "ndi_available": False, "error": _LOAD_ERROR})
        sources = await loop.run_in_executor(_executor, list_sources)
        return JSONResponse({"sources": sources, "ndi_available": True})
    except Exception as exc:
        logging.error(f"NDI source discovery failed: {exc}")
        return JSONResponse({"sources": [], "ndi_available": False, "error": str(exc)})


_WAVEFORM_MODES = {"parade", "overlay", "luma"}

@router.websocket("/ws/ndi")
async def ndi_monitor(
    websocket: WebSocket,
    source: str = Query(...),
    mode: str = Query("parade"),
):
    """Stream video + waveform JPEG frames from an NDI source.

    Binary messages are prefixed with a 1-byte type tag:
        0x01 = video JPEG
        0x02 = waveform JPEG

    The client can send a text message ("parade" | "overlay" | "luma") at any
    time to switch the waveform mode without reconnecting.
    """
    await websocket.accept()
    loop = asyncio.get_running_loop()

    from ndi.ndi_input import NDIFrameStream, encode_jpeg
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

    # Dedicated executor for this NDI session — created only while this
    # connection is open, so frame capture/encoding never queues behind
    # camera-control commands on the shared _executor (and vice versa).
    ndi_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ndi")

    stream = NDIFrameStream(source)
    try:
        await loop.run_in_executor(ndi_executor, stream.open)
    except Exception as exc:
        await websocket.send_text(f"ERROR: {exc}")
        await websocket.close()
        recv_task.cancel()
        ndi_executor.shutdown(wait=False)
        return

    def _process(frame, current_mode):
        video_jpg = encode_jpeg(frame, width=640)
        wave_img  = waveform(frame, mode=current_mode, out_w=640, out_h=360)
        wave_jpg  = encode_jpeg(wave_img, width=640, quality=85)
        vec_img   = vectorscope(frame, out_size=512)
        vec_jpg   = encode_jpeg(vec_img, width=512, quality=85)
        return video_jpg, wave_jpg, vec_jpg

    try:
        while True:
            frame = await loop.run_in_executor(ndi_executor, lambda: stream.next_frame(200))
            if frame is not None:
                current_mode = scope_mode[0]
                video_jpg, wave_jpg, vec_jpg = await loop.run_in_executor(
                    ndi_executor, lambda: _process(frame, current_mode)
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
        await loop.run_in_executor(ndi_executor, stream.close)
        ndi_executor.shutdown(wait=False)
