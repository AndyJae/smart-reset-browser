"""
camera_plugins/p2/p2_varicam35.py — Panasonic VariCam 35 Plugin-Modul.

CAMERA_ID entspricht dem <ModelName>-Wert aus der P2 Query-env-Antwort.
Sobald reale Hardware verfügbar ist, den tatsächlichen ModelName-Wert prüfen
und CAMERA_ID_ALIASES ggf. erweitern.

Reset-Ablauf:
  1. Remote-Modus aktivieren
  2. Aktuelles Scene-File lesen (nur geloggt)
  3. DEFAULT_SCENE_FILE schreiben (wenn befüllt)
  4. Remote-Modus deaktivieren

DEFAULT_SCENE_FILE befüllen:
  Mit realer Hardware einmalig ausführen:
    response = context.send_command('<DeckConfig Type="get_scene_file"/>')
    print(response)
  Den Inhalt zwischen den äußeren P2Control-Tags als DEFAULT_SCENE_FILE eintragen.
"""

from __future__ import annotations

from camera_plugins.p2.base import (
    PROTOCOL,
    disable_remote,
    enable_remote,
    get_scene_file,
    put_scene_file,
)

CAMERA_ID = "VariCam 35"
CAMERA_ID_ALIASES: list[str] = ["Varicam 35", "VARICAM 35"]
DISPLAY_NAME = "Panasonic VariCam 35"

RESET_COMMANDS: list[tuple[str, str, str, str]] = []

UI_BUTTONS: dict[str, dict[str, str]] = {}
UI_DROPDOWNS: dict[str, list[tuple[str, str]]] = {}
UI_FEATURE_QUERIES: dict[str, str] = {}
UI_DROPDOWN_QUERIES: dict[str, str] = {}

# Scene-File-Inhalt für den Reset — mit realer Kamera befüllen.
# Einmalig auslesen: context.send_command('<DeckConfig Type="get_scene_file"/>')
# Den Inhalt der <SceneData>-Elemente (ohne äußeres P2Control) hier eintragen.
DEFAULT_SCENE_FILE = ""


def run_reset(context) -> None:
    """
    Setzt die VariCam 35 auf gespeicherte Werkseinstellungen zurück.

    Benötigt DEFAULT_SCENE_FILE — einmalig mit realer Hardware befüllen.
    """
    if not DEFAULT_SCENE_FILE:
        context.logging.warning(
            "VariCam 35 reset: DEFAULT_SCENE_FILE ist leer. "
            "Einmalig mit realer Hardware das Scene-File auslesen und eintragen."
        )
        return

    context.logging.info("VariCam 35: Remote-Modus aktivieren")
    if not enable_remote(context):
        context.logging.error("VariCam 35: Remote-Modus konnte nicht aktiviert werden — Reset abgebrochen")
        return

    try:
        current = get_scene_file(context)
        if current:
            context.logging.info(f"VariCam 35: Aktuelles Scene-File gelesen ({len(current)} Zeichen)")

        context.logging.info("VariCam 35: Schreibe Werkseinstellungen (Scene-File)")
        if put_scene_file(context, DEFAULT_SCENE_FILE):
            context.record_success()
            context.logging.info("VariCam 35: Reset abgeschlossen")
        else:
            context.logging.error("VariCam 35: put_scene_file fehlgeschlagen")
    finally:
        disable_remote(context)
