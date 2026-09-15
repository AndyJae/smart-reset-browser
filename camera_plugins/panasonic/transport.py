"""
camera_plugins/panasonic/transport.py — Panasonic CGI Transport-Implementierung.

Implementiert CameraProtocol für das Panasonic CGI-Protokoll:
  - HTTP GET auf /cgi-bin/aw_cam?<command>
  - Fehlerformat: Response beginnt mit ER1:, ER2:, ER3:
  - Modell-Erkennung: Regex (AW|AK)-[A-Z0-9]+ auf QID-Antwort (z. B. AW-UE160, AK-UB300)
  - Discovery: UDP-Broadcast (delegiert an smart_reset/discovery.py)

Für Discovery wird der bestehende Code in smart_reset/discovery.py wiederverwendet —
kein Neuschreiben der komplexen UDP-Logik.
"""

from __future__ import annotations

import logging
import re
import secrets
from typing import TYPE_CHECKING

import requests

from core.exceptions import (
    CameraConnectionError,
    CameraDiscoveryError,
    CameraResponseError,
)
from core.interfaces import CameraProtocol
from core.models import DiscoveredCamera
from smart_reset.discovery import (
    create_discovery_socket,
    discover_cameras,
    format_discovered_cameras,
)
from smart_reset.discovery import discover_at as _discover_at
from smart_reset.discovery import reset_to_dhcp as _reset_to_dhcp
from smart_reset.discovery import set_static_network as _set_static_network

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

_MODEL_REGEX = re.compile(r"(?:AW|AK)-[A-Z0-9]+")
_ERROR_PREFIXES = ("ER1:", "ER2:", "ER3:")
_DEFAULT_TIMEOUT = 3.0


def _encode_camera_title(title: str) -> str:
    """
    Encodes a camera title for the OSJ:5C CGI command ("Camera Title",
    verified against the interface-spec PDFs, e.g. AW-UE160 p.96): fixed
    20-byte ASCII, zero-padded, as 40 uppercase hex characters —
    e.g. "AW-UE160" -> "41572D5545313630" + "00" * 12.

    Non-ASCII characters are dropped; titles longer than 20 bytes are
    truncated rather than raising — the title is a display convenience,
    not a critical value.
    """
    raw = title.encode("ascii", errors="ignore")[:20]
    raw = raw.ljust(20, b"\x00")
    return raw.hex().upper()


def _decode_camera_title(hex_str: str) -> str:
    """
    Reverse of _encode_camera_title(): 40 hex chars (20 bytes, zero-padded
    ASCII) back to a display string.
    """
    try:
        raw = bytes.fromhex(hex_str)
    except ValueError:
        return ""
    return raw.rstrip(b"\x00").decode("ascii", errors="ignore")


class PanasonicTransport(CameraProtocol):
    """
    Transport-Implementierung für Panasonic PTZ-Kameras (CGI-Protokoll).

    Zustandslos — kann als Singleton für alle Panasonic-Kameras verwendet werden.
    """

    # -----------------------------------------------------------------------
    # CameraProtocol — send_command
    # -----------------------------------------------------------------------

    def send_command(self, ip: str, port: str, command: str) -> str:
        """
        Sendet einen CGI-Befehl an die Kamera.

        URL: GET http://<ip>:<port>/cgi-bin/aw_cam?<command>

        Gibt den Response-Body (stripped) zurück.

        Wirft:
            CameraConnectionError  — Netzwerkfehler oder Timeout
            CameraResponseError    — HTTP-Status != 200
        """
        return self._request(ip, port, "aw_cam", command)

    def send_ptz_command(self, ip: str, port: str, command: str) -> str:
        """
        Sendet einen CGI-Befehl an den PTZ-Endpoint der Kamera.

        URL: GET http://<ip>:<port>/cgi-bin/aw_ptz?<command>

        Wird u. a. für "Delete Preset Memory" (#C[nn]) benötigt, das anders als
        die übrigen Befehle nicht über aw_cam, sondern über aw_ptz läuft.

        Gibt den Response-Body (stripped) zurück.

        Wirft:
            CameraConnectionError  — Netzwerkfehler oder Timeout
            CameraResponseError    — HTTP-Status != 200
        """
        return self._request(ip, port, "aw_ptz", command)

    def _request(self, ip: str, port: str, endpoint: str, command: str) -> str:
        """
        Sendet einen CGI-Befehl an einen beliebigen aw_*-Endpoint.

        Gemeinsame Implementierung für send_command() (aw_cam) und
        send_ptz_command() (aw_ptz).
        """
        url = f"http://{ip}:{port}/cgi-bin/{endpoint}?{command}"
        logger.info(f"HTTP CMD: GET {url}")
        try:
            response = requests.get(url, timeout=_DEFAULT_TIMEOUT)
        except requests.exceptions.Timeout as exc:
            logger.error(f"HTTP RESP: timeout for {url}")
            raise CameraConnectionError(
                f"Timeout connecting to {ip}:{port}"
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            logger.error(f"HTTP RESP: connection error for {url}: {exc}")
            raise CameraConnectionError(
                f"Cannot connect to {ip}:{port}: {exc}"
            ) from exc
        except requests.exceptions.RequestException as exc:
            logger.error(f"HTTP RESP: request error for {url}: {exc}")
            raise CameraConnectionError(
                f"Request failed for {ip}:{port}: {exc}"
            ) from exc

        body = (response.text or "").strip().replace("\r", "\\r").replace("\n", "\\n")
        logger.info(f"HTTP RESP: status={response.status_code} body={body}")

        if response.status_code != 200:
            raise CameraResponseError(
                f"HTTP {response.status_code} from {ip}:{port}",
                status_code=response.status_code,
                body=body,
            )

        return body

    # -----------------------------------------------------------------------
    # CameraProtocol — detect_model
    # -----------------------------------------------------------------------

    def detect_model(self, response: str) -> str | None:
        """
        Extrahiert die Modellbezeichnung aus einem QID-Response-Body.

        Panasonic QID-Antwort enthält die Modellbezeichnung als Token
        nach dem Muster (AW|AK)-[A-Z0-9]+ (z. B. "AW-UE160", "AW-UE150A", "AK-UB300").

        Gibt None zurück wenn kein passendes Token gefunden wird.
        """
        if not response:
            return None
        match = _MODEL_REGEX.search(response)
        return match.group(0) if match else None

    # -----------------------------------------------------------------------
    # CameraProtocol — is_error
    # -----------------------------------------------------------------------

    def is_error(self, response: str) -> bool:
        """
        True wenn der Response-Body einen Panasonic-Fehler signalisiert.

        Panasonic-Fehlerformat: Response beginnt mit ER1:, ER2:, oder ER3:.
          ER1: Syntax-Fehler
          ER2: Befehl außerhalb des erlaubten Bereichs
          ER3: Kamera im falschen Zustand für diesen Befehl
        """
        return bool(response) and response.startswith(_ERROR_PREFIXES)

    # -----------------------------------------------------------------------
    # CameraProtocol — build_query
    # -----------------------------------------------------------------------

    def build_query(self, key: str) -> str:
        """
        Baut den vollständigen CGI-Query-String aus einem Befehlsfragment.

        key = Befehlsfragment aus UI_FEATURE_QUERIES / UI_DROPDOWN_QUERIES,
              z. B. "QSE" oder "QAF"

        Ergebnis: "cmd=QSE&res=1" — direkt als command an send_command() übergeben.
        """
        return f"cmd={key}&res=1"

    def build_command(self, cmd: str) -> str:
        """
        Baut den vollständigen CGI-Set-Befehl aus einem Befehlsfragment.

        cmd = Befehlsfragment aus UI_BUTTONS / UI_DROPDOWNS,
              z. B. "OSA:11:1" oder "OAW:0"

        Ergebnis: "cmd=OSA:11:1&res=1" — direkt als command an send_command() übergeben.
        """
        return f"cmd={cmd}&res=1"

    # -----------------------------------------------------------------------
    # CameraProtocol — discover
    # -----------------------------------------------------------------------

    def discover(self, timeout: float = 2.5) -> list[DiscoveredCamera]:
        """
        Führt eine Panasonic UDP-Discovery durch.

        Delegiert an smart_reset/discovery.py — kein Neuschreiben der
        komplexen UDP- und Netzwerk-Interface-Logik.

        Erstellt und schließt den Discovery-Socket selbst.

        Gibt eine Liste von DiscoveredCamera-Dicts zurück (kann leer sein).
        Wirft CameraDiscoveryError bei Socket-Fehler.
        """
        sock = create_discovery_socket()
        if sock is None:
            raise CameraDiscoveryError(
                "Could not create Panasonic discovery socket."
            )
        try:
            configs = discover_cameras(sock)
        except Exception as exc:
            raise CameraDiscoveryError(
                f"Panasonic UDP discovery failed: {exc}"
            ) from exc
        finally:
            try:
                sock.close()
            except OSError:
                pass

        return format_discovered_cameras(configs)

    def discover_at(self, ip: str) -> DiscoveredCamera | None:
        """
        Gezielte Unicast-Discovery-Anfrage an genau `ip` (kein Broadcast) --
        findet auch eine auf demselben Rechner laufende Kamera/Emulator, die
        `discover()`/Scan Network (nur Broadcast) nie erreicht (Windows
        spiegelt Broadcast-Traffic nicht an einen Listener auf demselben
        Host zurück). Nur für den manuellen-Connect-Auto-Discovery-Pfad
        (web/app.py) -- absichtlich getrennt von discover(), das dadurch
        unverändert bleibt.

        Erstellt und schließt den Discovery-Socket selbst. Gibt None
        zurück statt zu werfen, wenn nichts antwortet oder der Socket
        nicht erstellt werden kann.
        """
        sock = create_discovery_socket()
        if sock is None:
            return None
        try:
            config = _discover_at(sock, ip)
        finally:
            try:
                sock.close()
            except OSError:
                pass
        return config

    # -----------------------------------------------------------------------
    # Netzwerk-Konfiguration (Panasonic-spezifisch, nicht Teil des Interface —
    # BirdDog kennt dieses UDP-Protokoll nicht)
    # -----------------------------------------------------------------------

    def set_static_network(
        self,
        mac: list[int],
        current_ip: str,
        ip: str,
        netmask: str,
        gateway: str,
        dns1: str,
        dns2: str,
        port: int,
        username: str | None = None,
        password: str | None = None,
        extra_tlvs: dict[int, bytes] | None = None,
    ) -> dict:
        """
        Setzt eine statische Netzwerkkonfiguration auf einer Panasonic-Kamera
        (Easy-IP-Setup-Protokoll, UDP-Broadcast — nur innerhalb des
        20-Minuten-Fensters nach Kamera-Boot möglich).

        Delegiert an smart_reset/discovery.py — kein Neuschreiben der
        komplexen UDP-Handshake-Logik, gleiches Delegationsmuster wie
        discover().

        Gibt {"success": bool, "ack_statuses": [...]} zurück, wirft nicht bei
        Netzwerk-/Protokollfehlern (siehe discovery.set_static_network()).
        """
        return _set_static_network(
            mac=mac,
            current_ip=current_ip,
            ip=ip,
            netmask=netmask,
            gateway=gateway,
            dns1=dns1,
            dns2=dns2,
            port=port,
            username=username,
            password=password,
            extra_tlvs=extra_tlvs,
        )

    def reset_to_dhcp(
        self,
        mac: list[int],
        current_ip: str,
        username: str | None = None,
        password: str | None = None,
        extra_tlvs: dict[int, bytes] | None = None,
    ) -> dict:
        """
        Setzt eine Panasonic-Kamera auf DHCP zurück (Easy-IP-Setup-Protokoll).

        Delegiert an smart_reset/discovery.py, gleiches Delegationsmuster wie
        set_static_network()/discover().
        """
        return _reset_to_dhcp(
            mac=mac,
            current_ip=current_ip,
            username=username,
            password=password,
            extra_tlvs=extra_tlvs,
        )

    def set_camera_title(self, ip: str, port: str, title: str) -> bool:
        """
        Setzt den "Camera Title" (OSJ:5C) über die normale CGI-Verbindung —
        kein Teil des Easy-IP-Setup-UDP-Protokolls, sondern ein separater
        aw_cam-Befehl (siehe CLAUDE.md, Abschnitt "Panasonic network
        configuration").

        Nur auf Modulen mit SUPPORTS_CAMERA_TITLE = True verifiziert (siehe
        interface-spec PDFs) — Aufrufer muss das Flag vor dem Aufruf prüfen
        (Hard Rule #7: kein Senden auf unverifizierten Modellen).

        Gibt True bei Erfolg zurück, False bei Kamera-Fehler oder
        Netzwerkproblem (wirft nicht — der Titel ist ein Komfort-Feld, ein
        Fehlschlag darf das übrige "Configure IP"-Ergebnis nicht crashen).
        """
        hex_title = _encode_camera_title(title)
        try:
            body = self.send_command(ip, port, f"cmd=OSJ:5C:{hex_title}&res=1")
        except (CameraConnectionError, CameraResponseError) as exc:
            logger.error(f"set_camera_title failed for {ip}:{port}: {exc}")
            return False
        if self.is_error(body):
            logger.error(f"set_camera_title camera error for {ip}:{port}: {body}")
            return False
        return True

    def query_camera_title(self, ip: str, port: str) -> str | None:
        """
        Liest den aktuellen "Camera Title" (QSJ:5C) aus — verifiziert gegen
        die interface-spec PDF (AW-UE160_InterfaceSpecification_E.pdf, S. 96):
        Antwortform "OSJ:5C:[Data]", dieselbe 40-Hex-Zeichen-Kodierung wie
        beim Setzen.

        Gibt None zurück bei Kamera-Fehler, Netzwerkproblem oder unerwarteter
        Antwortform (wirft nicht, analog set_camera_title()).
        """
        try:
            body = self.send_command(ip, port, "cmd=QSJ:5C&res=1")
        except (CameraConnectionError, CameraResponseError) as exc:
            logger.error(f"query_camera_title failed for {ip}:{port}: {exc}")
            return None
        if self.is_error(body):
            return None
        prefix = "OSJ:5C:"
        if not body.startswith(prefix):
            logger.error(f"query_camera_title unexpected response for {ip}:{port}: {body!r}")
            return None
        return _decode_camera_title(body[len(prefix):]) or None

    def reboot(self, ip: str, port: str, username: str, password: str) -> bool:
        """
        Reboots the camera via the documented Admin-level CGI command
        (Supplement_for_Web_Control-UE160E.pdf, "3.7. Restarting", p.42):
        POST /cgi-bin/initial?cmd=reset&Randomnum=<16-hex-char string>.

        A different endpoint (/cgi-bin/initial, not /cgi-bin/aw_cam) and a
        different method (POST) than send_command()/_request() -- not
        reused here, kept as its own small method instead.

        Requires HTTP Digest auth (RFC 7616, realm "Control") with
        Administrator-level credentials -- the "Admin" access level enforces
        this regardless of the camera's "User auth." on/off setting (only
        "Live"-level commands, everything else this app uses, skip auth when
        that setting is off). Confirmed success response is HTTP 204, not
        200. Corrected 2026-08-06: this previously sent HTTP Basic auth
        (`auth=(username, password)`, requests' default for a tuple), which
        always got HTTP 401 back from a real AW-UE160 once it had an admin
        account configured -- its "Control" realm only ever accepts Digest,
        confirmed via the WWW-Authenticate response header.

        Returns True if the request was accepted, False on any
        connection/response/auth error -- never raises, matching
        set_camera_title()'s convention.
        """
        random_num = secrets.token_hex(8)
        url = f"http://{ip}:{port}/cgi-bin/initial?cmd=reset&Randomnum={random_num}"
        logger.info(f"HTTP CMD: POST {url}")
        try:
            response = requests.post(
                url, data="", auth=requests.auth.HTTPDigestAuth(username, password),
                timeout=_DEFAULT_TIMEOUT,
            )
        except requests.exceptions.RequestException as exc:
            logger.error(f"Camera reboot failed for {ip}:{port}: {exc}")
            return False
        if response.status_code not in (200, 204):
            logger.error(f"Camera reboot HTTP {response.status_code} from {ip}:{port}")
            return False
        logger.info(f"Camera reboot accepted for {ip}:{port}")
        return True

    # -----------------------------------------------------------------------
    # Hilfsmethoden (Panasonic-spezifisch, nicht Teil des Interface)
    # -----------------------------------------------------------------------

    def query_camera_id(self, ip: str, port: str) -> str | None:
        """
        Sendet QID-Abfrage und gibt die erkannte Modell-ID zurück.

        Gibt None zurück wenn keine Verbindung möglich oder Modell nicht erkennbar.
        Logt Fehler intern — wirft keine Exception nach außen.

        Ersetzt smart_reset/http_client.query_camera_id().
        """
        try:
            body = self.send_command(ip, port, "cmd=QID&res=1")
        except CameraConnectionError as exc:
            logger.error(f"QID query failed: {exc}")
            return None
        except CameraResponseError as exc:
            logger.error(f"QID query HTTP error: {exc}")
            return None

        if self.is_error(body):
            logger.error(f"QID returned camera error: {body}")
            return None

        model = self.detect_model(body)
        if not model:
            logger.warning(f"QID response not recognized as model ID: '{body}'")
        return model

    def register_notifications(self, ip: str, port: str, my_port: int) -> bool:
        """
        Registriert diesen Client für Kamera-Update-Notifications.

        GET /cgi-bin/event?connect=start&my_port=<my_port>&uid=0

        Die Kamera öffnet danach bei jeder Einstellungsänderung (auch über
        ihr eigenes Web-UI) eine TCP-Verbindung zu my_port und pusht den
        geänderten Befehl. Best-effort: gibt False zurück statt zu werfen,
        da fehlende Notification-Unterstützung den Connect-Flow nicht
        blockieren darf.
        """
        return self._event_request(ip, port, "start", my_port)

    def deregister_notifications(self, ip: str, port: str, my_port: int) -> bool:
        """
        Meldet diesen Client von Kamera-Update-Notifications ab.

        GET /cgi-bin/event?connect=stop&my_port=<my_port>&uid=0
        """
        return self._event_request(ip, port, "stop", my_port)

    def _event_request(self, ip: str, port: str, connect: str, my_port: int) -> bool:
        url = f"http://{ip}:{port}/cgi-bin/event?connect={connect}&my_port={my_port}&uid=0"
        try:
            response = requests.get(url, timeout=_DEFAULT_TIMEOUT)
        except requests.exceptions.RequestException as exc:
            logger.warning(f"Update-notification {connect} request failed for {url}: {exc}")
            return False
        if response.status_code != 204:
            logger.warning(
                f"Update-notification {connect} request to {url} returned "
                f"HTTP {response.status_code} (expected 204)"
            )
            return False
        return True
