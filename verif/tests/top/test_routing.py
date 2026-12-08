# Copyright (c) 2026 The MemScheduler authors
#
# T-RT-1 to T-RT-4: requests and responses reach the right place unchanged.
# The scoreboard checks mapping, ID prefix, W ownership,
# response routing and per-ID order on every transaction; the tests check the
# data end to end and that each scenario really happened.
#   T-RT-1  All managers read and write at once (cocotbext-axi AxiMaster).
#   T-RT-2  Every manager uses the same upstream ID: first 0, then all ones.
#   T-RT-3  The downstream reorders responses across IDs and interleaves R
#           beats across IDs.
#   T-RT-4  Every burst type, the length classes 1, 2, 16 and 256 beats where
#           the type allows them, narrow and full sizes, and exclusive access.
# Requirements: FR-2, FR-3, FR-4, FR-8

from __future__ import annotations

import random
from dataclasses import replace
from typing import Any

import cocotb
import pytest

from verif.tb import top
from verif.tb.models.downstream import (
    EXOKAY,
    FIXED,
    IDEAL,
    INCR,
    INTERLEAVE,
    OKAY,
    REORDER,
    WRAP,
    Profile,
)
from verif.tb.models.upstream import Transaction
from verif.tb.top import TopBench
from verif.tb.traffic import ReferenceMemory, make_read, make_write
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_routing"


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def rt_1_all_managers_at_once(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng)
    await bench.start()

    async def worker(i: int, slot: int) -> None:
        master = bench.masters[i]
        for _ in range(6):
            address = bench.region(i) + slot * 0x1000 + rng.randrange(0, 0x800)
            data = rng.randbytes(rng.choice((1, 4, 16, 64, 200, 512)))
            await master.write(address, data)
            readback = await master.read(address, len(data))
            assert readback.data == data, f"manager {i} read back different data"

    tasks = [cocotb.start_soon(worker(i, s)) for i in range(bench.n) for s in range(4)]
    for task in tasks:
        await task
    await bench.drain()
    counts = bench.scoreboard.counts
    assert all(c.reads >= 24 and c.writes >= 24 for c in counts), counts


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def rt_2_same_id_everywhere(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=REORDER, own_managers=True)
    await bench.start()
    all_ones = (1 << bench.s_id_width) - 1
    workload = Workload(bench, rng, Mix())
    for ident in (0, all_ones):  # one reference memory across both phases
        workload.mix = Mix(ids=(ident,), max_len=7)
        checked = workload.reads_checked
        await workload.run(per_manager=40)
        await bench.drain()
        assert workload.reads_checked - checked > 10 * bench.n


@cocotb.test(timeout_time=3, timeout_unit="ms")
@cocotb.parametrize(profile=[REORDER, INTERLEAVE])
async def rt_3_reorder_and_interleave(dut: Any, profile: Profile) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=profile, own_managers=True)
    await bench.start()
    workload = Workload(bench, rng, Mix(reads=0.6, ids=(0, 1, 2, 3), max_len=7))
    await workload.run(per_manager=100)
    await bench.drain()
    # Evidence that the scenario happened. With one transaction open per
    # manager and direction (CFG-MIN), few responses can overtake each other.
    stats = bench.downstream.stats
    assert stats.reordered >= 5, f"{profile.name}: too little reordering: {stats.reordered}"
    if profile.interleave:
        assert stats.interleaved >= 5, f"too little interleaving: {stats.interleaved}"
    assert workload.reads_checked > 20


def burst_cases(bus_bytes: int) -> list[tuple[str, int, int, int, int]]:
    """(name, AxLEN, AxSIZE, AxBURST, lock) for every class T-RT-4 covers."""
    full = bus_bytes.bit_length() - 1
    sizes = sorted({0, min(2, full), full})  # narrow and full
    cases = []
    for size in sizes:
        for beats in (1, 2, 16, 256):
            if beats * (1 << size) <= 4096:
                cases.append((f"INCR {beats}x{1 << size}B", beats - 1, size, INCR, 0))
        for beats in (1, 2, 16):
            cases.append((f"FIXED {beats}x{1 << size}B", beats - 1, size, FIXED, 0))
        for beats in (2, 4, 8, 16):
            cases.append((f"WRAP {beats}x{1 << size}B", beats - 1, size, WRAP, 0))
    # Exclusive: a power-of-two total of at most 128 bytes and 16 beats.
    for size in sizes:
        for beats in (1, 2, 4, 8, 16):
            if beats * (1 << size) <= 128:
                cases.append((f"exclusive INCR {beats}x{1 << size}B", beats - 1, size, INCR, 1))
    return cases


@cocotb.test(timeout_time=3, timeout_unit="ms")
async def rt_4_every_burst_class(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    # A subordinate with an exclusive monitor: exclusive accesses are answered
    # EXOKAY, which must reach the manager unchanged.
    bench = TopBench(
        dut, rng, profile=replace(IDEAL, name="exclusive", exclusive=True), own_managers=True
    )
    await bench.start()
    bus = bench.bus_bytes
    reference = ReferenceMemory(bus)
    cases = burst_cases(bus)
    ids = 1 << bench.s_id_width

    async def manager(i: int) -> None:
        agent = bench.agents[i]
        for k, (name, length, size, burst, lock) in enumerate(cases[i :: bench.n]):
            total = (length + 1) << size
            # Exclusive accesses are aligned to their total size (AXI A7.2.4);
            # WRAP bursts start mid-way to exercise the wrap.
            offset = 0 if lock else (rng.randrange(0, length + 1) << size if burst == WRAP else 0)
            address = bench.region(i) + k * 0x1000 + offset
            if burst == INCR and not lock and total < 4096:
                address += rng.randrange(0, (4096 - total) // (1 << size)) << size
            write = make_write(rng, k % ids, address, length, size, burst, bus)
            write.lock = lock
            expected = EXOKAY if lock else OKAY
            await agent.transact(write)
            assert write.bresp == expected, f"{name}: BRESP {write.bresp}"
            reference.write(write)
            read: Transaction = make_read(k % ids, address, length, size, burst)
            read.lock = lock
            await agent.transact(read)
            assert set(read.rresp) == {expected}, f"{name}: RRESP {read.rresp}"
            wrong = reference.mismatches(read)
            assert not wrong, f"{name}: " + "; ".join(wrong[:4])

    tasks = [cocotb.start_soon(manager(i)) for i in range(bench.n)]
    for task in tasks:
        await task
    await bench.drain()
    assert sum(c.writes for c in bench.scoreboard.counts) == len(cases)


@pytest.mark.req("FR-2", "FR-3", "FR-4")
@pytest.mark.parametrize("config", top.configs())
def test_t_rt_1_all_managers_at_once(config: str) -> None:
    top.run(MODULE, "rt_1_all_managers_at_once", config)


@pytest.mark.req("FR-3", "FR-4")
@pytest.mark.parametrize("config", top.configs())
def test_t_rt_2_same_id_everywhere(config: str) -> None:
    top.run(MODULE, "rt_2_same_id_everywhere", config)


@pytest.mark.req("FR-4", "FR-8")
@pytest.mark.parametrize("config", top.configs())
def test_t_rt_3_reorder_and_interleave(config: str) -> None:
    top.run(MODULE, "rt_3_reorder_and_interleave", config)


@pytest.mark.req("FR-2")
@pytest.mark.parametrize("config", top.configs())
def test_t_rt_4_every_burst_class(config: str) -> None:
    top.run(MODULE, "rt_4_every_burst_class", config)
