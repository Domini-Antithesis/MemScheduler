# Copyright (c) 2026 The MemScheduler authors
#
# downstream: the AXI4 subordinate that stands in for the memory controller
# behind MemScheduler. A sparse byte memory, a minimum response latency,
# random back-pressure on AR, AW and W, random gaps in R and B, and limits on
# outstanding transactions. It accepts write data before its address. A
# profile can also make it answer different IDs out of order, interleave R
# beats of different IDs, hold AWREADY until the write's data has started, and
# answer with SLVERR or DECERR. Everything it does is legal AXI4.
# Pure Python, one clock cycle at a time; verif/tb/agents/downstream.py
# connects it to a simulated port.

from __future__ import annotations

import random
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

FIXED, INCR, WRAP = 0, 1, 2
OKAY, EXOKAY, SLVERR, DECERR = 0, 1, 2, 3
PAGE_BYTES = 4096

SIGNALS = (
    "awid", "awaddr", "awlen", "awsize", "awburst", "awlock", "awvalid", "awready",
    "wdata", "wstrb", "wlast", "wvalid", "wready",
    "bid", "bresp", "bvalid", "bready",
    "arid", "araddr", "arlen", "arsize", "arburst", "arlock", "arvalid", "arready",
    "rid", "rdata", "rresp", "rlast", "rvalid", "rready",
)  # fmt: skip


def beat_addresses(address: int, beats: int, size: int, burst: int) -> list[int]:
    """The address of each beat of an AXI4 burst of `beats` transfers
    (AxLEN + 1) of 2**size bytes each. Whether the burst is legal is the
    protocol checker's concern, not this function's."""
    nbytes = 1 << size
    if burst == FIXED:
        return [address] * beats
    if burst == INCR:
        aligned = address - address % nbytes
        return [address] + [aligned + i * nbytes for i in range(1, beats)]
    if burst == WRAP:
        span = nbytes * beats
        lower = address - address % span
        return [lower + (address - lower + i * nbytes) % span for i in range(beats)]
    raise ValueError(f"reserved burst type {burst}")


class SparseMemory:
    """Byte-addressed memory that stores only the pages written to.
    Bytes never written read as zero."""

    def __init__(self) -> None:
        self._pages: dict[int, bytearray] = {}

    def read(self, address: int, length: int) -> bytes:
        out = bytearray()
        while length:
            page, offset = divmod(address, PAGE_BYTES)
            count = min(length, PAGE_BYTES - offset)
            stored = self._pages.get(page)
            out += stored[offset : offset + count] if stored else bytes(count)
            address += count
            length -= count
        return bytes(out)

    def write(self, address: int, data: bytes, strobe: int | None = None) -> None:
        """Write `data` at `address`. With `strobe`, byte i is written only if
        bit i of `strobe` is set."""
        for index, byte in enumerate(data):
            if strobe is None or (strobe >> index) & 1:
                page, offset = divmod(address + index, PAGE_BYTES)
                self._pages.setdefault(page, bytearray(PAGE_BYTES))[offset] = byte


@dataclass(frozen=True)
class Profile:
    """How the downstream behaves. Probabilities apply independently in each
    cycle; latencies are in clock cycles."""

    name: str
    read_latency: int = 1  # from the AR handshake to the first R beat, at least
    write_latency: int = 1  # from the later of AW and WLAST to B, at least
    ar_ready: float = 1.0  # probability that ARREADY is high, capacity permitting
    aw_ready: float = 1.0
    w_ready: float = 1.0
    r_valid: float = 1.0  # probability that an R beat that is due is presented
    b_valid: float = 1.0
    max_reads: int = 16  # reads accepted and not yet answered; then ARREADY is low
    max_writes: int = 16  # likewise writes, and also data bursts waiting for an address
    # Each transaction adds a random 0..jitter cycles to its latency, as memory
    # banks do, so that responses also overtake each other when few are open.
    jitter: int = 0
    # Responses to different IDs leave in random order; those to one ID stay
    # in request order (AXI A5.3).
    reorder: bool = False
    # R beats of different IDs interleave (AXI A5.3.1). Implies reorder.
    interleave: bool = False
    # AWREADY stays low until data for the next write has been accepted
    # (AXI A3.3.1: a subordinate may wait for WVALID before asserting AWREADY).
    aw_after_w: bool = False
    # Probability that a transaction is answered SLVERR or DECERR. A write
    # answered with an error does not change the memory.
    error_rate: float = 0.0
    # An exclusive monitor that always succeeds: exclusive accesses that are
    # not answered with an error are answered EXOKAY. Without it they are
    # answered OKAY, as by a subordinate without exclusive support (A7.2.5).
    exclusive: bool = False

    def __post_init__(self) -> None:
        if self.jitter < 0:
            raise ValueError(f"profile {self.name}: jitter must not be negative")
        if min(self.read_latency, self.write_latency, self.max_reads, self.max_writes) < 1:
            raise ValueError(f"profile {self.name}: latencies and limits must be at least 1")
        for chance in (self.ar_ready, self.aw_ready, self.w_ready, self.r_valid, self.b_valid):
            if not 0 < chance <= 1:
                raise ValueError(f"profile {self.name}: probabilities must be in (0, 1]")
        if not 0 <= self.error_rate <= 1:
            raise ValueError(f"profile {self.name}: error_rate must be in [0, 1]")


IDEAL = Profile("ideal")
STALLS = Profile("stalls", ar_ready=0.5, aw_ready=0.5, w_ready=0.5, r_valid=0.5, b_valid=0.5)
SLOW = Profile(
    "slow",
    read_latency=30,
    write_latency=20,
    ar_ready=0.8,
    aw_ready=0.8,
    w_ready=0.8,
    r_valid=0.8,
    b_valid=0.8,
    max_reads=4,
    max_writes=4,
)
CORE_PROFILES = {profile.name: profile for profile in (IDEAL, STALLS, SLOW)}

# The advanced behaviours, each with random latency spread so that the order of
# completion really changes.
REORDER = Profile(
    "reorder", read_latency=4, write_latency=4, r_valid=0.7, b_valid=0.7, jitter=8, reorder=True
)
INTERLEAVE = Profile(
    "interleave",
    read_latency=4,
    write_latency=4,
    r_valid=0.7,
    b_valid=0.7,
    jitter=8,
    interleave=True,
)
AW_AFTER_W = Profile("aw_after_w", aw_ready=0.7, w_ready=0.7, aw_after_w=True)
ERRORS = Profile("errors", error_rate=0.3, reorder=True)
ADVERSARIAL = Profile(
    "adversarial",
    read_latency=2,
    write_latency=2,
    jitter=4,
    ar_ready=0.5,
    aw_ready=0.5,
    w_ready=0.5,
    r_valid=0.5,
    b_valid=0.5,
    max_reads=8,
    max_writes=8,
    interleave=True,
    aw_after_w=True,
)
ADVANCED_PROFILES = {p.name: p for p in (REORDER, INTERLEAVE, AW_AFTER_W, ERRORS, ADVERSARIAL)}
PROFILES = {**CORE_PROFILES, **ADVANCED_PROFILES}


@dataclass
class Stats:
    """What the model observed, for self-tests and performance reports."""

    read_latencies: list[int] = field(default_factory=list)  # AR handshake to first R beat
    write_latencies: list[int] = field(default_factory=list)  # data complete to first B offer
    stalls: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(("ar", "aw", "w", "r", "b"), 0)
    )  # cycles a request waited on READY, or a due response was withheld
    early_bursts: int = 0  # write bursts whose last beat came before their address
    peak_reads: int = 0
    peak_writes: int = 0
    reordered: int = 0  # responses that overtook an older transaction
    interleaved: int = 0  # R beats of one burst sent while another burst was unfinished
    errors: int = 0  # transactions answered SLVERR or DECERR


@dataclass
class _Read:
    rid: int
    addresses: list[int]
    accepted: int  # cycle of the AR handshake
    latency: int  # cycles from the handshake to the first beat, at least
    resp: int = OKAY
    sent: int = 0


@dataclass
class _Write:
    bid: int
    addresses: list[int]
    latency: int  # cycles from completion to B, at least
    resp: int = OKAY
    complete: int | None = None  # cycle the address and all data were known
    offered: bool = False  # B has been presented at least once


def _oldest_per_id[T: (_Read, _Write)](items: Sequence[T], ident: Callable[[T], int]) -> list[T]:
    """The first item of each ID, in order: those that AXI lets go next."""
    seen: set[int] = set()
    out = []
    for item in items:
        key = ident(item)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


class Downstream:
    """The subordinate's behaviour, one clock cycle at a time. In each cycle
    the caller presents `outputs()` on the port, lets the other side settle,
    then calls `sample()` with a function that reads a port signal by name
    (the names in SIGNALS). `reset()` returns to the state after reset."""

    def __init__(self, profile: Profile, data_width: int, seed: int) -> None:
        if data_width % 8:
            raise ValueError(f"data width {data_width} is not a whole number of bytes")
        self.profile = profile
        self.data_width = data_width
        self.memory = SparseMemory()
        self.stats = Stats()
        self._bus_bytes = data_width // 8
        self._rng = random.Random(seed)
        self.reset()

    def reset(self) -> None:
        """Forget every transaction in flight. The memory and stats are kept."""
        self._cycle = 0
        self._reads: list[_Read] = []  # in AR order
        self._writes: list[_Write] = []  # address accepted; in AW order
        self._awaiting_data: deque[_Write] = deque()  # address accepted, data not complete
        self._early: deque[list[tuple[int, int]]] = deque()  # data complete, no address yet
        self._beats: list[tuple[int, int]] = []  # (WDATA, WSTRB) of the burst in progress
        self._r_out: dict[str, int] | None = None  # the R beat on the port, until taken
        self._r_read: _Read | None = None  # the read that beat belongs to
        self._b_out: dict[str, int] | None = None
        self._b_write: _Write | None = None

    @property
    def idle(self) -> bool:
        """Nothing accepted is still to be answered, injected responses included."""
        return not (self._reads or self._writes or self._early or self._beats)

    def inject_read(self, rid: int, beats: int = 1) -> None:
        """Send a burst of R beats with ID `rid` that answers no request: a
        faulty subordinate, for the error tests (T-ERR-1, T-ERR-2). It is
        queued like a read accepted now, so it follows the profile's order."""
        self._reads.append(_Read(rid, [0] * beats, accepted=self._cycle, latency=0))

    def inject_write_response(self, bid: int) -> None:
        """Send a B with ID `bid` that answers no request (see inject_read)."""
        self._writes.append(_Write(bid, [], latency=0, complete=self._cycle))

    def _chance(self, probability: float) -> bool:
        return probability >= 1 or self._rng.random() < probability

    def _latency(self, base: int) -> int:
        jitter = self.profile.jitter
        return base + (self._rng.randint(0, jitter) if jitter else 0)

    def _response(self, lock: int) -> int:
        rate = self.profile.error_rate
        if rate > 0 and self._rng.random() < rate:
            self.stats.errors += 1
            return self._rng.choice((SLVERR, DECERR))
        return EXOKAY if lock and self.profile.exclusive else OKAY

    def outputs(self) -> dict[str, int]:
        """Start the next cycle and return the values to present in it."""
        self._cycle += 1
        profile = self.profile
        aw_room = len(self._writes) < profile.max_writes
        if profile.aw_after_w:
            # Data for a write without an address: a finished early burst, or
            # one in progress while no accepted address is waiting for data.
            aw_room = aw_room and bool(self._early or (self._beats and not self._awaiting_data))
        out = {
            "arready": int(len(self._reads) < profile.max_reads and self._chance(profile.ar_ready)),
            "awready": int(aw_room and self._chance(profile.aw_ready)),
        }
        # Data for an accepted address is always taken in the end, so the
        # model cannot deadlock. Data that arrives before its address is
        # buffered up to the write limit.
        room = bool(self._awaiting_data) or len(self._early) < profile.max_writes
        out["wready"] = int(room and self._chance(profile.w_ready))

        if self._r_out is None:
            read = self._next_read()
            if read is not None:
                if self._chance(profile.r_valid):
                    self._r_read = read
                    self._r_out = self._r_beat(read)
                else:
                    self.stats.stalls["r"] += 1
        out["rvalid"] = int(self._r_out is not None)
        out.update(self._r_out or {})

        if self._b_out is None:
            write = self._next_write()
            if write is not None:
                if self._chance(profile.b_valid):
                    self._b_write = write
                    self._b_out = {"bid": write.bid, "bresp": write.resp}
                    if write is not self._writes[0]:
                        self.stats.reordered += 1
                    if not write.offered:
                        write.offered = True
                        self.stats.write_latencies.append(self._cycle - (write.complete or 0))
                else:
                    self.stats.stalls["b"] += 1
        out["bvalid"] = int(self._b_out is not None)
        out.update(self._b_out or {})
        return out

    def _next_read(self) -> _Read | None:
        """The read whose beat goes next, or None if no beat is due."""
        if not self._reads:
            return None
        profile = self.profile
        if not (profile.reorder or profile.interleave):
            head = self._reads[0]
            return head if self._due(head) else None
        if not profile.interleave:
            started = next((read for read in self._reads if read.sent), None)
            if started is not None:
                return started  # a burst, once started, finishes first
        candidates = [r for r in _oldest_per_id(self._reads, lambda r: r.rid) if self._due(r)]
        return self._rng.choice(candidates) if candidates else None

    def _next_write(self) -> _Write | None:
        """The write whose B goes next, or None if no B is due."""
        if not self._writes:
            return None
        if not (self.profile.reorder or self.profile.interleave):
            head = self._writes[0]
            return head if self._b_due(head) else None
        oldest = _oldest_per_id(self._writes, lambda w: w.bid)
        candidates = [w for w in oldest if self._b_due(w)]
        return self._rng.choice(candidates) if candidates else None

    def _due(self, read: _Read) -> bool:
        return read.sent > 0 or self._cycle >= read.accepted + read.latency

    def _b_due(self, write: _Write) -> bool:
        return write.complete is not None and (self._cycle >= write.complete + write.latency)

    def _r_beat(self, read: _Read) -> dict[str, int]:
        address = read.addresses[read.sent]
        base = address - address % self._bus_bytes
        if read.sent == 0:
            self.stats.read_latencies.append(self._cycle - read.accepted)
            if read is not self._reads[0]:
                self.stats.reordered += 1
        if any(other.sent and other is not read for other in self._reads):
            self.stats.interleaved += 1
        return {
            "rid": read.rid,
            "rdata": int.from_bytes(self.memory.read(base, self._bus_bytes), "little"),
            "rresp": read.resp,
            "rlast": int(read.sent == len(read.addresses) - 1),
        }

    def sample(self, get: Callable[[str], int]) -> None:
        """Take in the cycle's handshakes from the settled port values."""
        if get("arvalid") and get("arready"):
            addresses = beat_addresses(
                get("araddr"), get("arlen") + 1, get("arsize"), get("arburst")
            )
            read = _Read(
                get("arid"),
                addresses,
                accepted=self._cycle,
                latency=self._latency(self.profile.read_latency),
                resp=self._response(get("arlock")),
            )
            self._reads.append(read)
            self.stats.peak_reads = max(self.stats.peak_reads, len(self._reads))
        elif get("arvalid"):
            self.stats.stalls["ar"] += 1

        if self._r_out is not None and get("rready"):
            read = self._r_read
            assert read is not None
            read.sent += 1
            self._r_out = self._r_read = None
            if read.sent == len(read.addresses):
                self._reads.remove(read)

        # The address first, so that a burst whose address and last beat are
        # accepted in the same cycle does not count as early.
        if get("awvalid") and get("awready"):
            addresses = beat_addresses(
                get("awaddr"), get("awlen") + 1, get("awsize"), get("awburst")
            )
            write = _Write(
                get("awid"),
                addresses,
                latency=self._latency(self.profile.write_latency),
                resp=self._response(get("awlock")),
            )
            self._writes.append(write)
            self.stats.peak_writes = max(self.stats.peak_writes, len(self._writes))
            if self._early:
                self._complete(write, self._early.popleft())
            else:
                self._awaiting_data.append(write)
        elif get("awvalid"):
            self.stats.stalls["aw"] += 1

        # W bursts belong to addresses in address order (AXI4 has no WID).
        if get("wvalid") and get("wready"):
            self._beats.append((get("wdata"), get("wstrb")))
            if get("wlast"):
                burst, self._beats = self._beats, []
                if self._awaiting_data:
                    self._complete(self._awaiting_data.popleft(), burst)
                else:
                    self._early.append(burst)
                    self.stats.early_bursts += 1
        elif get("wvalid"):
            self.stats.stalls["w"] += 1

        if self._b_out is not None and get("bready"):
            assert self._b_write is not None
            self._writes.remove(self._b_write)
            self._b_out = self._b_write = None

    def _complete(self, write: _Write, burst: list[tuple[int, int]]) -> None:
        """The address and all data of `write` are known: update the memory
        (unless the write is answered with an error) and schedule the response."""
        if len(burst) != len(write.addresses):
            raise AssertionError(
                f"write ID {write.bid:#x}: {len(burst)} data beats for "
                f"{len(write.addresses)} addresses"
            )
        if write.resp in (OKAY, EXOKAY):
            for address, (data, strobe) in zip(write.addresses, burst, strict=True):
                base = address - address % self._bus_bytes
                self.memory.write(base, data.to_bytes(self._bus_bytes, "little"), strobe)
        write.complete = self._cycle
