# Copyright (c) 2026 The MemScheduler authors
#
# T-TEL-2: snapshot, clear and both, at random moments during random traffic
# that makes every stall cause happen. Every snapshot read
# equals the bench's own count to the cycle (tb_telemetry_ref). A run of
# snapshot-and-clear commands divides the traffic into gapless intervals:
# their requests and bytes add up to what the downstream port saw. Further
# snapshots land in cycles with a write head-of-line stall, where a counter
# that took that stall one cycle early or late would differ.
# T-TEL-1, the same comparison at the end of every top-level test, is in
# verif/tb/telemetry.py and runs from TopBench.drain().
# Requirements: FR-25, NFR-13

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.triggers import ClockCycles, RisingEdge

from verif.tb import telemetry, top
from verif.tb.models.downstream import Profile
from verif.tb.telemetry import DIRECTIONS, Snapshot
from verif.tb.top import TopBench
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_telemetry"
TRANSACTIONS = 3_000  # per phase, over all managers
COMMANDS = ("snapshot", "clear", "both")

# Back-pressure on every downstream channel makes DOWN stalls; manager 0's
# outstanding caps make LIMIT stalls, manager 1's token buckets BUDGET stalls,
# late write data WDATA stalls (gating on) or W head-of-line stalls (manager
# 2, gating off), and contention ARB stalls.
PROFILE = Profile(
    "telemetry",
    read_latency=4,
    write_latency=4,
    ar_ready=0.6,
    aw_ready=0.6,
    w_ready=0.8,
    r_valid=0.8,
    b_valid=0.8,
    max_reads=16,
    max_writes=16,
    jitter=4,
)
MIX = Mix(reads=0.5, max_len=7, open=8, addr_delays=(0, 0, 2), w_delays=(0, 0, 4, 16))


async def configure(bench: TopBench) -> None:
    csr = bench.csr
    await csr.update("mgr_limit", 0, rd_limit=1, wr_limit=1)
    await csr.update("reg_period", period=16)
    for d in ("rd", "wr"):
        await csr.update(f"{d}_tb_rate", 1, rate=64)
        await csr.update(f"{d}_tb_cap", 1, cap=256)
        await csr.update("mgr_ctrl", 1, **{f"{d}_tb_en": 1})
    await csr.update("mgr_ctrl", 2 % bench.n, wgate_en=0)


async def command(bench: TopBench, kind: str) -> Snapshot | None:
    """Issue one command; after a snapshot, read it and compare it with the
    bench's count."""
    csr, dut = bench.csr, bench.dut
    if kind == "clear":
        await csr.write("cmd", csr.register("cmd").field("clear").put(1))
        await ClockCycles(dut.aclk, telemetry.SETTLE_CYCLES)
        return None
    await telemetry.take(dut, csr, clear=kind == "both")
    actual = await telemetry.read_snapshot(csr, bench.n)
    width = bench.cfg["COUNTER_WIDTH"]
    telemetry.compare(actual, telemetry.reference(dut, bench.n), width, f"T-TEL-2 {kind}")
    return actual


async def commands_during(
    bench: TopBench, rng: random.Random, run: Any, kinds: tuple[str, ...]
) -> list[Snapshot]:
    """Run `run` (a coroutine) while issuing commands of `kinds` at random
    moments; return the snapshots read, in order."""
    snaps: list[Snapshot] = []
    task = cocotb.start_soon(run)
    while not task.done():
        await ClockCycles(bench.dut.aclk, rng.randint(50, 1500))
        if task.done():
            break
        snap = await command(bench, rng.choice(kinds))
        if snap is not None:
            snaps.append(snap)
    await task
    return snaps


async def snapshots_in_stalls(bench: TopBench, run: Any, wanted: int = 5) -> int:
    """Run `run` and, whenever a write head-of-line stall begins, take a
    snapshot and compare it; return how many snapshot commands reached
    telemetry in a cycle with the stall."""
    dut = bench.dut
    core, csr_block = dut.u_dut.u_core, dut.u_dut.u_csr
    landed = 0

    async def watch() -> None:
        nonlocal landed
        while True:
            await RisingEdge(dut.aclk)
            if int(csr_block.tel_snapshot.value) and int(core.w_hol_stall.value):
                landed += 1

    watcher = cocotb.start_soon(watch())
    task = cocotb.start_soon(run)
    while not task.done() and landed < wanted:
        await RisingEdge(dut.aclk)
        if int(core.w_hol_stall.value):
            await command(bench, "snapshot")
    await task
    watcher.cancel()
    return landed


def totals(snaps: list[Snapshot], n: int) -> Snapshot:
    """The sum of a list of snapshots (head-wait maxima: the largest)."""
    total = Snapshot([telemetry.zeros() for _ in range(n)])
    for snap in snaps:
        total.cycles += snap.cycles
        total.w_hol_stall += snap.w_hol_stall
        for m in range(n):
            for d in DIRECTIONS:
                for name, value in snap.managers[m][d].items():
                    held = total.managers[m][d][name]
                    total.managers[m][d][name] = (
                        max(held, value) if name == "head_wait_max" else held + value
                    )
    return total


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def tel_2_snapshot_and_clear(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=PROFILE, own_managers=True)
    await bench.start()
    await configure(bench)
    workload = Workload(bench, rng, MIX)
    per_manager = -(-TRANSACTIONS // bench.n)

    # Phase 1: gapless intervals. Clear first, so that the intervals cover
    # every request: the configuration writes above issued none.
    await command(bench, "both")
    intervals = await commands_during(bench, rng, workload.run(per_manager), ("both",))
    await bench.drain(check_telemetry=False)
    intervals.append(await command(bench, "both"))
    issued = bench.scoreboard.issued()
    whole = totals(intervals, bench.n)
    for m in range(bench.n):
        for d, channel in zip(DIRECTIONS, ("ar", "aw"), strict=True):
            requests, size = issued[channel][m]
            got = (whole.managers[m][d]["reqs"], whole.managers[m][d]["bytes"])
            assert got == (requests, size), (
                f"manager {m} {d}: the intervals hold {got[0]} requests and {got[1]} bytes; "
                f"the downstream port saw {requests} and {size}"
            )
    assert len(intervals) >= 4, f"only {len(intervals)} intervals"

    # Phase 2: snapshot, clear and both in any order.
    snaps = await commands_during(bench, rng, workload.run(per_manager), COMMANDS)
    await bench.drain()  # T-TEL-1 once more, after clears

    # Phase 3: snapshots while the W channel waits on a head-of-line stall.
    landed = await snapshots_in_stalls(bench, workload.run(per_manager))
    await bench.drain()
    assert landed, "no snapshot landed in a write head-of-line stall"

    # Every counter was exercised: each kind of stall, the head-wait
    # maximum and write head-of-line stalls occurred.
    seen = totals(intervals + snaps, bench.n)
    for d in DIRECTIONS:
        for name in telemetry.present(d):
            if not any(seen.managers[m][d][name] for m in range(bench.n)):
                raise AssertionError(f"{d.upper()}_{name.upper()} stayed 0 for every manager")
    assert seen.w_hol_stall, "W_HOL_STALL stayed 0"
    cocotb.log.info(
        "%d intervals, %d more snapshots, %d in a W head-of-line stall; %d cycles counted in "
        "the gapless phase",
        len(intervals), len(snaps), landed, whole.cycles,
    )  # fmt: skip


def configs() -> list[Any]:
    """CFG-DEF in every tier; CFG-NPOT (odd manager count) and CFG-MAX (64-bit
    counters, 16 managers) in the Full tier. CFG-MIN has no telemetry; T-TEL-1
    checks that its words read zero."""
    return top.configs(("CFG-DEF", "CFG-NPOT", "CFG-MAX"))


@pytest.mark.req("FR-25", "NFR-13")
@pytest.mark.parametrize("config", configs())
def test_t_tel_2_snapshot_and_clear(config: str) -> None:
    top.run(MODULE, "tel_2_snapshot_and_clear", config)
