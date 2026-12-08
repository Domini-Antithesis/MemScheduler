# Copyright (c) 2026 The MemScheduler authors
#
# axi monitor: rebuilds the handshakes of one AXI4 port from its settled
# signal values, one clock cycle at a time, and passes each one to a sink.
# Passive: it never drives anything. Pure Python; verif/tb/monitors/sampler.py
# feeds it from a simulated port.

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

# Request attributes that pass through MemScheduler unchanged.
ATTRIBUTES = ("addr", "len", "size", "burst", "lock", "cache", "prot", "qos")


@dataclass(frozen=True)
class Request:
    """An AR or AW handshake."""

    id: int
    addr: int
    len: int
    size: int
    burst: int
    lock: int
    cache: int
    prot: int
    qos: int
    cycle: int

    def attributes(self) -> tuple[int, ...]:
        return tuple(getattr(self, name) for name in ATTRIBUTES)


@dataclass(frozen=True)
class WBeat:
    data: int
    strb: int
    last: int
    cycle: int


@dataclass(frozen=True)
class RBeat:
    id: int
    data: int
    resp: int
    last: int
    cycle: int


@dataclass(frozen=True)
class BResp:
    id: int
    resp: int
    cycle: int


Handshake = Request | WBeat | RBeat | BResp
# Receives (channel, handshake); channel is "ar", "aw", "w", "r" or "b".
Sink = Callable[[str, Handshake], None]


class PortMonitor:
    """Reports every handshake on one port, in the order of the AXI channels
    within a cycle: AR, AW, W, R, B."""

    def __init__(self, sink: Sink) -> None:
        self._sink = sink

    def sample(self, cycle: int, get: Callable[[str], int]) -> None:
        """Take in one cycle. `get` reads a port signal by its AXI name
        (for example "arvalid")."""
        for channel in ("ar", "aw"):
            if get(f"{channel}valid") and get(f"{channel}ready"):
                self._sink(channel, self._request(channel, cycle, get))
        if get("wvalid") and get("wready"):
            self._sink("w", WBeat(get("wdata"), get("wstrb"), get("wlast"), cycle))
        if get("rvalid") and get("rready"):
            self._sink("r", RBeat(get("rid"), get("rdata"), get("rresp"), get("rlast"), cycle))
        if get("bvalid") and get("bready"):
            self._sink("b", BResp(get("bid"), get("bresp"), cycle))

    @staticmethod
    def _request(channel: str, cycle: int, get: Callable[[str], int]) -> Request:
        fields = {name: get(f"{channel}{name}") for name in ("id", *ATTRIBUTES)}
        return Request(**fields, cycle=cycle)
