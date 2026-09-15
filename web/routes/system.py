"""web.routes.system -- file-logging toggle and the /ws/logs WebSocket log
stream consumed by the UI's log panel and toast notifications."""

import logging
from pathlib import Path

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from web.ws_manager import manager as ws_manager

router = APIRouter()

_LOG_PATH = Path.home() / "smart-reset.log"
_file_handler: logging.FileHandler | None = None


@router.post("/api/logging")
async def toggle_file_logging(request: Request):
    global _file_handler
    data = await request.json()
    enabled = bool(data.get("enabled", False))
    root = logging.getLogger()
    if enabled:
        if _file_handler is None:
            _file_handler = logging.FileHandler(_LOG_PATH, encoding="utf-8")
            _file_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            )
            root.addHandler(_file_handler)
            logging.info(f"File logging started → {_LOG_PATH}")
    else:
        if _file_handler is not None:
            logging.info("File logging stopped.")
            root.removeHandler(_file_handler)
            _file_handler.close()
            _file_handler = None
    return JSONResponse({"enabled": enabled, "path": str(_LOG_PATH)})


@router.websocket("/ws/logs")
async def websocket_logs(websocket: WebSocket):
    await ws_manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)
