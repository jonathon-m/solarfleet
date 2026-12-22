from __future__ import annotations

import fcntl
import os
import socket
import struct
from pathlib import Path

SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B
SKIP_PREFIXES = ("docker", "veth", "virbr", "hassio", "zt", "tun", "tap", "wg", "br-")


def normalize_mac(mac: str) -> bytes:
    cleaned = mac.strip().lower().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) != 6 or not all(len(part) == 2 and all(c in "0123456789abcdef" for c in part) for part in parts):
        raise ValueError(f"Not a MAC address: {mac}")
    return bytes(int(part, 16) for part in parts)


def canonical_mac(mac: str) -> str:
    return ":".join(f"{byte:02x}" for byte in normalize_mac(mac))


def build_magic_packet(mac: str) -> bytes:
    address = normalize_mac(mac)
    return b"\xff" * 6 + address * 16


def directed_broadcast(address: str, netmask: str) -> str:
    packed = struct.unpack("!I", socket.inet_aton(address))[0]
    mask = struct.unpack("!I", socket.inet_aton(netmask))[0]
    return socket.inet_ntoa(struct.pack("!I", packed | (~mask & 0xFFFFFFFF)))


def _iface_ipv4(name: str, request: int) -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", name.encode("utf-8")[:15])
        result = fcntl.ioctl(sock.fileno(), request, packed)
    except OSError:
        return None
    finally:
        sock.close()
    return socket.inet_ntoa(result[20:24])


def lan_broadcasts(root: Path | None = None) -> list[tuple[str, str, str]]:
    """Return (interface, local address, subnet broadcast) for each LAN IPv4 interface."""
    net = root or Path("/sys/class/net")
    if not net.is_dir():
        return []
    found: list[tuple[str, str, str]] = []
    for iface in sorted(net.iterdir(), key=lambda path: path.name):
        name = iface.name
        if name == "lo" or name.startswith(SKIP_PREFIXES):
            continue
        address = _iface_ipv4(name, SIOCGIFADDR)
        netmask = _iface_ipv4(name, SIOCGIFNETMASK)
        if not address or not netmask or address.startswith("127."):
            continue
        found.append((name, address, directed_broadcast(address, netmask)))
    return found


def wake_targets(broadcast: str = "255.255.255.255") -> list[tuple[str | None, str]]:
    """Choose where to send. The stored default means discover each LAN broadcast."""
    if broadcast and broadcast != "255.255.255.255":
        return [(None, broadcast)]
    found = [(address, subnet) for _name, address, subnet in lan_broadcasts()]
    if found:
        return found
    return [(None, "255.255.255.255")]


def wired_interfaces(root: Path | None = None) -> list[tuple[str, str]]:
    """Physical Ethernet ports as (name, mac). Virtual and wireless interfaces are left out."""
    net = root or Path("/sys/class/net")
    if not net.is_dir():
        return []
    found: list[tuple[str, str]] = []
    for iface in sorted(net.iterdir(), key=lambda path: path.name):
        name = iface.name
        if name == "lo" or name.startswith(SKIP_PREFIXES):
            continue
        if not (iface / "device").exists():
            continue
        if (iface / "wireless").exists() or (iface / "phy80211").exists():
            continue
        address = iface / "address"
        if not address.is_file():
            continue
        mac = address.read_text(encoding="utf-8").strip().lower()
        if not mac or mac == "00:00:00:00:00:00":
            continue
        found.append((name, mac))
    return found


def ethernet_magic_frame(source_mac: str, target_mac: str) -> bytes:
    """Ethernet broadcast carrying a magic packet. Ethertype 0x0842 is Wake-on-LAN."""
    payload = build_magic_packet(target_mac)
    return b"\xff" * 6 + normalize_mac(source_mac) + struct.pack("!H", 0x0842) + payload


def _unique(items: list[str]) -> list[str]:
    found: list[str] = []
    for item in items:
        if item not in found:
            found.append(item)
    return found


def _send_udp(local: str | None, dest: str, port: int, packet: bytes) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if local:
            sock.bind((local, 0))
        sock.sendto(packet, (dest, port))


def _send_ethernet(iface: str, frame: bytes) -> None:
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW) as sock:
        sock.bind((iface, 0))
        sock.send(frame)


def send_magic_packet(
    mac: str,
    broadcast: str = "255.255.255.255",
    port: int = 9,
    *,
    dry_run: bool = False,
    root: Path | None = None,
) -> list[str]:
    """Send a magic packet on each wired port, as an Ethernet frame and as UDP.

    A name containing "ethernet" means a layer-2 frame left that port. UDP
    broadcasts alone are easy to lose on a virtual or Wi-Fi interface.
    """
    packet = build_magic_packet(mac)
    ports: list[int] = []
    for item in (port, 9, 7):
        if item not in ports:
            ports.append(item)
    ifaces = wired_interfaces(root)
    if dry_run:
        labels = [f"{name} ethernet" for name, _source in ifaces]
        labels.extend(dest for _local, dest in wake_targets(broadcast))
        return _unique(labels) or ["255.255.255.255"]
    sent: list[str] = []
    errors: list[str] = []
    for name, source in ifaces:
        try:
            _send_ethernet(name, ethernet_magic_frame(source, mac))
            sent.append(f"{name} ethernet")
        except OSError as exc:
            errors.append(f"{name} ethernet ({exc})")
        address = _iface_ipv4(name, SIOCGIFADDR)
        netmask = _iface_ipv4(name, SIOCGIFNETMASK)
        if not address or not netmask or address.startswith("127."):
            continue
        dest = directed_broadcast(address, netmask)
        for item in ports:
            try:
                _send_udp(address, dest, item, packet)
                sent.append(f"{name} {dest}:{item}")
            except OSError as exc:
                errors.append(f"{name} {dest}:{item} ({exc})")
    if not ifaces:
        for local, dest in wake_targets(broadcast):
            for item in ports:
                try:
                    _send_udp(local, dest, item, packet)
                    sent.append(f"{dest}:{item}")
                except OSError as exc:
                    errors.append(f"{dest}:{item} ({exc})")
    if not sent:
        detail = "; ".join(errors) or "no network interface accepted the packet"
        if not ifaces:
            detail = "no wired network port is visible. " + detail
        raise OSError(f"Wake-on-LAN packet was not sent. {detail}")
    return _unique(sent)
