# Copyright (c) 2026 The MemScheduler authors
#
# upstream: an AXI4 manager for one MemScheduler upstream port, with exact
# control over timing, for the cases cocotbext-axi's AxiMaster cannot make:
# write data K cycles before or after its address, address and data in the
# same cycle, gaps between data beats, RREADY and BREADY patterns (held low for
# K cycles, random), and, as a deliberate violation, a wrong WLAST.
# Transactions are issued in submission order per channel. Responses are
# matched by ID in request order, as AXI requires; a response that matches
# nothing raises ManagerError. Pure Python, one clock cycle at a time;
# verif/tb/agents/upstream.py connects it to a simulated port.

from __future__ import annotations

import random
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field

from verif.tb.models.downstream import INCR, OKAY

# Signals the manager drives, and their values while in reset.
DRIVEN = (
    "awid", "awaddr", "awlen", "awsize", "awburst", "awlock", "awcache", "awprot", "awqos",
    "awvalid", "wdata", "wstrb", "wlast", "wvalid", "bready",
    "arid", "araddr", "arlen", "arsize", "arburst", "arlock", "arcache", "arprot", "arqos",
    "arvalid", "rready",
)  # fmt: skip
HANDSHAKE_OUTPUTS = ("awvalid", "wvalid", "arvalid", "bready", "rready")

Ready = Callable[[int], bool]  # READY in a given cycle


def always(_cycle: int) -> bool:
    return True


def random_ready(probability: float, seed: int) -> Ready:
    """READY high with `probability` in each cycle, independently."""
    rng = random.Random(seed)
    return lambda _cycle: rng.random() < probability


def held_low(start: int, cycles: int, otherwise: Ready = always) -> Ready:
    """READY low from cycle `start` for `cycles` cycles; `otherwise` elsewhere."""
    return lambda cycle: not start <= cycle < start + cycles and otherwise(cycle)


class ManagerError(AssertionError):
    """The port answered something this manager never asked for."""


@dataclass(eq=False)  # identity: two equal bursts are still two transactions
class Transaction:
    """One read or write burst, with its timing, and its results once done."""

    write: bool
    id: int
    addr: int
    size: int
    len: int = 0  # AxLEN: beats − 1
    burst: int = INCR
    lock: int = 0
    cache: int = 0
    prot: int = 0
    qos: int = 0
    data: list[tuple[int, int]] = field(default_factory=list)  # writes: (WDATA, WSTRB) per beat
    addr_delay: int = 0  # cycles the address waits once it is next on its channel
    w_delay: int = 0  # cycles the first data beat waits once the burst is next on W
    wlast: tuple[int, ...] | None = None  # WLAST per beat, to inject a fault; None: correct

    # Results, filled in as the transaction proceeds.
    accepted: int | None = None  # cycle of the address handshake
    w_first: int | None = None  # writes: cycle of the first W handshake
    w_last: int | None = None  # writes: cycle of the last W handshake
    finished: int | None = None  # cycle of RLAST or B
    rdata: list[int] = field(default_factory=list)
    rresp: list[int] = field(default_factory=list)
    bresp: int | None = None
    on_done: Callable[[Transaction], None] | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.len <= 255:
            raise ValueError(f"AxLEN {self.len} is outside 0..255")
        if self.write and len(self.data) != self.len + 1:
            raise ValueError(f"{len(self.data)} data beats for AWLEN {self.len}")
        if not self.write and self.data:
            raise ValueError("a read carries no data")
        if self.wlast is not None and len(self.wlast) != self.len + 1:
            raise ValueError("wlast needs one value per beat")

    @property
    def ok(self) -> bool:
        """Completed with OKAY on every beat."""
        if self.write:
            return self.bresp == OKAY
        return self.finished is not None and all(resp == OKAY for resp in self.rresp)

    def wlast_of(self, beat: int) -> int:
        return self.wlast[beat] if self.wlast is not None else int(beat == self.len)


class _Channel:
    """Issue state of one address or data channel."""

    def __init__(self) -> None:
        self.queue: deque[Transaction] = deque()
        self.armed: int | None = None  # cycle the head became next
        self.presenting = False


class Upstream:
    """The manager's behaviour, one cycle at a time: `outputs()` returns the
    values to drive, `sample()` takes the cycle's handshakes once the port has
    settled. `reset()` abandons every transaction in flight."""

    def __init__(
        self,
        data_width: int,
        seed: int,
        rready: Ready = always,
        bready: Ready = always,
        w_gap: float = 0.0,
    ) -> None:
        self.data_width = data_width
        self.rready = rready
        self.bready = bready
        self.w_gap = w_gap  # probability of an idle cycle before each later W beat
        self._rng = random.Random(seed)
        self.reset()

    def reset(self) -> None:
        self.cycle = 0
        self._ar = _Channel()
        self._aw = _Channel()
        self._w = _Channel()
        self._beat = 0  # next beat of the W head
        self._reads: defaultdict[int, deque[Transaction]] = defaultdict(deque)
        self._writes: defaultdict[int, deque[Transaction]] = defaultdict(deque)
        self._ready = {"rready": 0, "bready": 0}
        self.in_flight = 0
        # Cycles a VALID waited for READY, per channel.
        self.stalls = {"ar": 0, "aw": 0, "w": 0}

    def submit(self, txn: Transaction) -> None:
        if txn.write:
            if any(
                data >> self.data_width or strobe >> (self.data_width // 8)
                for data, strobe in txn.data
            ):
                raise ValueError("WDATA or WSTRB wider than the bus")
            self._aw.queue.append(txn)
            self._w.queue.append(txn)
        else:
            self._ar.queue.append(txn)
        self.in_flight += 1

    @property
    def idle(self) -> bool:
        return self.in_flight == 0

    # ----- One cycle

    def outputs(self) -> dict[str, int]:
        self.cycle += 1
        out: dict[str, int] = {}
        for prefix, channel in (("ar", self._ar), ("aw", self._aw)):
            if self._may_present(channel, lambda txn: txn.addr_delay):
                txn = channel.queue[0]
                out.update(
                    {
                        f"{prefix}{name}": getattr(txn, name)
                        for name in (
                            "id",
                            "addr",
                            "len",
                            "size",
                            "burst",
                            "lock",
                            "cache",
                            "prot",
                            "qos",
                        )
                    }
                )
            out[f"{prefix}valid"] = int(channel.presenting)
        if self._may_present_w():
            txn = self._w.queue[0]
            data, strobe = txn.data[self._beat]
            out.update(wdata=data, wstrb=strobe, wlast=txn.wlast_of(self._beat))
        out["wvalid"] = int(self._w.presenting)
        self._ready = {
            "rready": int(self.rready(self.cycle)),
            "bready": int(self.bready(self.cycle)),
        }
        out.update(self._ready)
        return out

    def _may_present(self, channel: _Channel, delay: Callable[[Transaction], int]) -> bool:
        """Start presenting the channel's head if it is time. True when a new
        payload must be driven."""
        if channel.presenting or not channel.queue:
            return False
        if channel.armed is None:
            channel.armed = self.cycle
        if self.cycle >= channel.armed + delay(channel.queue[0]):
            channel.presenting = True
            return True
        return False

    def _may_present_w(self) -> bool:
        if self._beat == 0:
            return self._may_present(self._w, lambda txn: txn.w_delay)
        if self._w.presenting:
            return False
        if self.w_gap and self._rng.random() < self.w_gap:
            return False
        self._w.presenting = True
        return True

    def sample(self, get: Callable[[str], int]) -> None:
        cycle = self.cycle
        for name, channel in (("ar", self._ar), ("aw", self._aw), ("w", self._w)):
            if channel.presenting and not get(f"{name}ready"):
                self.stalls[name] += 1
        if self._ar.presenting and get("arready"):
            txn = self._issue(self._ar, cycle)
            self._reads[txn.id].append(txn)
        if self._aw.presenting and get("awready"):
            txn = self._issue(self._aw, cycle)
            self._writes[txn.id].append(txn)
        if self._w.presenting and get("wready"):
            self._w.presenting = False
            head = self._w.queue[0]
            if self._beat == 0:
                head.w_first = cycle
            self._beat += 1
            if self._beat == head.len + 1:
                head.w_last = cycle
                self._w.queue.popleft()
                self._w.armed = None
                self._beat = 0
        if self._ready["rready"] and get("rvalid"):
            self._r_beat(get("rid"), get("rdata"), get("rresp"), get("rlast"), cycle)
        if self._ready["bready"] and get("bvalid"):
            self._b(get("bid"), get("bresp"), cycle)

    def _issue(self, channel: _Channel, cycle: int) -> Transaction:
        txn = channel.queue.popleft()
        channel.presenting = False
        channel.armed = None
        txn.accepted = cycle
        return txn

    def _r_beat(self, rid: int, data: int, resp: int, last: int, cycle: int) -> None:
        waiting = self._reads.get(rid)
        if not waiting:
            raise ManagerError(f"cycle {cycle}: R with ID {rid:#x}, but no read with it is open")
        txn = waiting[0]
        txn.rdata.append(data)
        txn.rresp.append(resp)
        final = len(txn.rdata) == txn.len + 1
        if bool(last) != final:
            raise ManagerError(
                f"cycle {cycle}: RLAST {last} on beat {len(txn.rdata) - 1} of "
                f"a {txn.len + 1}-beat read, ID {rid:#x}"
            )
        if final:
            waiting.popleft()
            self._finish(txn, cycle)

    def _b(self, bid: int, resp: int, cycle: int) -> None:
        waiting = self._writes.get(bid)
        if not waiting:
            raise ManagerError(f"cycle {cycle}: B with ID {bid:#x}, but no write with it is open")
        txn = waiting.popleft()
        if txn in self._w.queue:
            raise ManagerError(f"cycle {cycle}: B for write ID {bid:#x} before all its data")
        txn.bresp = resp
        self._finish(txn, cycle)

    def _finish(self, txn: Transaction, cycle: int) -> None:
        txn.finished = cycle
        self.in_flight -= 1
        if txn.on_done is not None:
            txn.on_done(txn)
