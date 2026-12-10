# Copyright (c) 2026 The MemScheduler authors
#
# T-TEL-2: snapshot, clear and both, at random moments during random traffic
# that makes every stall cause happen. Every snapshot read
# equals the bench's own count to the cycle (tb_telemetry_ref). A run of
# snapshot-and-clear commands divides the traffic into gapless intervals:
# their requests and bytes add up to what the downstream port saw. Further
# snapshots land in cycles with a write head-of-line stall, where a counter
# that took that stall one cycle early or late would differ. Pairs of
# commands written back to back make the second wait for the first's sweep,
# and the snapshot read after them still equals the bench's count.
# A read made during a sweep of the counter the sweep writes last must wait
# for that write.
# T-TEL-1, the same comparison at the end of every top-level test, is in
# verif/tb/telemetry.py and runs from TopBench.drain().
# Requirements: FR-25, NFR-13

from __future__ import annotations

import random
from dataclasses import replace
from typing import Any

import cocotb
import pytest
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from verif.tb import telemetry, top
from verif.tb.models.downstream import Profile
from verif.tb.telemetry import DIRECTIONS, Snapshot
from verif.tb.top import TopBench
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_telemetry"
TRANSACTIONS = 3_000  # per phase, over all managers
COMMANDS = ("snapshot", "clear", "both")
# Back-to-back pairs: the second waits for the first's sweep. A snapshot and a
# clear that wait together act as both (the snapshot first).
PAIRS = (("snapshot", "snapshot"), ("clear", "snapshot"), ("snapshot", "clear"), ("both", "both"))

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
        # 1 byte per cycle, below anything manager 1 asks for on any
        # configuration (a small read buffer's credits, CFG-NPOT, hold reads
        # under 4): its bursts of up to 128 bytes keep the 256-byte bucket
        # running dry in both directions.
        await csr.update(f"{d}_tb_rate", 1, rate=16)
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


def command_word(bench: TopBench, kind: str) -> int:
    """The CMD word for a command of COMMANDS."""
    field = bench.csr.register("cmd").field
    word = field("snapshot").put(1) if kind in ("snapshot", "both") else 0
    return word | (field("clear").put(1) if kind in ("clear", "both") else 0)


async def commands_while_busy(bench: TopBench, rng: random.Random, run: Any) -> tuple[int, int]:
    """Run `run` while writing pairs of commands back to back, so that the
    second waits in the glue for the first one's sweep; after each pair, read
    the snapshot and compare it. Return the pairs written and how many second
    commands waited."""
    dut, csr = bench.dut, bench.csr
    csr_block = dut.u_dut.u_csr
    pairs = held = 0

    async def watch() -> None:
        nonlocal held
        was = False
        while True:
            await RisingEdge(dut.aclk)
            now = bool(int(csr_block.held_snap_q.value) or int(csr_block.held_clr_q.value))
            held += now and not was
            was = now

    watcher = cocotb.start_soon(watch())
    task = cocotb.start_soon(run)
    width = bench.cfg["COUNTER_WIDTH"]
    while not task.done():
        await ClockCycles(dut.aclk, rng.randint(50, 500))
        if task.done():
            break
        first, second = PAIRS[pairs % len(PAIRS)]  # every kind, in turn
        await csr.write("cmd", command_word(bench, first))
        await csr.write("cmd", command_word(bench, second))
        pairs += 1
        actual = await telemetry.read_snapshot(csr, bench.n)
        expected = telemetry.reference(dut, bench.n)
        telemetry.compare(actual, expected, width, f"T-TEL-2 {first} then {second}")
    await task
    watcher.cancel()
    return pairs, held


async def last_slot_reads(bench: TopBench, rng: random.Random, run: Any) -> tuple[int, int]:
    """Run `run` while taking snapshots and reading, during each sweep, the
    counter that the sweep writes last: the one flushed in the command's own
    cycle. The read is released when telemetry stops being busy, and must
    return the new snapshot. Returns the reads made and how many returned a
    value that the snapshot had changed, where a read released one cycle
    early would have seen the old one."""
    dut, csr = bench.dut, bench.csr
    tel = dut.u_dut.u_core.gen_telemetry.u_telemetry
    mask = (1 << 32) - 1
    reads = changed = 0
    slot = -1

    async def command_slot() -> None:
        nonlocal slot
        while True:
            await FallingEdge(dut.aclk)  # mid-cycle: the cycle's values
            if int(tel.cmd.value):
                slot = int(tel.slot_q.value)
                return

    task = cocotb.start_soon(run)
    while not task.done():
        await ClockCycles(dut.aclk, rng.randint(50, 300))
        if task.done():
            break
        before = telemetry.reference(dut, bench.n)
        watcher = cocotb.start_soon(command_slot())
        await csr.write("cmd", command_word(bench, "snapshot"))
        await watcher
        mgr, rest = divmod(slot, 2 * len(telemetry.COUNTERS))
        d, c = divmod(rest, len(telemetry.COUNTERS))
        direction, name = DIRECTIONS[d], telemetry.COUNTERS[c]
        if name not in telemetry.present(direction):
            continue  # the read direction's write-data stall: no register
        got = await csr.read(f"{direction}_{name}_lo", mgr)
        after = telemetry.reference(dut, bench.n)
        want = after.managers[mgr][direction][name] & mask
        assert got == want, (
            f"manager {mgr} {direction.upper()}_{name.upper()}_LO, written last by the sweep, "
            f"read {got}, expected {want}"
        )
        reads += 1
        changed += want != before.managers[mgr][direction][name] & mask
    await task
    return reads, changed


async def snapshots_in_stalls(
    bench: TopBench, run: Any, wanted: int = 5
) -> tuple[int, list[Snapshot]]:
    """Run `run` and, whenever a write head-of-line stall begins, take a
    snapshot and compare it; return how many snapshot commands reached
    telemetry in a cycle with the stall, and the snapshots read."""
    snaps: list[Snapshot] = []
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
            snap = await command(bench, "snapshot")
            assert snap is not None
            snaps.append(snap)
    await task
    watcher.cancel()
    return landed, snaps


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
    # Reading a snapshot takes longer with more managers (36 words each), so
    # the phases that read one after every command have traffic that grows
    # with them, to leave room for several commands.
    scale = max(1, bench.n // 4)
    await command(bench, "both")
    intervals = await commands_during(bench, rng, workload.run(per_manager * scale), ("both",))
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

    # Phase 2b: a command written while telemetry is busy with the last one's
    # sweep waits for it; every second command of a pair must have waited.
    pairs, held = await commands_while_busy(bench, rng, workload.run(per_manager // 2 * scale))
    await bench.drain()
    assert pairs >= len(PAIRS), f"only {pairs} pairs of commands"
    assert held == pairs, f"{held} of {pairs} second commands waited for a sweep"

    # Phase 2c: the counter each sweep writes last, read during the sweep.
    reads, changed = await last_slot_reads(bench, rng, workload.run(per_manager // 2))
    await bench.drain()
    assert changed >= 5, f"only {changed} of {reads} last-slot reads saw a changed value"

    # Phase 3: snapshots while the W channel waits on a head-of-line stall.
    # Manager 2 alone (gating off) writes with data 24 to 48 cycles behind
    # each address: each write holds the W channel that long, much longer
    # than a command takes to reach telemetry, with any number of managers.
    stalling = Workload(bench, rng, replace(MIX, reads=0.0, open=2, w_delays=(24, 48)))
    landed, stall_snaps = await snapshots_in_stalls(bench, stalling.run(40, managers=[2 % bench.n]))
    await bench.drain()
    assert landed, "no snapshot landed in a write head-of-line stall"

    # Every counter was exercised: each kind of stall, the head-wait
    # maximum and write head-of-line stalls occurred.
    seen = totals(intervals + snaps + stall_snaps, bench.n)
    for d in DIRECTIONS:
        for name in telemetry.present(d):
            if not any(seen.managers[m][d][name] for m in range(bench.n)):
                raise AssertionError(f"{d.upper()}_{name.upper()} stayed 0 for every manager")
    assert seen.w_hol_stall, "W_HOL_STALL stayed 0"
    cocotb.log.info(
        "%d intervals, %d more snapshots, %d pairs of commands, %d in a W head-of-line stall; "
        "%d cycles counted in the gapless phase",
        len(intervals), len(snaps), pairs, landed, whole.cycles,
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
