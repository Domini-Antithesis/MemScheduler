# Copyright (c) 2026 The MemScheduler authors
#
# server: the performance downstream, a memory controller
# modelled as a server with finite capacity. It accepts addresses while its
# request queue has room, moves at most `service_rate` data beats per cycle
# across R and W together, answers a read no sooner than `base_latency`
# cycles after accepting it, pays `rw_turnaround` idle cycles whenever service
# changes direction (after at most `batch_beats` beats in one direction when
# the other has work), stops for `blackout_length` cycles in every
# `blackout_period` (refresh), and may serve reads to different IDs out of
# order within a window. Data is not stored: performance runs check timing,
# and the regression's downstream model checks data. Everything it does is
# legal AXI4: a VALID, once raised, stays up with its payload until the
# handshake, and READY is never a function of VALID.
# It has the interface of verif/tb/models/downstream.Downstream, so the same
# agent drives it.

from __future__ import annotations

import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

OKAY = 0


@dataclass(frozen=True)
class ServerProfile:
    """The service model's parameters."""

    name: str
    # Addresses accepted and not yet completed, both directions. READY reflects
    # the room at the start of a cycle, so AR and AW accepted together can
    # pass the limit by one.
    queue_depth: int = 16
    service_rate: float = 0.75  # data beats per cycle, R and W together
    base_latency: int = 30  # read: from AR acceptance to the first beat, at least
    write_ack_latency: int = 10  # write: from the last data beat to B
    rw_turnaround: int = 8  # idle cycles when service changes direction
    # Beats served in one direction before turning, if the other has work
    # (a controller's read/write batching); a burst is never split.
    batch_beats: int = 64
    blackout_period: int = 1560  # cycles; refresh-like unavailability
    blackout_length: int = 70  # cycles of each period without service; 0: none
    reorder_window: int = 1  # reads considered when a burst starts; 1: in order

    def __post_init__(self) -> None:
        if self.queue_depth < 1 or self.reorder_window < 1 or self.batch_beats < 1:
            raise ValueError(f"{self.name}: queue_depth, reorder_window, batch_beats must be ≥ 1")
        if not 0 < self.service_rate <= 1:
            raise ValueError(f"{self.name}: service_rate must be in (0, 1]")
        if min(self.base_latency, self.write_ack_latency, self.rw_turnaround) < 0:
            raise ValueError(f"{self.name}: latencies must not be negative")
        if self.blackout_length and not 0 < self.blackout_length < self.blackout_period:
            raise ValueError(f"{self.name}: a blackout must be shorter than its period")


@dataclass
class _Read:
    rid: int
    beats: int
    accepted: int
    sent: int = 0


@dataclass
class _Write:
    bid: int
    beats: int
    received: int = 0


@dataclass
class ServerStats:
    """What the server did, for the report's utilisation figures."""

    cycles: int = 0
    r_beats: int = 0
    w_beats: int = 0
    turnarounds: int = 0
    blackout_cycles: int = 0
    full_cycles: int = 0  # cycles the request queue was full


class Server:
    """One cycle at a time: `outputs()` gives the values to drive at the
    falling edge, `sample(get)` takes the cycle's handshakes once the port has
    settled, and `reset()` forgets everything in flight."""

    def __init__(self, profile: ServerProfile, data_width: int, seed: int = 0) -> None:
        self.profile = profile
        self.data_width = data_width
        self._rng = random.Random(seed)
        self.reset()

    def reset(self) -> None:
        self.stats = ServerStats()
        self._cycle = 0
        self._reads: list[_Read] = []  # accepted, not finished, in acceptance order
        self._writes: deque[_Write] = deque()  # accepted, data not complete
        self._acks: deque[tuple[int, int]] = deque()  # (ready cycle, BID)
        self._open = 0  # requests counted against queue_depth
        self._credit = 0.0
        self._direction = "r"
        self._turn = 0  # idle cycles left in a turnaround
        self._batch = 0  # beats served since the last turn
        self._burst: _Read | None = None  # the read whose beats are being sent
        self._r_valid = False  # an R beat is presented and must stay until taken
        self._b_valid = False
        self._b_id = 0
        self._w_ready = False
        self._w_waiting = False  # WVALID was high in the last cycle
        self._space = True

    # ------------------------------------------------------------------
    # Driving

    def _blackout(self) -> bool:
        p = self.profile
        return p.blackout_length > 0 and self._cycle % p.blackout_period < p.blackout_length

    def _mid_write(self) -> bool:
        return bool(self._writes) and self._writes[0].received > 0

    def _read_ready(self) -> list[_Read]:
        """Reads that could start a burst now: past their latency, and the
        oldest open read of their ID (AXI keeps one ID's responses in order)."""
        due, seen = [], set()
        for read in self._reads:
            if read.rid in seen:
                continue
            seen.add(read.rid)
            if self._cycle >= read.accepted + self.profile.base_latency:
                due.append(read)
            if len(seen) >= self.profile.reorder_window:
                break
        return due

    def outputs(self) -> dict[str, int]:
        p = self.profile
        stalled = self._blackout()
        if stalled:
            self.stats.blackout_cycles += 1
        # Service credit: one beat costs 1. It grows only while below one beat,
        # so no fraction is lost (a saturated server sustains `service_rate`)
        # and an idle server banks less than two beats.
        if self._credit < 1.0:
            self._credit += p.service_rate
        # Direction: serve one side while it has work, up to batch_beats beats
        # if the other side waits; never turn inside a burst.
        want_r = self._burst is not None or bool(self._read_ready())
        # Writes want service when data is waiting at the port: an accepted
        # write whose data is late does not hold the server from reads.
        want_w = bool(self._writes) and self._w_waiting
        if self._turn:
            self._turn -= 1
        else:
            mid_burst = self._r_valid or self._burst is not None or self._mid_write()
            here, there = (want_r, want_w) if self._direction == "r" else (want_w, want_r)
            if not mid_burst and there and (not here or self._batch >= p.batch_beats):
                self._direction = "w" if self._direction == "r" else "r"
                self._turn = p.rw_turnaround
                self._batch = 0
                self.stats.turnarounds += 1
        serving = not stalled and not self._turn and self._credit >= 1.0

        if not self._r_valid and serving and self._direction == "r":
            if self._burst is None:
                due = self._read_ready()
                if due:
                    self._burst = self._rng.choice(due) if len(due) > 1 else due[0]
            self._r_valid = self._burst is not None
        self._w_ready = serving and self._direction == "w" and bool(self._writes)
        if not self._b_valid and self._acks and self._acks[0][0] <= self._cycle:
            self._b_valid = True
            self._b_id = self._acks.popleft()[1]
        self._space = self._open < p.queue_depth
        if not self._space:
            self.stats.full_cycles += 1

        burst = self._burst
        return {
            "arready": int(self._space),
            "awready": int(self._space),
            "wready": int(self._w_ready),
            "rvalid": int(self._r_valid),
            "rid": burst.rid if self._r_valid and burst else 0,
            "rdata": 0,
            "rresp": OKAY,
            "rlast": int(bool(self._r_valid and burst and burst.sent == burst.beats - 1)),
            "bvalid": int(self._b_valid),
            "bid": self._b_id,
            "bresp": OKAY,
        }

    # ------------------------------------------------------------------
    # Handshakes

    def sample(self, get: Callable[[str], int]) -> None:
        cycle = self._cycle
        if self._space and get("arvalid"):
            self._reads.append(_Read(get("arid"), get("arlen") + 1, cycle))
            self._open += 1
        if self._space and get("awvalid"):
            self._writes.append(_Write(get("awid"), get("awlen") + 1))
            self._open += 1
        if self._r_valid and get("rready"):
            burst = self._burst
            assert burst is not None
            burst.sent += 1
            self._credit -= 1.0
            self.stats.r_beats += 1
            self._batch += 1
            self._r_valid = False
            if burst.sent == burst.beats:
                self._reads.remove(burst)
                self._burst = None
                self._open -= 1
        if self._w_ready and get("wvalid"):
            write = self._writes[0]
            write.received += 1
            self._credit -= 1.0
            self.stats.w_beats += 1
            self._batch += 1
            if write.received == write.beats:
                self._writes.popleft()
                self._acks.append((cycle + self.profile.write_ack_latency, write.bid))
        self._w_waiting = bool(get("wvalid"))
        if self._b_valid and get("bready"):
            self._b_valid = False
            self._open -= 1
        self._cycle += 1
        self.stats.cycles += 1
