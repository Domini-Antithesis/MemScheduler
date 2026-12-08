# Copyright (c) 2026 The MemScheduler authors
#
# T-PERF-LAT and T-PERF-TP, against a downstream that is
# always ready and answers after one cycle.
#   T-PERF-LAT  One transaction at a time: an eligible request reaches
#               downstream AxVALID within 2 cycles of becoming eligible
#               (NFR-1): its address handshake, or with write-data gating (on
#               at reset) the later of that and its last data beat. Run with
#               gating on, then off. A downstream R or B handshake reaches
#               upstream VALID within 2 cycles (NFR-4). W is reported.
#   T-PERF-TP   Every manager saturates one kind of traffic at a time. Where
#               the outstanding limits cover the round trip, the downstream
#               port sees one address per cycle per direction (NFR-2) and one
#               data beat per cycle on W and R across bursts of different
#               managers (NFR-3). In every configuration, no burst has an idle
#               cycle between two of its beats.
# Requirements: NFR-1, NFR-2, NFR-3, NFR-4

from __future__ import annotations

import random
from collections import defaultdict
from typing import Any

import cocotb
import pytest

from verif.tb import top
from verif.tb.models.downstream import INCR, Profile
from verif.tb.monitors.axi import Handshake, PortMonitor, RBeat, WBeat
from verif.tb.top import TopBench
from verif.tb.traffic import make_read, make_write

MODULE = "verif.tests.top.test_performance"
FAST = Profile("fast", max_reads=256, max_writes=256)  # never the bottleneck
ROUND_TRIP = 8  # cycles a single-beat read or write is outstanding, at most, uncontended


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def perf_lat_uncontended(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=FAST, own_managers=True)
    await bench.start()
    size = bench.bus_bytes.bit_length() - 1
    for gating in (True, False):
        if not gating:
            for i in range(bench.n):
                await bench.csr.update("mgr_ctrl", i, wgate_en=0)
        for latencies in bench.scoreboard.latencies.values():
            latencies.clear()
        for i in range(bench.n):
            agent = bench.agents[i]
            for k, length in enumerate((0, 1, 3, 15)):
                address = bench.region(i) + k * 0x1000
                write = make_write(rng, 0, address, length, size, INCR, bench.bus_bytes)
                await agent.transact(write)
                await agent.transact(make_read(0, address, length, size, INCR))
        await bench.drain()
        latency = bench.scoreboard.latencies
        report = {path: (min(values), max(values)) for path, values in latency.items()}
        cocotb.log.info(
            "write-data gating %s: latency in cycles (min, max): %s",
            "on" if gating else "off",
            report,
        )
        # Without gating an AW is eligible from its handshake.
        paths = ("ar", "aw_eligible") if gating else ("ar", "aw", "aw_eligible")
        for path in paths:
            worst = max(latency[path])
            assert worst <= 2, f"NFR-1: {path.upper()} took {worst} cycles (gating {gating})"
        for path in ("r", "b"):
            worst = max(latency[path])
            assert worst <= 2, f"NFR-4: {path.upper()} took {worst} cycles (gating {gating})"


def steady_rate(cycles: list[int]) -> float:
    """Handshakes per cycle over the middle 80 % of `cycles`."""
    cut = len(cycles) // 10
    middle = cycles[cut : len(cycles) - cut]
    return (len(middle) - 1) / (middle[-1] - middle[0])


def gaps_inside_bursts(beats: list[tuple[int, int]]) -> int:
    """Idle cycles between two beats of the same burst; beats are (cycle,
    last) in order. On the downstream port a burst never interleaves (W), or
    is not interleaved by this downstream (R)."""
    return sum(
        cycle - previous - 1
        for (previous, last), (cycle, _) in zip(beats, beats[1:], strict=False)
        if not last
    )


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def perf_tp_saturated(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=FAST, own_managers=True)
    seen: defaultdict[str, list[Handshake]] = defaultdict(list)
    bench.sampler.add(dut, "m_axi", PortMonitor(lambda ch, item: seen[ch].append(item)))
    await bench.start()
    cfg = bench.cfg
    size = bench.bus_bytes.bit_length() - 1
    unlimited = min(cfg["MAX_RD_OUTSTANDING"], cfg["MAX_WR_OUTSTANDING"]) * bench.n >= ROUND_TRIP

    async def phase(write: bool, length: int, per_manager: int) -> dict[str, list[Handshake]]:
        seen.clear()
        for i, model in enumerate(bench.managers):
            for k in range(per_manager):
                address = bench.region(i) + (k % 64) * 0x1000
                if write:
                    model.submit(
                        make_write(rng, k % 2, address, length, size, INCR, bench.bus_bytes)
                    )
                else:
                    model.submit(make_read(k % 2, address, length, size, INCR))
        await bench.drain()
        return dict(seen)

    rates: dict[str, float] = {}
    single_reads = await phase(False, 0, 150)
    rates["AR"] = steady_rate([h.cycle for h in single_reads["ar"]])
    single_writes = await phase(True, 0, 150)
    rates["AW"] = steady_rate([h.cycle for h in single_writes["aw"]])
    long_reads = await phase(False, 15, 25)
    r_beats = [(b.cycle, b.last) for b in long_reads["r"] if isinstance(b, RBeat)]
    rates["R"] = steady_rate([cycle for cycle, _ in r_beats])
    long_writes = await phase(True, 15, 25)
    w_beats = [(b.cycle, b.last) for b in long_writes["w"] if isinstance(b, WBeat)]
    rates["W"] = steady_rate([cycle for cycle, _ in w_beats])
    cocotb.log.info("saturated rates per cycle: %s (limits cover the round trip: %s)",
                    rates, unlimited)  # fmt: skip

    assert gaps_inside_bursts(r_beats) == 0, "NFR-3: idle cycles inside R bursts"
    assert gaps_inside_bursts(w_beats) == 0, "NFR-3: idle cycles inside W bursts"
    if unlimited:
        assert rates["AR"] == rates["AW"] == 1.0, f"NFR-2: commit rate below 1: {rates}"
        assert rates["R"] == rates["W"] == 1.0, f"NFR-3: beat rate below 1: {rates}"


@pytest.mark.req("NFR-1", "NFR-4")
@pytest.mark.parametrize("config", top.configs())
def test_t_perf_lat_uncontended(config: str) -> None:
    top.run(MODULE, "perf_lat_uncontended", config)


@pytest.mark.req("NFR-2", "NFR-3")
@pytest.mark.parametrize("config", top.configs())
def test_t_perf_tp_saturated(config: str) -> None:
    top.run(MODULE, "perf_tp_saturated", config)
