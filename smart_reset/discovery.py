"""UDP camera discovery — platform-independent, no UI dependencies."""

import hashlib
import ipaddress
import json
import logging
import re
import socket
import subprocess
import time
from typing import Optional

# ---------------------------------------------------------------------------
# IP helpers
# ---------------------------------------------------------------------------

def is_valid_ipv4(value: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
        return False
    return True


def ipv4_bytes_to_str(parts: list[int]) -> str:
    return ".".join(str(p) for p in parts)


def get_local_ipv4s() -> list[str]:
    """Return all usable local IPv4 addresses via multiple strategies."""
    ips: list[str] = []

    # Strategy 1: ipconfig output (Windows)
    try:
        output = subprocess.check_output(
            ["ipconfig"],
            text=True,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="ignore",
        )
        for cand in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", output):
            if is_valid_ipv4(cand) and cand not in ips:
                ips.append(cand)
    except (OSError, subprocess.SubprocessError):
        pass

    # Strategy 2: UDP connect trick
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and is_valid_ipv4(ip) and ip not in ips:
            ips.append(ip)
    except OSError:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass

    # Strategy 3: getaddrinfo
    try:
        addrinfos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        addrinfos = []
    for family, _socktype, _proto, _canonname, sockaddr in addrinfos:
        if family != socket.AF_INET:
            continue
        cand = sockaddr[0]
        if is_valid_ipv4(cand) and cand not in ips:
            ips.append(cand)

    # Strategy 4: gethostbyname
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        if host_ip and is_valid_ipv4(host_ip) and host_ip not in ips:
            ips.append(host_ip)
    except OSError:
        pass

    return ips


# ---------------------------------------------------------------------------
# Interface info (MAC + netmask via ipconfig /all)
# ---------------------------------------------------------------------------

def _parse_ipconfig_interface_info(output: str, target_ips: set[str]) -> dict[str, dict[str, str]]:
    ipv4_regex = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
    # Boundary lookaround (not \b, which doesn't separate two hex-dash groups
    # from each other) -- without it this also matches the first 6 groups of
    # the longer "DHCPv6-Client-DUID" field (also dash-separated hex pairs,
    # e.g. "00-01-00-01-30-58-2B-15-84-BA-59-F1-B6-2B"), which appears after
    # "Physische Adresse"/"Physical Address" in ipconfig /all output and so
    # silently overwrote the real MAC with a garbage value -- confirmed live
    # 2026-08-06: this fed a wrong source MAC into the Easy-IP-Setup TLV
    # commit packet, which the camera accepted (ack) but never applied.
    mac_regex = re.compile(
        r"(?<![0-9A-Fa-f:-])([0-9A-Fa-f]{2}(?:[-:][0-9A-Fa-f]{2}){5})(?![0-9A-Fa-f:-])"
    )
    mask_regex = re.compile(
        r"\b(?:255|254|252|248|240|224|192|128|0)"
        r"\.(?:255|254|252|248|240|224|192|128|0)"
        r"\.(?:255|254|252|248|240|224|192|128|0)"
        r"\.(?:255|254|252|248|240|224|192|128|0)\b"
    )

    info: dict[str, dict[str, str]] = {}
    current_ips: list[str] = []
    current_mac: Optional[str] = None
    current_mask: Optional[str] = None

    def _flush():
        if not current_ips:
            return
        for current_ip in current_ips:
            if current_ip not in target_ips:
                continue
            entry = info.setdefault(current_ip, {})
            if current_mac:
                entry["mac"] = current_mac
            if current_mask:
                entry["netmask"] = current_mask

    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            _flush()
            current_ips = []
            current_mac = None
            current_mask = None
            continue
        mac_match = mac_regex.search(line)
        if mac_match:
            current_mac = mac_match.group(1)
        for ip_match in ipv4_regex.findall(line):
            if ip_match not in current_ips:
                current_ips.append(ip_match)
        mask_match = mask_regex.search(line)
        if mask_match:
            current_mask = mask_match.group(0)

    _flush()
    return info


def get_ipconfig_interface_info(target_ips: list[str]) -> dict[str, dict[str, str]]:
    try:
        output = subprocess.check_output(
            ["ipconfig", "/all"],
            text=True,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="ignore",
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    return _parse_ipconfig_interface_info(output, set(target_ips))


def _calc_broadcast_addr(ip: str, netmask: Optional[str] = None) -> str:
    try:
        network = ipaddress.ip_network(
            f"{ip}/{netmask}" if netmask else f"{ip}/24", strict=False
        )
    except ValueError:
        return "255.255.255.255"
    return str(network.broadcast_address)


def _get_source_mac(ip: Optional[str], mac_text: Optional[str] = None) -> list[int]:
    if mac_text:
        try:
            return [int(p, 16) for p in mac_text.replace("-", ":").split(":")]
        except ValueError:
            pass
    return [2, 0, 0, 0, 0, 0]


# ---------------------------------------------------------------------------
# Discovery packet construction + parsing (Panasonic protocol)
# ---------------------------------------------------------------------------

def _build_discovery_request(source_mac: list[int], source_ip: list[int]) -> bytes:
    return bytes([
        0x00, 0x01, 0x00, 0x2A, 0x00, 0x0D, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        source_mac[0], source_mac[1], source_mac[2],
        source_mac[3], source_mac[4], source_mac[5],
        source_ip[0], source_ip[1], source_ip[2], source_ip[3],
        0x00, 0x00, 0x20, 0x11, 0x1E, 0x11, 0x23, 0x1F, 0x1E, 0x19, 0x13,
        0x00, 0x00, 0x00, 0x01,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xFF, 0xF0,
        0x00, 0x26, 0x00, 0x20, 0x00, 0x21, 0x00, 0x22, 0x00, 0x23, 0x00, 0x25, 0x00, 0x28,
        0x00, 0x40, 0x00, 0x41, 0x00, 0x42, 0x00, 0x44, 0x00, 0xA5, 0x00, 0xA6, 0x00, 0xA7,
        0x00, 0xA8, 0x00, 0xAD, 0x00, 0xB3, 0x00, 0xB4, 0x00, 0xB7, 0x00, 0xB8,
        0xFF, 0xFF, 0x12, 0x21,
    ])


def _parse_camera_configuration(datagram: bytes) -> Optional[dict]:
    if len(datagram) <= 58:
        return None

    def _index_map(data: bytes) -> dict[int, slice]:
        idx: dict[int, slice] = {}
        cursor = 58
        while cursor < len(data) - 4:
            length = (data[cursor + 2] << 8) + data[cursor + 3]
            field_id = (data[cursor] << 8) + data[cursor + 1]
            start = cursor + 4
            end = start + length
            if end > len(data):
                break
            idx[field_id] = slice(start, end)
            cursor += length + 4
        return idx

    def _get(field_id: int) -> Optional[bytes]:
        s = index.get(field_id)
        return datagram[s] if s else None

    def _double_check(primary: int, alternate: int) -> Optional[bytes]:
        a, b = _get(primary), _get(alternate)
        if a is None or b is None or a != b:
            return None
        return a

    def _decode_c_string(raw: bytes) -> str:
        try:
            raw = raw[: raw.index(0)]
        except ValueError:
            pass
        return raw.decode("utf-8", errors="ignore")

    index = _index_map(datagram)
    mac = list(datagram[6:12])

    ip_slice       = _double_check(0x20, 0xA0)
    netmask_slice  = _double_check(0x21, 0xA1)
    gateway_slice  = _double_check(0x22, 0xA2)
    dns_slice      = _get(0x23)
    port_slice     = _double_check(0x25, 0x44)
    model_slice    = _get(0xA8)
    name_slice     = _get(0xA7)

    if not all([ip_slice, netmask_slice, gateway_slice, dns_slice, port_slice, model_slice, name_slice]):
        return None

    port = (port_slice[0] << 8) + port_slice[1]

    return {
        "mac":           mac,
        "ip":            list(ip_slice),
        "netmask":       list(netmask_slice),
        "gateway":       list(gateway_slice),
        "dns_primary":   list(dns_slice[:4]),
        "dns_secondary": list(dns_slice[4:8]),
        "port":          port,
        "model":         _decode_c_string(model_slice),
        "name":          _decode_c_string(name_slice),
        # Full raw TLV field map (field_id -> bytes), kept alongside the named
        # fields above. Needed by set_static_network()/reset_to_dhcp(): some
        # camera firmwares expect a reconfiguration commit packet to echo back
        # auxiliary fields (IPv6 block, vendor/flag bytes, ...) unchanged from
        # the camera's own last discovery announcement, not just the network
        # fields being changed. Does not affect any existing caller — it's an
        # additional key on the returned dict.
        "extra_tlvs":    {field_id: bytes(datagram[s]) for field_id, s in index.items()},
    }


# ---------------------------------------------------------------------------
# Socket lifecycle
# ---------------------------------------------------------------------------

def create_discovery_socket() -> Optional[socket.socket]:
    """Create and bind the UDP socket used for discovery. Returns None on failure."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except OSError:
        pass
    try:
        sock.bind(("", 10669))
    except OSError:
        try:
            sock.bind(("", 0))
        except OSError:
            sock.close()
            logging.error("Discovery socket bind failed.")
            return None
    # Windows-only: by default, an ICMP "port unreachable" reply to any packet
    # this socket sent (e.g. the 127.0.0.1 emulator probe below, when nothing
    # is listening there) makes the *next* recvfrom() on this same UDP socket
    # raise WinError 10054 (WSAECONNRESET) -- even though UDP is connectionless
    # and this has nothing to do with a real camera's reply. Disabling this
    # behavior is the standard fix; harmless no-op on platforms without it.
    if hasattr(socket, "SIO_UDP_CONNRESET"):
        try:
            sock.ioctl(socket.SIO_UDP_CONNRESET, False)
        except OSError:
            pass
    return sock


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def discover_cameras(sock: socket.socket) -> list[dict]:
    """
    Send UDP discovery broadcast and collect camera responses.

    Returns a list of camera config dicts, each with keys:
      mac, ip (list[int]), port, model, name, netmask, gateway,
      dns_primary, dns_secondary.

    Caller owns the socket lifecycle (create / close).
    """
    local_ips = get_local_ipv4s()
    if not local_ips:
        logging.info("Network scan aborted: no local IPv4 address found.")
        return []

    ipconfig_info = get_ipconfig_interface_info(local_ips)

    target_packets: dict[str, bytes] = {}
    for ip in local_ips:
        try:
            parts = [int(o) for o in ipaddress.IPv4Address(ip).packed]
        except (ValueError, ipaddress.AddressValueError):
            continue
        info = ipconfig_info.get(ip, {})
        broadcast = _calc_broadcast_addr(ip, info.get("netmask"))
        mac = _get_source_mac(ip, info.get("mac"))
        packet = _build_discovery_request(mac, parts)
        target_packets.setdefault(broadcast, packet)
        target_packets.setdefault("255.255.255.255", packet)

    if not target_packets:
        logging.info("Network scan aborted: no valid local IPv4 address found.")
        return []

    configs: list[dict] = []
    seen: set[tuple] = set()

    try:
        sock.settimeout(0.3)

        # Flush stale datagrams.
        while True:
            try:
                sock.recvfrom(4096)
            except (socket.timeout, OSError):
                break

        for broadcast_addr, packet in target_packets.items():
            try:
                sock.sendto(packet, (broadcast_addr, 10670))
            except OSError:
                continue

        import time
        deadline = time.time() + 2.5
        while time.time() < deadline:
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError as exc:
                # Defense-in-depth alongside the SIO_UDP_CONNRESET fix above:
                # a transient recv error (e.g. an unrelated ICMP response)
                # must not abort the whole scan and discard a real camera's
                # reply that simply hasn't arrived yet.
                logging.debug(f"Discovery recv transient error (ignored): {exc}")
                continue
            if len(data) < 4 or data[:4] != b"\x00\x01\x01\x75":
                continue
            config = _parse_camera_configuration(data)
            if not config:
                continue
            key = tuple(config["mac"])
            if key in seen:
                continue
            seen.add(key)
            configs.append(config)

    except OSError as exc:
        logging.error(f"Discovery socket error: {exc}")
        return []

    return configs


def discover_at(sock: socket.socket, ip: str) -> Optional[dict]:
    """
    Sends a single, targeted (unicast) discovery request directly to `ip`
    and waits briefly for a reply -- unlike discover_cameras(), which only
    ever broadcasts. Windows does not loop broadcast traffic back to a
    listener on the same host, so this is the only way to find a camera
    (or emulator) running on the same machine as this process. Used by the
    manual-Connect auto-discovery path (web/app.py) -- intentionally kept
    separate from discover_cameras()/"Scan Network", which this does not
    touch or affect in any way.

    Returns a single formatted camera dict (see format_discovered_cameras())
    or None if no valid reply arrives within ~1s. Caller owns the socket
    lifecycle (create / close), same as discover_cameras().
    """
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        return None

    packet = _build_discovery_request(_get_source_mac(None), [127, 0, 0, 1])

    try:
        sock.settimeout(0.3)
        while True:
            try:
                sock.recvfrom(4096)
            except (socket.timeout, OSError):
                break

        try:
            sock.sendto(packet, (ip, 10670))
        except OSError as exc:
            logging.debug(f"Targeted discovery send failed for {ip}: {exc}")
            return None

        deadline = time.time() + 1.0
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError as exc:
                logging.debug(f"Targeted discovery recv transient error (ignored): {exc}")
                continue
            if addr[0] != ip:
                continue
            if len(data) < 4 or data[:4] != b"\x00\x01\x01\x75":
                continue
            config = _parse_camera_configuration(data)
            if not config:
                continue
            formatted = format_discovered_cameras([config])
            return formatted[0] if formatted else None
    except OSError as exc:
        logging.error(f"Targeted discovery socket error for {ip}: {exc}")
        return None

    return None


def _mac_bytes_to_colon_str(mac: list[int]) -> str:
    return ":".join(f"{b:02X}" for b in mac)


def format_discovered_cameras(configs: list[dict]) -> list[dict]:
    """
    Convert raw config dicts to the format used by the UI / API:
      [{"label": "AW-UE160 (192.168.0.10:80)", "model": ..., "ip": ..., "port": ...}]

    Also carries "mac" (colon-separated string), "netmask", "gateway",
    "dns_primary"/"dns_secondary" (dotted strings) and the raw "extra_tlvs"
    map through — needed to prefill and correctly execute a "Configure IP"
    action (set_static_network()/reset_to_dhcp()) for a selected camera
    without a second discovery round-trip.
    """
    result = []
    for config in configs:
        model = config.get("model") or "Camera"
        ip = ipv4_bytes_to_str(config.get("ip", []))
        port = config.get("port", 80)
        if ip:
            result.append({
                "label": f"{model} ({ip}:{port})",
                "model": model,
                "ip": ip,
                "port": str(port),
                "mac": _mac_bytes_to_colon_str(config.get("mac", [])),
                "netmask": ipv4_bytes_to_str(config.get("netmask", [])),
                "gateway": ipv4_bytes_to_str(config.get("gateway", [])),
                "dns_primary": ipv4_bytes_to_str(config.get("dns_primary", [])),
                "dns_secondary": ipv4_bytes_to_str(config.get("dns_secondary", [])),
                "extra_tlvs": config.get("extra_tlvs", {}),
            })
    return result


# ---------------------------------------------------------------------------
# Network configuration (Workflow 2: set static IP / reset to DHCP)
#
# Reimplemented from the publicly documented Panasonic "Easy IP Setup"
# protocol (see the project's plan notes) — no code from any GPL-licensed
# reference implementation is used here, only the wire-format constants
# (ports, field IDs, fixed header bytes, checksum formula), which describe
# the camera's actual protocol rather than any particular implementation.
# MUST be verified against real hardware before being trusted in production
# (see plan verification steps) — the fixed-header byte layout in particular
# was ambiguous in prose protocol write-ups and was only pinned down by
# cross-checking a public reference implementation's exact byte offsets.
# ---------------------------------------------------------------------------

_JSON_SEND_PORT = 10672
_JSON_RECV_PORT = 10671
_TLV_COMMIT_PORTS = (10669, 10670)
_APP_VERSION = "1.5.6"

# Primary / alternate TLV field-ID pairs for the network-config commit packet.
# Every field must appear twice (primary + alternate) with identical values —
# the camera rejects the packet if the two copies differ.
_TLV_IP, _TLV_ALT_IP = 0x0020, 0x00A0
_TLV_NETMASK, _TLV_ALT_NETMASK = 0x0021, 0x00A1
_TLV_GATEWAY, _TLV_ALT_GATEWAY = 0x0022, 0x00A2
_TLV_DNS, _TLV_ALT_DNS = 0x0023, 0x00A3
_TLV_PORT, _TLV_ALT_PORT = 0x0025, 0x0044
_TLV_USERNAME = 0x00B7
_TLV_PASSWORD = 0x00B8

# Auxiliary TLV fields some camera firmwares expect echoed back unchanged
# from the camera's own last discovery announcement (IPv6 block, vendor/flag
# bytes, firmware/build strings, ...). Filled from a prior discovery's
# extra_tlvs when available, else from a fixed default where one is known,
# else simply omitted from the packet.
_AUX_TLV_DEFAULTS: dict[int, bytes] = {
    0x0040: bytes(16),   # IPv6 link-local, all-zero
    0x0041: bytes(16),   # IPv6 gateway, all-zero
    0x0042: bytes(32),   # IPv6 DNS block, all-zero
    0x00A6: bytes([0x92]),
}
# Corrected 2026-08-06 against a real, packet-captured AW-UE160 Set-IP done
# by Panasonic's own Easy IP Setup Software: that exact exchange includes
# only these four aux fields (all zero except 0x00A6) -- echoing back the
# camera's own 0x0045/0x00A4/0x00A9/0x00AA/0x00B1/0x00B2/0x00B4/0x00B5/0x00B6
# announcement values (previously done here, from a prior discovery's
# extra_tlvs) is not part of a real commit and made the camera silently ack
# without ever applying the change -- see set_static_network()'s docstring.
_AUX_TLV_FIELD_IDS = (0x0040, 0x0041, 0x0042, 0x00A6)

# Field order used when assembling the commit packet's TLV section. Order is
# not protocol-significant (each field is self-describing via its ID) but is
# kept stable/predictable for readability and easier packet-capture diffing.
_RECONFIG_TLV_ORDER = (
    _TLV_IP, _TLV_NETMASK, _TLV_GATEWAY, _TLV_DNS, _TLV_PORT,
    0x0040, 0x0041, 0x0042, _TLV_ALT_PORT,
    _TLV_ALT_IP, _TLV_ALT_NETMASK, _TLV_ALT_GATEWAY, _TLV_ALT_DNS, 0x00A6,
)


def _checksum_trailer(data_without_trailer: bytes) -> bytes:
    """
    2-byte big-endian checksum trailer shared by the TLV binary packets and
    the pseudo-JSON packets: sum of all preceding bytes, +1, masked to 16
    bits.
    """
    checksum = (sum(data_without_trailer) + 1) & 0xFFFF
    return bytes([(checksum >> 8) & 0xFF, checksum & 0xFF])


def _tlv_field(field_id: int, value: bytes) -> bytes:
    return bytes([
        (field_id >> 8) & 0xFF, field_id & 0xFF,
        (len(value) >> 8) & 0xFF, len(value) & 0xFF,
    ]) + value


def _ascii_c_string(value: str) -> bytes:
    return value.encode("ascii", errors="ignore") + b"\x00"


def _mac_bytes_to_dash_str(mac: list[int]) -> str:
    return "-".join(f"{b:02X}" for b in mac)


def _build_network_config_commit(
    target_mac: list[int],
    source_mac: list[int],
    source_ip: list[int],
    ip: list[int],
    netmask: list[int],
    gateway: list[int],
    dns1: list[int],
    dns2: list[int],
    port: int,
    username: Optional[str],
    password: Optional[str],
    extra_tlvs: dict[int, bytes],
    profile_byte: int,
) -> bytes:
    """
    Builds the TLV binary "commit" packet for Workflow 2 (Network
    Configuration) / Workflow 2 DHCP reset. Sent twice per attempt, once
    with profile_byte=0x03 (primary) and once with 0x02 (fallback) — see
    set_static_network().
    """
    # 58-byte fixed header (bytes 0-57), matching the 58-byte offset where
    # TLV fields begin in both this packet and discovery-response packets
    # (see _parse_camera_configuration's cursor=58).
    # [0-5]  marker + length placeholder (filled in below) + const
    # [6-11] target MAC, [12-17] source MAC, [18-21] source IP
    # [22-32] fixed protocol marker, [33-57] fixed body incl. profile byte at [52]
    header = bytearray([
        0x00, 0x01, 0x00, 0x00, 0x00, 0x02,
        *target_mac,
        *source_mac,
        *source_ip,
        0x00, 0x01, 0x20, 0x11, 0x1E, 0x11, 0x23, 0x1F, 0x1E, 0x19, 0x13,
        0x00, 0x00, 0x02, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x01,
        profile_byte,   # 0x03 primary / 0x02 fallback
        0x00, 0x01, 0x00, 0x01,
        0x02,
    ])
    assert len(header) == 58

    port_bytes = bytes([(port >> 8) & 0xFF, port & 0xFF])
    dns_bytes = bytes(dns1) + bytes(dns2)

    fields: dict[int, bytes] = {
        _TLV_IP: bytes(ip),
        _TLV_NETMASK: bytes(netmask),
        _TLV_GATEWAY: bytes(gateway),
        _TLV_DNS: dns_bytes,
        _TLV_PORT: port_bytes,
        _TLV_ALT_IP: bytes(ip),
        _TLV_ALT_NETMASK: bytes(netmask),
        _TLV_ALT_GATEWAY: bytes(gateway),
        _TLV_ALT_DNS: dns_bytes,
        _TLV_ALT_PORT: port_bytes,
    }
    for field_id in _AUX_TLV_FIELD_IDS:
        if field_id in extra_tlvs:
            fields[field_id] = extra_tlvs[field_id]
        elif field_id in _AUX_TLV_DEFAULTS:
            fields[field_id] = _AUX_TLV_DEFAULTS[field_id]

    body = bytearray()
    for field_id in _RECONFIG_TLV_ORDER:
        value = fields.get(field_id)
        if value is not None:
            body += _tlv_field(field_id, value)
    if username:
        body += _tlv_field(_TLV_USERNAME, _ascii_c_string(username))
    if password:
        body += _tlv_field(_TLV_PASSWORD, _ascii_c_string(password))
    body += bytes([0xFF, 0xFF, 0x00, 0x00])  # trailer marker + checksum placeholder

    packet = header + body
    payload_length = len(packet) - 52
    packet[2] = (payload_length >> 8) & 0xFF
    packet[3] = payload_length & 0xFF
    packet[-2:] = _checksum_trailer(bytes(packet[:-2]))
    return bytes(packet)


def _pseudo_json_encode(value) -> str:
    """
    Panasonic's JSON UDP messages use a relaxed encoding with a trailing
    comma after every object/array — not valid strict JSON, but required by
    the camera's parser.
    """
    if isinstance(value, dict):
        parts = [f"{json.dumps(k)}:{_pseudo_json_encode(v)}" for k, v in value.items()]
        return "{" + ",".join(parts) + ",}"
    if isinstance(value, list):
        return "[" + ",".join(_pseudo_json_encode(v) for v in value) + ",]"
    return json.dumps(value)


def _json_datagram(message: dict) -> bytes:
    body = _pseudo_json_encode(message).encode("utf-8")
    marker = b"\xff\xff"
    return body + marker + _checksum_trailer(body + marker)


def _parse_json_datagram(data: bytes) -> Optional[dict]:
    if len(data) < 6 or data[-4:-2] != b"\xff\xff":
        return None
    try:
        text = data[:-4].decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = re.sub(r",\s*([}\]])", r"\1", text)  # relaxed trailing-comma JSON -> strict JSON
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _compute_access_token(username: str, password: str, random_number: str) -> str:
    raw = f"{username}:{password}:{random_number}".encode("utf-8")
    return hashlib.md5(raw).hexdigest().upper()


def create_network_config_socket() -> Optional[socket.socket]:
    """
    Create and bind the UDP socket used for the JSON auth stage of network
    configuration. Must bind 0.0.0.0:10671 (not the local IP) to receive
    broadcast replies — mirrors create_discovery_socket().
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except OSError:
        pass
    try:
        sock.bind(("0.0.0.0", _JSON_RECV_PORT))
    except OSError:
        sock.close()
        logging.error("Network-config JSON socket bind failed.")
        return None
    return sock


def _run_json_setup_handshake(
    sock: socket.socket,
    target_mac: list[int],
    source_mac: list[int],
    source_ip: str,
    username: str,
    password: str,
    ip: str,
    netmask: str,
    gateway: str,
    dns1: str,
    dns2: str,
    port: int,
    dhcp: bool,
) -> bool:
    """
    Runs the JSON auth stage of Workflow 2: Lookup -> Req-Pub -> (wait
    Inform) -> Setup -> (wait Ack-Client) -> Ack-Server.

    Returns True if the camera acknowledged the Setup message (Ack-Client
    received), proving the credentials were accepted. The actual network
    change is still driven by the binary TLV commit stage that follows this
    call (set_static_network() runs both in sequence).
    """
    target_mac_str = _mac_bytes_to_dash_str(target_mac)
    source_mac_str = _mac_bytes_to_dash_str(source_mac)
    sock.settimeout(0.2)

    lookup = {
        "app_info": {"app_version": _APP_VERSION, "app_operation": "Lookup"},
        "server_info": {"server_mac": source_mac_str, "server_ip": source_ip},
    }
    req_pub = {
        "app_info": {"app_version": _APP_VERSION, "app_operation": "Req-Pub"},
        "client_info": {"client_mac": target_mac_str},
        "server_info": {"server_mac": source_mac_str, "server_ip": source_ip},
    }
    sock.sendto(_json_datagram(lookup), ("255.255.255.255", _JSON_SEND_PORT))
    sock.sendto(_json_datagram(req_pub), ("255.255.255.255", _JSON_SEND_PORT))

    inform: Optional[dict] = None
    deadline = time.time() + 2.0
    while time.time() < deadline and inform is None:
        try:
            data, _addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        parsed = _parse_json_datagram(data)
        if not parsed:
            continue
        client_info = parsed.get("client_info") or {}
        if client_info.get("client_mac") != target_mac_str:
            continue
        if (parsed.get("app_info") or {}).get("app_operation") == "Inform":
            inform = parsed

    if inform is None:
        return False

    client_info = inform.get("client_info") or {}
    random_number = str(client_info.get("client_random_number", "")).strip()
    update_time = str(client_info.get("client_update_time", "")).strip()
    if not random_number or not update_time:
        return False

    access_number = _compute_access_token(username, password, random_number)
    setup = {
        "app_info": {"app_version": _APP_VERSION, "app_operation": "Setup"},
        "client_info": {
            "client_mac": target_mac_str,
            "client_model": str(client_info.get("client_model", "")),
            "client_name": str(client_info.get("client_name", "")),
            "client_firmware_ver": str(client_info.get("client_firmware_ver", "")),
            "client_status": str(client_info.get("client_status", "")) or "PowerOn",
            "client_update_time": update_time,
            "client_random_number": random_number,
        },
        "server_info": {
            "server_mac": source_mac_str,
            "server_ip": source_ip,
            "access_number": access_number,
        },
        "general_network": {"http_port": str(port), "https_port": "443"},
        "ipv4_info": {
            "ipv4_dhcp": "on" if dhcp else "off",
            "ipv4_addr": ip,
            "ipv4_prefix": netmask,
            "ipv4_gateway": gateway,
        },
        "ipv6_info": {
            "ipv6_auto": "on",
            "ipv6_addr": "::",
            "ipv6_gateway": "::",
            "ipv6_dhcp": "off",
        },
        "dns_info": {
            "dns_auto": "off",
            "dns_primary_server": dns1,
            "dns_secondary_server": dns2,
        },
    }
    sock.sendto(_json_datagram(setup), ("255.255.255.255", _JSON_SEND_PORT))

    ack_client_seen = False
    deadline = time.time() + 1.6
    while time.time() < deadline and not ack_client_seen:
        try:
            data, _addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        parsed = _parse_json_datagram(data)
        if not parsed:
            continue
        client_info = parsed.get("client_info") or {}
        if client_info.get("client_mac") != target_mac_str:
            continue
        if (parsed.get("app_info") or {}).get("app_operation") == "Ack-Client":
            ack_client_seen = True

    if ack_client_seen:
        ack_server = {
            "app_info": {"app_version": _APP_VERSION, "app_operation": "Ack-Server"},
            "client_info": {"client_mac": target_mac_str},
            "server_info": {"server_mac": source_mac_str, "server_ip": source_ip},
        }
        sock.sendto(_json_datagram(ack_server), ("255.255.255.255", _JSON_SEND_PORT))

    return ack_client_seen


def _send_network_config_commit(payload: bytes, target_ip: Optional[str]) -> list[int]:
    """
    Sends one TLV commit packet to all 4 destination combinations
    (broadcast/unicast x port 10669/10670) and collects ack status codes
    from responses within ~2.5s. 0x0202 and 0x0200 both mean accepted --
    confirmed against a real AW-UE160 on 2026-08-03 (two consecutive Set-IP
    commands both took effect on the camera while returning ack 0x0200; the
    previously assumed "0x0200 = rejected" was never hardware-verified and
    was wrong). No confirmed real-hardware rejection code is known yet.
    """
    send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    recv_socks: list[socket.socket] = []
    statuses: list[int] = []
    try:
        try:
            send_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            send_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except OSError:
            pass

        for recv_port in _TLV_COMMIT_PORTS:
            recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                recv_sock.bind(("0.0.0.0", recv_port))
                recv_sock.settimeout(0.05)
                recv_socks.append(recv_sock)
            except OSError:
                recv_sock.close()

        if not recv_socks:
            logging.error(
                "Network-config commit: could not bind any receive socket "
                "(ports %s in use) — aborting without waiting.", _TLV_COMMIT_PORTS
            )
            return statuses

        destinations = [("255.255.255.255", p) for p in _TLV_COMMIT_PORTS]
        if target_ip:
            destinations += [(target_ip, p) for p in _TLV_COMMIT_PORTS]
        for dest in destinations:
            try:
                send_sock.sendto(payload, dest)
            except OSError:
                continue

        deadline = time.time() + 2.5
        while time.time() < deadline:
            got_any = False
            for recv_sock in recv_socks:
                try:
                    data, addr = recv_sock.recvfrom(4096)
                except socket.timeout:
                    continue
                got_any = True
                if target_ip and addr[0] != target_ip:
                    continue
                if len(data) < 37 or data[0:6] != bytes([0x00, 0x01, 0x00, 0x00, 0x00, 0x03]):
                    continue
                statuses.append((data[35] << 8) | data[36])
            if not got_any:
                # Defense-in-depth: recv_socks is non-empty here (checked above),
                # so each socket's own 0.05s recv timeout already throttles this
                # loop -- this just guards against a future refactor removing
                # that guarantee and reintroducing an unthrottled busy-spin.
                time.sleep(0.01)
    finally:
        for recv_sock in recv_socks:
            try:
                recv_sock.close()
            except OSError:
                pass
        send_sock.close()
    return statuses


def _send_network_config_confirm(
    target_mac: list[int], source_mac: list[int], source_ip: list[int], target_ip: str
) -> None:
    """
    Sends the "type 0x04" closing handshake packet Easy IP Setup Software
    sends right after receiving the camera's type-0x03 commit ack -- found
    2026-08-06 via a real packet capture (pktmon) of a genuine, successful
    IP change. Without it, the camera acks the type-0x02 commit (status
    0x0200/0x0202, indistinguishable from a real success) but never actually
    applies it -- fire-and-forget, no reply expected, matches the captured
    exchange (nothing follows it there either).
    """
    header = bytearray([
        0x00, 0x01, 0x00, 0x00, 0x00, 0x04,
        *target_mac,
        *source_mac,
        *source_ip,
        0x00, 0x02, 0x20, 0x11, 0x1E, 0x11, 0x23, 0x1F, 0x1E, 0x19, 0x13,
        0x00, 0x00, 0x02, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0xFF, 0xFF, 0x00, 0x00,
    ])
    assert len(header) == 52
    header[-2:] = _checksum_trailer(bytes(header[:-2]))

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        destinations = [("255.255.255.255", 10670)]
        if target_ip:
            destinations.append((target_ip, 10670))
        for dest in destinations:
            try:
                sock.sendto(bytes(header), dest)
            except OSError:
                continue
    finally:
        sock.close()


def set_static_network(
    mac: list[int],
    current_ip: str,
    ip: str,
    netmask: str,
    gateway: str,
    dns1: str,
    dns2: str,
    port: int,
    username: Optional[str] = None,
    password: Optional[str] = None,
    dhcp: bool = False,
    extra_tlvs: Optional[dict[int, bytes]] = None,
) -> dict:
    """
    Runs Workflow 2 (Network Configuration) end-to-end for a single camera,
    identified by MAC — the protocol's stable identity key. current_ip is
    only used for the unicast fallback destination.

    If username/password are given, the JSON auth stage runs first and must
    succeed (Ack-Client received) before the binary commit stage is sent. A
    factory-default camera without an admin account can be reconfigured
    without credentials by omitting both — the binary commit is then sent
    unauthenticated, same as the JSON stage being skipped entirely.

    extra_tlvs (from a prior discover_cameras() result's "extra_tlvs" key)
    lets some auxiliary fields be echoed back unchanged, which some camera
    firmwares expect; safe to omit (falls back to known defaults / omits
    fields with none).

    Only changes camera IP settings within the camera's 20-minute Easy-IP
    accommodation window after boot — confirmed on 2026-08-03 against a real
    AW-UE160 (no attempt succeeded until the camera was rebooted to refresh
    this window). Outside the window, no ack_statuses are received at all
    (empty list) rather than an explicit rejection code — the previous
    assumption of an 0x0200 rejection ack was wrong (see
    _send_network_config_commit's docstring).

    Returns {"success": bool, "ack_statuses": [int, ...]}, optionally with
    an "error" key describing why success is False before any packet could
    be sent (e.g. no local IPv4, authentication failure). Never raises for
    network/protocol errors.
    """
    local_ips = get_local_ipv4s()
    if not local_ips:
        return {"success": False, "ack_statuses": [], "error": "No local IPv4 address found."}
    source_ip = local_ips[0]
    ipconfig_info = get_ipconfig_interface_info([source_ip])
    source_mac = _get_source_mac(source_ip, ipconfig_info.get(source_ip, {}).get("mac"))
    source_ip_bytes = list(ipaddress.IPv4Address(source_ip).packed)

    effective_ip = "0.0.0.0" if dhcp else ip
    effective_netmask = "0.0.0.0" if dhcp else netmask
    effective_gateway = "0.0.0.0" if dhcp else gateway
    effective_dns1 = "0.0.0.0" if dhcp else dns1
    effective_dns2 = "0.0.0.0" if dhcp else dns2

    if username and password:
        sock = create_network_config_socket()
        if sock is None:
            return {
                "success": False,
                "ack_statuses": [],
                "error": "Could not bind JSON config socket.",
            }
        try:
            authed = _run_json_setup_handshake(
                sock, mac, source_mac, source_ip, username, password,
                effective_ip, effective_netmask, effective_gateway,
                effective_dns1, effective_dns2, port, dhcp,
            )
        finally:
            sock.close()
        if not authed:
            return {
                "success": False,
                "ack_statuses": [],
                "error": "Authentication failed, or camera did not respond to the setup request.",
            }

    ip_bytes = list(ipaddress.IPv4Address(effective_ip).packed)
    netmask_bytes = list(ipaddress.IPv4Address(effective_netmask).packed)
    gateway_bytes = list(ipaddress.IPv4Address(effective_gateway).packed)
    dns1_bytes = list(ipaddress.IPv4Address(effective_dns1).packed)
    dns2_bytes = list(ipaddress.IPv4Address(effective_dns2).packed)

    all_statuses: list[int] = []
    for profile_byte in (0x03, 0x02):
        payload = _build_network_config_commit(
            target_mac=mac,
            source_mac=source_mac,
            source_ip=source_ip_bytes,
            ip=ip_bytes, netmask=netmask_bytes, gateway=gateway_bytes,
            dns1=dns1_bytes, dns2=dns2_bytes, port=port,
            username=username, password=password,
            extra_tlvs=extra_tlvs or {},
            profile_byte=profile_byte,
        )
        statuses = _send_network_config_commit(payload, current_ip)
        all_statuses.extend(statuses)
        if any(s in (0x0202, 0x0200) for s in statuses):
            # Closing handshake -- see _send_network_config_confirm's
            # docstring. Without this, the ack above is misleading: the
            # camera accepts the commit but never applies it.
            _send_network_config_confirm(mac, source_mac, source_ip_bytes, current_ip)

    return {
        "success": any(s in (0x0202, 0x0200) for s in all_statuses),
        "ack_statuses": all_statuses,
    }


def reset_to_dhcp(
    mac: list[int],
    current_ip: str,
    username: Optional[str] = None,
    password: Optional[str] = None,
    extra_tlvs: Optional[dict[int, bytes]] = None,
) -> dict:
    """Thin wrapper around set_static_network() with all-zero DHCP values."""
    return set_static_network(
        mac=mac, current_ip=current_ip,
        ip="0.0.0.0", netmask="0.0.0.0", gateway="0.0.0.0",
        dns1="0.0.0.0", dns2="0.0.0.0", port=80,
        username=username, password=password, dhcp=True,
        extra_tlvs=extra_tlvs,
    )
