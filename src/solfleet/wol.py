from __future__ import annotations

import socket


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


def send_magic_packet(
    mac: str,
    broadcast: str = "255.255.255.255",
    port: int = 9,
    *,
    dry_run: bool = False,
) -> bytes:
    packet = build_magic_packet(mac)
    if dry_run:
        return packet
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast, port))
    return packet
