"""Bounded TCP transport and normalized output for the CCW dcag quote feed.

Packet framing and the page request are protocol-specific. Never evaluate the
downloaded python_example or allow its connection block to select a new peer.
"""
from __future__ import annotations

import ipaddress
import math
import re
import socket
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from .board import FIELDS, MAX_PAGES, SIZE, TCP_EXTRA, number
from .ccw import CCWError

MAX_FRAME = 2 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024


@dataclass(frozen=True)
class Peer:
    host: str
    port: int


def _timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CCWError("tcp_deadline")
    return min(remaining, 8.0)


class Stream:
    """Exact-size reads support fragmented headers and multiple frames per segment."""

    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.left = MAX_TOTAL

    def send(self, packet: bytes):
        if not isinstance(packet, bytes) or not 0 < len(packet) <= MAX_FRAME:
            raise CCWError("tcp_request_size")
        self.sock.settimeout(_timeout(self.deadline))
        self.sock.sendall(packet)

    def read(self, size: int) -> bytes:
        if type(size) is not int or not 0 <= size <= min(self.left, MAX_FRAME):
            raise CCWError("tcp_frame_size")
        self.left -= size
        data = bytearray()
        while len(data) < size:
            self.sock.settimeout(_timeout(self.deadline))
            block = self.sock.recv(min(65536, size - len(data)))
            if not block:
                raise CCWError("tcp_short_frame")
            data.extend(block)
        return bytes(data)


@contextmanager
def connect(peer: Peer, *, pinned: Peer, deadline: float):
    """Resolve a locally authorized endpoint once and connect to its checked address."""
    if (peer != pinned or not isinstance(peer.host, str)
            or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", peer.host)
            or type(peer.port) is not int or not 1 <= peer.port <= 65535):
        raise CCWError("tcp_peer_mismatch")
    try:
        addresses = socket.getaddrinfo(peer.host, peer.port, type=socket.SOCK_STREAM)
        if not addresses:
            raise CCWError("tcp_no_address")
        for *_, addr in addresses:
            ip = ipaddress.ip_address(addr[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise CCWError("tcp_unsafe_peer")
        family, kind, proto, _, address = addresses[0]
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(_timeout(deadline))
            sock.connect(address)
            yield Stream(sock, deadline)
    except TimeoutError:
        raise CCWError("tcp_timeout") from None
    except OSError:
        raise CCWError("tcp_connection_failed") from None


def normalized(row: Mapping, timestamp=None):
    """Map the documented decimal prices, percentages and yuan into the board schema."""
    raw = str(row.get("code", "")).strip().upper()
    match = re.fullmatch(r"(SH|SZ|BJ)?([0-9]{6})(?:\.(SH|SZ|BJ))?", raw)
    if not match:
        raise CCWError("tcp_bad_code")
    prefix, code, suffix = match.groups()
    if prefix and suffix and prefix != suffix:
        raise CCWError("tcp_bad_code")
    market = int((prefix or suffix) == "SH" if prefix or suffix else code.startswith("6"))
    stamp = number(row.get("timestamp"))
    if stamp is None:
        stamp = number(timestamp)
    # Missing exchange times remain missing. Local receipt time is never a substitute.
    return {"f12": code, "f13": market, "f14": str(row.get("name") or ""),
            "f124": stamp, **{key: number(row.get(key)) for key in TCP_EXTRA},
            **{target: number(row.get(key)) for key, target in FIELDS.items()}}


@dataclass(frozen=True)
class QuotePage:
    total: int
    rows: list[dict]
    timestamp: int | None = None


def batches(fetch: Callable[[int, int], QuotePage], *, progress: dict,
            deadline: float) -> Iterator[list[dict]]:
    """Require stable totals and a complete, duplicate-free scan before publication."""
    total = None
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        _timeout(deadline)
        progress.update(page=page, attempt=1)
        part = fetch(page, SIZE)
        _timeout(deadline)
        if type(part.total) is not int or not 0 < part.total <= SIZE * MAX_PAGES:
            raise CCWError("bad_total")
        if total is None:
            total = part.total
            progress["source_total"] = total
        if part.total != total:
            raise CCWError("total_changed")
        if not isinstance(part.rows, list) or len(part.rows) != min(SIZE, total - len(seen)):
            raise CCWError("partial_page")
        result = []
        for raw in part.rows:
            if not isinstance(raw, Mapping):
                raise CCWError("tcp_bad_row")
            row = normalized(raw, part.timestamp)
            if row["f12"] in seen:
                raise CCWError("duplicate_code")
            seen.add(row["f12"])
            result.append(row)
        yield result
        if page == math.ceil(total / SIZE):
            return
    raise CCWError("bad_total")
