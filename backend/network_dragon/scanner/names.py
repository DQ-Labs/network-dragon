"""Bounded hostname lookups for hosts that discovery just saw.

Three sources, each one UDP query per host, sent together and collected until a
single deadline: reverse DNS (PTR) through the resolver, mDNS legacy-unicast PTR
to the host itself (RFC 6762 6.7), and a NetBIOS node-status query to the host.
Nothing here can fail a scan: every packet error is dropped, and the caller gets
whatever answered in time. Names are untrusted and are validated before use.
"""

import ipaddress
import re
import secrets
import select
import socket
import struct
import time
from pathlib import Path

SOURCES = ("dns", "mdns", "netbios")
# A plain DNS-style name; anything else (spaces, markup, control bytes) is dropped.
NAME = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,251}[A-Za-z0-9_])?")
IGNORED = {"localhost", "localhost.localdomain"}
PTR, NBSTAT, IN = 12, 0x21, 1
PORTS = {"dns": 53, "mdns": 5353, "netbios": 137}
MAX_PACKET = 4096


def reverse_name(ip: str) -> str:
    return ipaddress.IPv4Address(ip).reverse_pointer


def encode_name(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("ascii")
        if not 0 < len(raw) < 64:
            raise ValueError("Invalid DNS label")
        out += bytes([len(raw)]) + raw
    return out + b"\x00"


def ptr_query(txid: int, ip: str, recursion: bool) -> bytes:
    flags = 0x0100 if recursion else 0
    return (
        struct.pack("!HHHHHH", txid, flags, 1, 0, 0, 0)
        + encode_name(reverse_name(ip))
        + (struct.pack("!HH", PTR, IN))
    )


def nbstat_query(txid: int) -> bytes:
    # The wildcard name "*" padded to 16 bytes, in NetBIOS first-level encoding.
    raw = b"*" + b"\x00" * 15
    encoded = bytes(c for b in raw for c in (0x41 + (b >> 4), 0x41 + (b & 0x0F)))
    return (
        struct.pack("!HHHHHH", txid, 0, 1, 0, 0, 0)
        + b"\x20"
        + encoded
        + b"\x00"
        + struct.pack("!HH", NBSTAT, IN)
    )


def read_name(packet: bytes, offset: int) -> tuple[str, int]:
    """Read a possibly compressed name; return it and the offset after it."""
    labels, end, jumps = [], None, 0
    while True:
        if offset >= len(packet):
            raise ValueError("Truncated name")
        length = packet[offset]
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(packet) or jumps > 16:
                raise ValueError("Bad compression pointer")
            if end is None:
                end = offset + 2
            offset = ((length & 0x3F) << 8) | packet[offset + 1]
            jumps += 1
            continue
        if length & 0xC0:
            raise ValueError("Unsupported label type")
        offset += 1
        if length == 0:
            break
        if offset + length > len(packet):
            raise ValueError("Truncated label")
        labels.append(packet[offset : offset + length].decode("ascii"))
        offset += length
    return ".".join(labels), end if end is not None else offset


def answers(packet: bytes, txid: int):
    """Yield (owner name, type, rdata offset, rdata length) for each answer record."""
    if len(packet) < 12:
        raise ValueError("Short packet")
    rid, flags, qd, an = struct.unpack("!HHHH", packet[:8])
    if rid != txid:
        raise ValueError("Unexpected transaction id")
    if not flags & 0x8000 or flags & 0x000F:
        raise ValueError("Not a successful response")
    offset = 12
    for _ in range(qd):
        _, offset = read_name(packet, offset)
        offset += 4
    for _ in range(an):
        owner, offset = read_name(packet, offset)
        if offset + 10 > len(packet):
            raise ValueError("Truncated record")
        kind, _, _, size = struct.unpack("!HHIH", packet[offset : offset + 10])
        offset += 10
        if offset + size > len(packet):
            raise ValueError("Truncated record data")
        yield owner, kind, offset, size
        offset += size


def parse_ptr(packet: bytes, txid: int, ip: str) -> str:
    # The answer must be about the address we asked for, not merely share an id.
    wanted = reverse_name(ip)
    for owner, kind, offset, _ in answers(packet, txid):
        if kind == PTR and owner.lower() == wanted:
            return read_name(packet, offset)[0]
    return ""


def parse_nbstat(packet: bytes, txid: int) -> str:
    for _, kind, offset, size in answers(packet, txid):
        if kind != NBSTAT or size < 1:
            continue
        count = packet[offset]
        for index in range(count):
            start = offset + 1 + index * 18
            if start + 18 > offset + size:
                break
            entry = packet[start : start + 18]
            suffix, flags = entry[15], struct.unpack("!H", entry[16:18])[0]
            # Suffix 0x00 unique (not group) is the workstation name.
            if suffix == 0 and not flags & 0x8000:
                return entry[:15].decode("ascii", "replace").strip(" \x00")
    return ""


def clean(name: str, source: str) -> str:
    name = name.strip().rstrip(".")
    if len(name) > 253 or not NAME.fullmatch(name) or name.lower() in IGNORED:
        return ""
    if name.lower().endswith(".in-addr.arpa"):
        return ""
    # DNS and mDNS are case-insensitive; NetBIOS names are conventionally upper case.
    return name.upper() if source == "netbios" else name.lower()


def system_resolver() -> str:
    try:
        for line in Path("/etc/resolv.conf").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "nameserver":
                address = ipaddress.ip_address(parts[1])
                if address.version == 4:
                    return str(address)
    except (OSError, ValueError):
        pass
    return ""


def query(source, txid, ip, resolver):
    """The packet and destination for one lookup."""
    if source == "dns":
        return ptr_query(txid, ip, True), (resolver, PORTS["dns"])
    if source == "mdns":
        return ptr_query(txid, ip, False), (ip, PORTS["mdns"])
    return nbstat_query(txid), (ip, PORTS["netbios"])


def match_answer(source, packet, sender, resolver, ids, by_id, pending):
    """Return (ip, raw name) for an answer to a query we are still waiting on, else None."""
    try:
        if source == "dns":
            if sender != resolver or len(packet) < 2:
                return None
            host = by_id.get(("dns", struct.unpack("!H", packet[:2])[0]))
        else:
            host = sender
        if host is None or (source, host) not in pending:
            return None
        txid = ids[(source, host)]
        if source == "netbios":
            return host, parse_nbstat(packet, txid)
        return host, parse_ptr(packet, txid, host)
    except (ValueError, UnicodeDecodeError, struct.error):
        return None


def lookup(
    ips: list[str],
    *,
    sources=SOURCES,
    resolver: str = "",
    timeout: float = 1.5,
    attempts: int = 2,
) -> dict[str, dict[str, str]]:
    """Return {ip: {source: name}} for every host that answered in time."""
    ips = [str(ipaddress.IPv4Address(ip)) for ip in ips]
    if "dns" in sources and not resolver:
        resolver = system_resolver()
    sources = [s for s in SOURCES if s in sources and (s != "dns" or resolver)]
    if not sources or not ips:
        return {}
    found: dict[str, dict[str, str]] = {}
    plans: list[tuple[str, socket.socket]] = []
    try:
        for source in sources:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            plans.append((source, sock))
        # A distinct transaction id per (source, ip): DNS answers all come from the resolver.
        keys = [(source, ip) for source in sources for ip in ips]
        ids = dict(zip(keys, secrets.SystemRandom().sample(range(0x10000), len(keys)), strict=True))
        by_id = {(source, txid): ip for (source, ip), txid in ids.items() if source == "dns"}
        pending = set(keys)
        for _ in range(attempts):
            for source, sock in plans:
                for ip in ips:
                    if (source, ip) in pending:
                        try:
                            sock.sendto(*query(source, ids[(source, ip)], ip, resolver))
                        except OSError:
                            pending.discard((source, ip))
            deadline = time.monotonic() + timeout
            while pending and (left := deadline - time.monotonic()) > 0:
                ready, _, _ = select.select([sock for _, sock in plans], [], [], left)
                for source, sock in plans:
                    if sock not in ready:
                        continue
                    try:
                        packet, (sender, _) = sock.recvfrom(MAX_PACKET)
                    except OSError:
                        continue
                    match = match_answer(source, packet, sender, resolver, ids, by_id, pending)
                    if match is None:
                        continue
                    host, raw = match
                    pending.discard((source, host))
                    if name := clean(raw, source):
                        found.setdefault(host, {})[source] = name
            if not pending:
                break
        return found
    finally:
        for _, sock in plans:
            sock.close()
