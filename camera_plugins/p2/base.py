"""
camera_plugins/p2/base.py — Gemeinsame Helfer für P2-Kameramodule.

Jedes P2-Kameramodul importiert PROTOCOL und die Helfer-Funktionen
aus dieser Datei.

P2-Reset-Ablauf:
  1. enable_remote(context)              — Remote-Modus aktivieren
  2. get_scene_file(context) → str|None  — Aktuelle Einstellungen lesen
  3. put_scene_file(context, xml)        — Gespeicherte Defaults schreiben
  4. disable_remote(context)             — Remote-Modus deaktivieren
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.models import ResetContext

PROTOCOL = "p2"


def enable_remote(context: "ResetContext") -> bool:
    """
    Aktiviert den Remote-Modus auf dem P2-Gerät.

    Muss vor DeckConfig-Schreibbefehlen gesendet werden.
    Remote-Modus deaktiviert sich automatisch nach 10 Sekunden ohne nop.

    Gibt True zurück wenn OK, False bei Fehler.
    """
    response = context.send_command(
        '<DeckConfig Type="set_remote"><Mode>ON</Mode></DeckConfig>'
    )
    if response is None:
        context.logging.error("P2 set_remote ON: no response")
        return False
    if "<Result>NG</Result>" in response or "<Error>" in response:
        context.logging.error(f"P2 set_remote ON failed: {response}")
        return False
    context.logging.info("P2 remote mode: ON")
    return True


def disable_remote(context: "ResetContext") -> None:
    """Deaktiviert den Remote-Modus. Fehler werden nur geloggt."""
    response = context.send_command(
        '<DeckConfig Type="set_remote"><Mode>OFF</Mode></DeckConfig>'
    )
    if response is None or "<Result>NG</Result>" in response:
        context.logging.warning(f"P2 set_remote OFF: unexpected response: {response!r}")
    else:
        context.logging.info("P2 remote mode: OFF")


def get_scene_file(context: "ResetContext") -> str | None:
    """
    Liest das aktuelle Scene-File vom P2-Gerät.

    Gibt den vollständigen XML-Response-String zurück, oder None bei Fehler.
    Kann verwendet werden um einmalig die Werkseinstellungen zu speichern.
    """
    response = context.send_command('<DeckConfig Type="get_scene_file"/>')
    if response is None:
        context.logging.error("P2 get_scene_file: no response")
        return None
    if "<Result>NG</Result>" in response or "<Error>" in response:
        context.logging.error(f"P2 get_scene_file failed: {response}")
        return None
    return response


def put_scene_file(context: "ResetContext", scene_xml: str) -> bool:
    """
    Schreibt ein Scene-File auf das P2-Gerät.

    scene_xml: Inhalt der <SceneData>-Elemente (zwischen den DeckConfig-Tags).
    Gibt True zurück wenn OK, False bei Fehler.
    """
    command = f"<DeckConfig Type=\"put_scene_file\">{scene_xml}</DeckConfig>"
    response = context.send_command(command)
    if response is None:
        context.logging.error("P2 put_scene_file: no response")
        return False
    if "<Result>NG</Result>" in response or "<Error>" in response:
        context.logging.error(f"P2 put_scene_file failed: {response}")
        return False
    context.logging.info("P2 put_scene_file: OK")
    return True
