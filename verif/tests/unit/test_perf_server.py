# Copyright (c) 2026 The MemScheduler authors
#
# T-PS-1: self-test of the performance downstream (perf/server.py), driven
# cycle by cycle from Python by a random manager: the service rate, the read
# latency, the queue limit, blackouts, turnarounds and batching, reordering
# across IDs but never within one, and that a raised VALID keeps its payload
# until its handshake (AXI A3.2.1).

from __future__ import annotations

import random
from collections import deque

import pytest

from perf.server import Server, ServerProfile

# Performance infrastructure: its legality is what NFR-10 asks of every model.
pytestmark = pytest.mark.req("NFR-10")


class Port:
    """Random AXI traffic into a Server: reads and writes of random length,
    WVALID and READYs random, every handshake recorded."""

    def __init__(
        self, server: Server, rng: random.Random, reads: float = 0.5, ready: float = 0.7
    ) -> None:
        self.server, self.rng, self.reads, self.ready = server, rng, reads, ready
        self.cycle = 0
        self.ar: tuple[int, int] | None = None  # (id, len) presented
        self.aw: tuple[int, int] | None = None
        self.w_owed: deque[int] = deque()  # beats owed per accepted AW, in order
        self.r_first: dict[int, int] = {}  # read index -> cycle of its first beat
        self.accepted: list[tuple[int, str]] = []  # (cycle, channel)
        self.r_beats: list[int] = []  # cycles of R handshakes
        self.w_beats: list[int] = []
        self.held: dict[str, tuple] | None = None  # R payload while RVALID waits
        self.reads_accepted: list[tuple[int, int]] = []  # (id, beats), in order
        self.reads_done: list[tuple[int, int]] = []  # (id, beats), as RLAST passes
        self._r_count = 0

    def step(self) -> dict[str, int]:
        out = self.server.outputs()
        rng = self.rng
        if self.ar is None and rng.random() < 0.5 * self.reads * 2:
            self.ar = (rng.randrange(4), rng.choice([0, 3, 15]))
        if self.aw is None and rng.random() < 0.5 * (1 - self.reads) * 2:
            self.aw = (rng.randrange(4), rng.choice([0, 3, 15]))
        signals = {
            "arvalid": int(self.ar is not None),
            "arid": self.ar[0] if self.ar else 0,
            "arlen": self.ar[1] if self.ar else 0,
            "awvalid": int(self.aw is not None),
            "awid": self.aw[0] if self.aw else 0,
            "awlen": self.aw[1] if self.aw else 0,
            "wvalid": int(bool(self.w_owed) and rng.random() < 0.9),
            "rready": int(rng.random() < self.ready),
            "bready": int(rng.random() < self.ready),
        }
        # A presented R beat keeps its payload until it is taken.
        if out["rvalid"]:
            payload = (out["rid"], out["rlast"])
            if self.held is not None:
                assert self.held == payload, f"cycle {self.cycle}: R payload changed while valid"
            self.held = payload
        else:
            assert self.held is None, f"cycle {self.cycle}: RVALID fell before its handshake"
        self.server.sample(signals.__getitem__)
        if out["arready"] and self.ar is not None:
            self.accepted.append((self.cycle, "ar"))
            self.reads_accepted.append((self.ar[0], self.ar[1] + 1))
            self.ar = None
        if out["awready"] and self.aw is not None:
            self.accepted.append((self.cycle, "aw"))
            self.w_owed.append(self.aw[1] + 1)
            self.aw = None
        if out["rvalid"] and signals["rready"]:
            self.r_beats.append(self.cycle)
            self.held = None
            self._r_count += 1
            if out["rlast"]:
                self.reads_done.append((out["rid"], self._r_count))
                self._r_count = 0
        if out["wready"] and signals["wvalid"]:
            self.w_beats.append(self.cycle)
            self.w_owed[0] -= 1
            if not self.w_owed[0]:
                self.w_owed.popleft()
        self.cycle += 1
        return out


def run(
    profile: ServerProfile, cycles: int, seed: int, reads: float = 0.5, ready: float = 0.7
) -> Port:
    port = Port(Server(profile, 128, seed), random.Random(seed), reads, ready)
    for _ in range(cycles):
        port.step()
    return port


@pytest.mark.parametrize("seed", range(3))
def test_t_ps_1_service_rate_and_payload_stability(seed: int) -> None:
    profile = ServerProfile("t", service_rate=0.5, blackout_length=0, rw_turnaround=0)
    port = run(profile, 20_000, seed)
    beats = sorted(port.r_beats + port.w_beats)
    assert beats, "no data moved"
    # At most one beat per cycle, and no more than the rate allows over any stretch.
    assert len(beats) == len(set(beats))
    for a, b in zip(beats, beats[1:], strict=False):
        assert b - a >= 2, f"two beats {b - a} cycle(s) apart at rate 0.5"


@pytest.mark.parametrize("rate", [0.75, 0.5, 0.3, 1.0])
def test_t_ps_1_saturated_server_sustains_its_rate(rate: float) -> None:
    # Reads only, every READY high: the server, not the manager, sets the pace.
    # It must sustain its rate (a fractional rate once lost credit and
    # gave 0.5 beat per cycle at 0.75), and never exceed it by more than the
    # credit it can bank.
    profile = ServerProfile("t", service_rate=rate, blackout_length=0, rw_turnaround=0)
    warmup, cycles = 1_000, 20_000
    port = run(profile, warmup + cycles, seed=1, reads=1.0, ready=1.0)
    beats = [c for c in port.r_beats if c >= warmup]
    assert len(beats) >= rate * cycles - 2, f"{len(beats)} beats in {cycles} cycles at {rate}"
    for start in range(warmup, warmup + cycles, 997):
        window = sum(start <= c < start + 100 for c in port.r_beats)
        assert window <= rate * 100 + 2, f"{window} beats in 100 cycles at {rate}"


def test_t_ps_1_read_latency_and_queue_limit() -> None:
    profile = ServerProfile("t", base_latency=40, queue_depth=4, blackout_length=0)
    port = run(profile, 20_000, 7, reads=1.0)
    first_ar = port.accepted[0][0]
    assert port.r_beats[0] >= first_ar + 40
    # Never more than queue_depth + 1 open (AR and AW together may pass by one).
    assert port.server._open <= profile.queue_depth + 1
    assert port.server.stats.full_cycles > 0, "the queue never filled: the test is too light"


def test_t_ps_1_blackout_starts_no_beat() -> None:
    profile = ServerProfile("t", blackout_period=200, blackout_length=50)
    port = run(profile, 20_000, 3)
    starts = [c for c in port.r_beats + port.w_beats if c % 200 < 50]
    # A beat presented just before a blackout may complete in it; no others.
    assert len(starts) <= 20_000 // 200, f"{len(starts)} beats during blackouts"
    assert port.server.stats.blackout_cycles == 20_000 // 200 * 50


def test_t_ps_1_turnaround_and_batching() -> None:
    profile = ServerProfile("t", rw_turnaround=8, batch_beats=16, blackout_length=0,
                            service_rate=1.0, base_latency=4)  # fmt: skip
    port = run(profile, 20_000, 11)
    stats = port.server.stats
    assert stats.turnarounds > 20, "service never alternated"
    # Each turnaround idles the data path for rw_turnaround cycles.
    directions = sorted([(c, "r") for c in port.r_beats] + [(c, "w") for c in port.w_beats])
    for (c0, d0), (c1, d1) in zip(directions, directions[1:], strict=False):
        if d0 != d1:
            assert c1 - c0 > 8, f"cycle {c1}: direction changed after {c1 - c0} cycles"


@pytest.mark.parametrize("window", [1, 4])
def test_t_ps_1_reorder_across_ids_only(window: int) -> None:
    profile = ServerProfile("t", reorder_window=window, base_latency=8, blackout_length=0)
    port = run(profile, 20_000, 5, reads=1.0)
    done, accepted = port.reads_done, port.reads_accepted
    assert len(done) > 100
    # Within one ID, bursts complete in the order accepted, whole and unmixed.
    for rid in range(4):
        mine = [b for i, b in done if i == rid]
        assert mine == [b for i, b in accepted if i == rid][: len(mine)], f"ID {rid} out of order"
    in_order = done == accepted[: len(done)]
    assert in_order == (window == 1), f"window {window}: in order {in_order}"
