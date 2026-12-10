# Copyright (c) 2026 The MemScheduler authors
#
# T-W-1 to T-W-6: the write path keeps every manager's data with its address
# whatever their relative timing. The scoreboard checks each
# downstream W burst beat for beat against its owner's data; the tests check
# memory end to end and that each timing really occurred at the port.
#   T-W-1  W arrives K cycles before AW: K = 1, 8, and long enough to fill
#          the W FIFO (WREADY must fall, and the AW must still get through).
#   T-W-2  AW arrives 200 cycles before its W.
#   T-W-3  AW and W in the same cycle.
#   T-W-4  All managers write at once, with gaps between beats: downstream
#          bursts follow commit order and never interleave.
#   T-W-5  The downstream holds AWREADY until it has seen WVALID: no deadlock.
#   T-W-6  Manager 0 sends wrong WLASTs (its port has no checker): bursts are
#          cut by AWLEN, the downstream port stays legal, the other managers
#          are unaffected, and WLAST_MISMATCH and ERR_INFO report it.
# Requirements: FR-5, FR-6, FR-7

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest

from memscheduler import regs
from verif.configs import CONFIGS, DEFAULTS
from verif.tb import top
from verif.tb.models.downstream import AW_AFTER_W, INCR, REORDER
from verif.tb.models.upstream import Transaction
from verif.tb.top import TopBench
from verif.tb.traffic import ReferenceMemory, make_read, make_write
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_write_path"
WRITES = 12  # per manager, in the serial tests


async def serial_writes(
    bench: TopBench,
    rng: random.Random,
    reference: ReferenceMemory,
    i: int,
    length: int,
    **timing: int,
) -> list[Transaction]:
    """WRITES INCR writes of `length` + 1 beats on manager `i`, one at a time
    with `timing`, each read back and checked. Full width, or the widest beat
    that keeps the burst inside 4 KiB (AXI's boundary rule): 256 beats of a
    512-bit bus would cross it."""
    agent = bench.agents[i]
    size = min(bench.bus_bytes.bit_length() - 1, (0x1000 // (length + 1)).bit_length() - 1)
    ids = 1 << bench.s_id_width
    writes = []
    for k in range(WRITES):
        address = bench.region(i) + k * 0x1000
        write = make_write(rng, k % ids, address, length, size, INCR, bench.bus_bytes, **timing)
        await agent.transact(write)
        assert write.ok, f"manager {i}: BRESP {write.bresp}"
        reference.write(write)
        read = await agent.transact(make_read(k % ids, address, length, size, INCR))
        assert read.ok and not reference.mismatches(read), reference.mismatches(read)
        writes.append(write)
    return writes


async def on_every_manager(bench: TopBench, rng: random.Random, length: int, **timing: int
                           ) -> list[Transaction]:  # fmt: skip
    reference = ReferenceMemory(bench.bus_bytes)
    tasks = [
        cocotb.start_soon(serial_writes(bench, rng, reference, i, length, **timing))
        for i in range(bench.n)
    ]
    writes = []
    for task in tasks:
        writes += await task
    await bench.drain()
    return writes


@cocotb.test(timeout_time=3, timeout_unit="ms")
@cocotb.parametrize(lead=[1, 8, "fill"])
async def w_1_data_before_address(dut: Any, lead: int | str) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)
    await bench.start()
    if lead == "fill":
        depth = bench.cfg["W_FIFO_DEPTH"]
        length = min(255, 2 * depth - 1)  # twice what the FIFO holds
        cycles = 2 * (length + 1) + 20
    else:
        length, cycles = 3, int(lead)
    writes = await on_every_manager(bench, rng, length, addr_delay=cycles)
    for write in writes:
        assert write.accepted is not None and write.w_first is not None
        assert write.accepted - write.w_first >= cycles, "the data did not lead the address"
    # A burst longer than the W FIFO fills it and holds WREADY low. Where the
    # FIFO holds 256 beats (CFG-MAX), no AXI burst is longer: the 256-beat
    # burst fills it exactly, and WREADY need not fall.
    if lead == "fill" and length + 1 > bench.cfg["W_FIFO_DEPTH"]:
        stalled = [i for i, m in enumerate(bench.managers) if m.stalls["w"]]
        assert stalled == list(range(bench.n)), f"WREADY never fell for managers {stalled}"


@cocotb.test(timeout_time=3, timeout_unit="ms")
async def w_2_address_long_before_data(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)
    await bench.start()
    writes = await on_every_manager(bench, rng, 3, w_delay=200)
    for write in writes:
        assert write.accepted is not None and write.w_first is not None
        assert write.w_first - write.accepted >= 200, "the address did not lead the data"


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def w_3_address_and_data_together(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)
    await bench.start()
    writes = await on_every_manager(bench, rng, 3)
    together = [w for w in writes if w.accepted == w.w_first]
    assert len(together) == len(writes), "AW and first W were not accepted in the same cycle"


@cocotb.test(timeout_time=3, timeout_unit="ms")
async def w_4_concurrent_writers(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=REORDER, own_managers=True)
    for model in bench.managers:
        model.w_gap = 0.3
    await bench.start()
    workload = Workload(bench, rng, Mix(reads=0.25, max_len=15, w_delays=(0, 0, 3)))
    await workload.run(per_manager=80)
    await bench.drain()
    assert all(c.writes > 40 for c in bench.scoreboard.counts)
    assert workload.reads_checked > 0


@cocotb.test(timeout_time=3, timeout_unit="ms")
async def w_5_awready_after_wvalid(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=AW_AFTER_W, own_managers=True)
    await bench.start()
    skews = (0, 0, 1, 4, 16)
    workload = Workload(bench, rng, Mix(reads=0.3, addr_delays=skews, w_delays=skews))
    await workload.run(per_manager=60)
    await bench.drain()
    assert bench.downstream.stats.stalls["aw"] > 0, "AWREADY never waited for WVALID"
    assert workload.reads_checked > 0


# WLAST per beat of a 4-beat burst: correct, early, missing, on every beat,
# on alternate beats.
WLAST_PATTERNS = [(0, 0, 0, 1), (1, 0, 0, 0), (0, 0, 0, 0), (1, 1, 1, 1), (0, 1, 0, 1)]
# Faults on the last beat with every other manager writing at once.
ROUNDS_W_6 = 8


@cocotb.test(timeout_time=3, timeout_unit="ms")
async def w_6_wrong_wlast(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)
    await bench.start()
    others = Workload(bench, rng, Mix(reads=0.4, max_len=7))
    reference = ReferenceMemory(bench.bus_bytes)
    size = bench.bus_bytes.bit_length() - 1
    faults = 0

    # The last manager sends the faults, so that ERR_INFO must name a manager
    # other than 0.
    faulty = bench.n - 1

    async def faulty_manager() -> None:
        nonlocal faults
        agent = bench.agents[faulty]
        for k in range(3 * len(WLAST_PATTERNS)):
            wlast = WLAST_PATTERNS[k % len(WLAST_PATTERNS)]
            faults += sum(flag != (beat == 3) for beat, flag in enumerate(wlast))
            address = bench.region(faulty) + k * 0x1000
            write = make_write(rng, 0, address, 3, size, INCR, bench.bus_bytes)
            write.wlast = wlast
            await agent.transact(write)
            assert write.ok, f"BRESP {write.bresp} for WLAST pattern {wlast}"
            reference.write(write)  # four beats land, as AWLEN says
            read = await agent.transact(make_read(0, address, 3, size, INCR))
            assert read.ok and not reference.mismatches(read), reference.mismatches(read)

    task = cocotb.start_soon(faulty_manager())
    await others.run(per_manager=40, managers=list(range(faulty)))
    await task
    await bench.drain()
    assert bench.scoreboard.counts[faulty].wlast_faults == faults
    assert all(c.wlast_faults == 0 for c in bench.scoreboard.counts[:faulty])
    assert others.reads_checked > 0
    # The fault is reported (FR-21): only WLAST_MISMATCH, on the faulty manager.
    status = await bench.csr.read("err_status")
    assert status == regs.GLOBAL["err_status"].field("wlast_mismatch").mask, f"0x{status:02X}"
    info = regs.GLOBAL["err_info"]
    fields = (("err_type", 4), ("mgr", faulty), ("valid", 1))
    expected = sum(info.field(f).put(v) for f, v in fields)
    assert await bench.csr.read("err_info") == expected

    # ERR_INFO names the faulty manager even when the W channel passes to
    # another manager in the cycle after the fault: WLAST missing on the last
    # beat, with a write of every other manager issued at the same time.
    mismatch = regs.GLOBAL["err_status"].field("wlast_mismatch").mask
    for k in range(ROUNDS_W_6):
        await bench.csr.write("err_status", mismatch)  # write 1 to clear
        assert await bench.csr.read("err_status") == 0
        offset = 0x10000 + k * 0x1000
        write = make_write(rng, 0, bench.region(faulty) + offset, 3, size, INCR, bench.bus_bytes)
        write.wlast = (0, 0, 0, 0)
        faults += 1
        writes = [write] + [
            make_write(rng, 0, bench.region(m) + offset, 3, size, INCR, bench.bus_bytes)
            for m in range(faulty)
        ]
        tasks = [
            cocotb.start_soon(bench.agents[m].transact(w))
            for m, w in zip([faulty, *range(faulty)], writes, strict=True)
        ]
        for task in tasks:
            await task
        assert all(w.ok for w in writes), [w.bresp for w in writes]
        status = await bench.csr.read("err_status")
        assert status == mismatch, f"round {k}: ERR_STATUS 0x{status:02X}"
        got = await bench.csr.read("err_info")
        assert got == expected, f"round {k}: ERR_INFO 0x{got:08X}, expected 0x{expected:08X}"
    await bench.drain()
    assert bench.scoreboard.counts[faulty].wlast_faults == faults


@pytest.mark.req("FR-5")
@pytest.mark.parametrize("config", top.configs())
def test_t_w_1_data_before_address(config: str) -> None:
    top.run(MODULE, "w_1_data_before_address", config)


@pytest.mark.req("FR-5")
@pytest.mark.parametrize("config", top.configs())
def test_t_w_2_address_long_before_data(config: str) -> None:
    top.run(MODULE, "w_2_address_long_before_data", config)


@pytest.mark.req("FR-5")
@pytest.mark.parametrize("config", top.configs())
def test_t_w_3_address_and_data_together(config: str) -> None:
    top.run(MODULE, "w_3_address_and_data_together", config)


@pytest.mark.req("FR-5")
@pytest.mark.parametrize("config", top.configs())
def test_t_w_4_concurrent_writers(config: str) -> None:
    top.run(MODULE, "w_4_concurrent_writers", config)


@pytest.mark.req("FR-6")
@pytest.mark.parametrize("config", top.configs())
def test_t_w_5_awready_after_wvalid(config: str) -> None:
    top.run(MODULE, "w_5_awready_after_wvalid", config)


@pytest.mark.req("FR-7", "FR-21")
@pytest.mark.parametrize("config", top.configs())
def test_t_w_6_wrong_wlast(config: str) -> None:
    # The last manager sends wrong WLASTs: its protocol checker is left out.
    params = {**DEFAULTS, **CONFIGS[config.partition(top.SEED_SUFFIX)[0]]}
    last = params["NUM_MANAGERS"] - 1
    top.run(MODULE, "w_6_wrong_wlast", config, parameters={"UNCHECKED_MANAGERS": 1 << last})
