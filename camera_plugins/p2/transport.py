"""
camera_plugins/p2/transport.py — Panasonic P2 Device Control Protocol Transport.

Implementiert CameraProtocol für das P2-Protokoll:
  - TCP-Verbindung auf Port 49152 (Control Channel)
  - XML-basiertes Nachrichtenformat (<P2Control> Root-Element)
  - MD5-Digest-Authentifizierung (Login → Realm+Nonce → MD5-Hash)
  - Zustandslos: jeder send_command()-Aufruf öffnet eine neue TCP-Verbindung

Protokoll-Ablauf pro Befehl:
  1. TCP connect zu port 49152
  2. Sende <P2Control><Login>username</Login></P2Control>
  3. Empfange <Realm> und <Nonce>
  4. Berechne auth = MD5(MD5(user:realm:pass):nonce)
  5. Sende <P2Control><Auth>auth</Auth>{command}</P2Control>
  6. Empfange Antwort-XML
  7. TCP close
"""

from __future__ import annotations

import hashlib
import logging
import socket
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from core.exceptions import (
    CameraConnectionError,
    CameraDiscoveryError,
    CameraResponseError,
)
from core.interfaces import CameraProtocol
from core.models import DiscoveredCamera

logger = logging.getLogger(__name__)

_DEFAULT_PORT = "49152"
_CONNECT_TIMEOUT = 5.0
_READ_TIMEOUT = 5.0
_RECV_SIZE = 4096
_MAX_RESPONSE_BYTES = 16 * 1024  # 16 KB — P2-Spezifikation
_CLOSING_TAG = b"</P2Control>"


def _compute_auth(username: str, password: str, realm: str, nonce: str) -> str:
    """MD5-Digest wie in P2-Spezifikation Section 6.2 definiert."""
    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode()).hexdigest()
    return hashlib.md5(f"{ha1}:{nonce}".encode()).hexdigest()


def _recv_xml(sock: socket.socket) -> str:
    """
    Liest vom Socket bis </P2Control> empfangen wurde.

    Puffert bis zu _MAX_RESPONSE_BYTES. Wirft CameraResponseError wenn
    die Nachricht zu groß ist oder die Verbindung unerwartet getrennt wird.
    """
    buf = b""
    while True:
        try:
            chunk = sock.recv(_RECV_SIZE)
        except socket.timeout as exc:
            raise CameraConnectionError("P2 socket read timeout") from exc
        if not chunk:
            raise CameraConnectionError("P2 connection closed unexpectedly")
        buf += chunk
        if len(buf) > _MAX_RESPONSE_BYTES:
            raise CameraResponseError("P2 response exceeds 16 KB limit", status_code=0, body="")
        if _CLOSING_TAG in buf:
            break
    return buf.decode("utf-8", errors="replace")


class P2Transport(CameraProtocol):
    """
    Transport-Implementierung für Panasonic P2-Geräte (Varicam, AJ-Serie).

    Credentials default: admin / "" (leeres Passwort) — Panasonic-Werkseinstellung.
    Kann mit username/password im Konstruktor überschrieben werden.
    """

    def __init__(self, username: str = "admin", password: str = "") -> None:
        self._username = username
        self._password = password

    @property
    def default_port(self) -> str:
        return _DEFAULT_PORT

    # -----------------------------------------------------------------------
    # CameraProtocol — send_command
    # -----------------------------------------------------------------------

    def send_command(self, ip: str, port: str, command: str) -> str:
        """
        Führt einen vollständigen P2-Request-Zyklus durch:
        connect → login → send command → receive → close.

        command: XML-Fragment als innerer Inhalt des <P2Control>-Elements,
                 z. B. '<Query Type="env"/>' oder
                 '<DeckConfig Type="set_remote"><Mode>ON</Mode></DeckConfig>'

        Gibt den vollständigen Antwort-XML-String zurück.

        Wirft:
            CameraConnectionError  — TCP-Fehler oder Timeout
            CameraResponseError    — ungültige P2-Antwort
        """
        logger.info(f"P2 TCP CMD: {ip}:{port} → {command}")
        try:
            sock = socket.create_connection((ip, int(port)), timeout=_CONNECT_TIMEOUT)
        except (OSError, socket.timeout) as exc:
            raise CameraConnectionError(f"Cannot connect to {ip}:{port}: {exc}") from exc

        sock.settimeout(_READ_TIMEOUT)
        try:
            # Schritt 1: Login
            login_msg = f"<P2Control><Login>{self._username}</Login></P2Control>"
            sock.sendall(login_msg.encode("utf-8"))
            login_resp = _recv_xml(sock)
            logger.debug(f"P2 LOGIN RESP: {login_resp}")

            root = ET.fromstring(login_resp)
            realm = root.findtext("Realm") or ""
            nonce = root.findtext("Nonce") or ""
            if not realm or not nonce:
                raise CameraResponseError(
                    f"P2 login: no Realm/Nonce in response: {login_resp!r}",
                    status_code=0,
                    body=login_resp,
                )

            # Schritt 2: Auth berechnen und Befehl senden
            auth_hash = _compute_auth(self._username, self._password, realm, nonce)
            cmd_msg = f"<P2Control><Auth>{auth_hash}</Auth>{command}</P2Control>"
            sock.sendall(cmd_msg.encode("utf-8"))

            # Schritt 3: Antwort lesen
            response = _recv_xml(sock)
            logger.info(f"P2 TCP RESP: {response}")
            return response

        except ET.ParseError as exc:
            raise CameraResponseError(
                f"P2 malformed XML response: {exc}", status_code=0, body=""
            ) from exc
        finally:
            try:
                sock.close()
            except OSError:
                pass

    # -----------------------------------------------------------------------
    # CameraProtocol — detect_model
    # -----------------------------------------------------------------------

    def detect_model(self, response: str) -> str | None:
        """
        Extrahiert <ModelName> aus der Query-env-Antwort.

        Beispiel-Antwort:
          <P2Control><ModelName>VariCam 35</ModelName><Result>OK</Result></P2Control>
        """
        if not response:
            return None
        try:
            root = ET.fromstring(response)
            return root.findtext("ModelName") or None
        except ET.ParseError:
            return None

    # -----------------------------------------------------------------------
    # CameraProtocol — is_error
    # -----------------------------------------------------------------------

    def is_error(self, response: str) -> bool:
        """
        True wenn die P2-Antwort einen Fehler signalisiert.

        Fehler-Indikatoren:
          <Result>NG</Result>  — explizite Ablehnung
          <Error>...</Error>   — Fehler-Element vorhanden
        """
        if not response:
            return False
        try:
            root = ET.fromstring(response)
            result = root.findtext("Result")
            if result and result.strip().upper() == "NG":
                return True
            return root.find("Error") is not None
        except ET.ParseError:
            return False

    # -----------------------------------------------------------------------
    # CameraProtocol — build_query / build_command
    # -----------------------------------------------------------------------

    def build_query(self, key: str) -> str:
        """
        Baut einen P2-Query-Befehl aus einem Query-Type-Key.

        key = "env"  →  '<Query Type="env"/>'
        """
        return f'<Query Type="{key}"/>'

    def build_command(self, cmd: str) -> str:
        """
        P2-Befehle sind bereits vollständige XML-Fragmente — wird unverändert
        zurückgegeben. P2-Module verwenden run_reset() statt RESET_COMMANDS,
        daher wird diese Methode im Normalbetrieb nicht aufgerufen.
        """
        return cmd

    # -----------------------------------------------------------------------
    # CameraProtocol — discover
    # -----------------------------------------------------------------------

    def discover(self, timeout: float = 2.5) -> list[DiscoveredCamera]:
        """
        Scannt das lokale /24-Subnetz auf TCP-Port 49152 nach P2-Geräten.

        Jeder Host wird parallel mit einem kurzen TCP-Connect-Timeout geprüft.
        Antwortet ein Host auf Port 49152, wird query_camera_id() aufgerufen
        um das Modell zu ermitteln.
        """
        local_ip = _get_local_ip()
        if not local_ip:
            return []

        subnet_prefix = ".".join(local_ip.split(".")[:3])
        candidates = [f"{subnet_prefix}.{i}" for i in range(1, 255)]

        found: list[DiscoveredCamera] = []

        def probe(ip: str) -> DiscoveredCamera | None:
            try:
                with socket.create_connection((ip, int(_DEFAULT_PORT)), timeout=0.4):
                    pass
            except (OSError, socket.timeout):
                return None
            model = self.query_camera_id(ip, _DEFAULT_PORT)
            if not model:
                return None
            return DiscoveredCamera(
                ip=ip,
                port=_DEFAULT_PORT,
                model=model,
                label=f"{model} ({ip}:{_DEFAULT_PORT})",
            )

        with ThreadPoolExecutor(max_workers=64) as executor:
            futures = {executor.submit(probe, ip): ip for ip in candidates}
            for future in as_completed(futures):
                result = future.result()
                if result:
                    found.append(result)

        return found

    # -----------------------------------------------------------------------
    # CameraProtocol — query_camera_id
    # -----------------------------------------------------------------------

    def query_camera_id(self, ip: str, port: str) -> str | None:
        """
        Sendet Query env und gibt den <ModelName>-Wert zurück.

        Gibt None zurück wenn keine Verbindung möglich oder Modell nicht erkennbar.
        Logt Fehler intern — wirft keine Exception nach außen.
        """
        try:
            response = self.send_command(ip, port, '<Query Type="env"/>')
        except (CameraConnectionError, CameraResponseError) as exc:
            logger.debug(f"P2 query_camera_id {ip}:{port} failed: {exc}")
            return None
        model = self.detect_model(response)
        if not model:
            logger.warning(f"P2 Query env: no <ModelName> in response from {ip}:{port}")
        return model


def _get_local_ip() -> str | None:
    """Ermittelt die lokale IP-Adresse über einen UDP-Dummy-Connect."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return None
