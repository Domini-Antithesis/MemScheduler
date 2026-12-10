# Copyright (c) 2026 The MemScheduler authors
#
# T-SW-3: the software driver (sw/python/memscheduler/driver.py) and the
# integration guide's worked example (sw/python/examples/worked_example.py)
# against the RTL, over the control port. The driver is plain blocking code;
# cocotb's bridge runs it in a thread whose register accesses are the bench's
# AXI4-Lite transactions. Discovery reads the elaborated parameters; the
# worked example leaves the registers it should; an interval measured with
# start_interval and end_interval, with no wait between the command and the
# reads, equals the bench's own count of every event (tb_telemetry_ref); and
# over that interval each capped bucket keeps the NFR-6 bound.
# Requirements: FR-10, FR-25, FR-26

from __future__ import annotations

import math
import random
from typing import Any

import cocotb
import pytest
from cocotb.task import bridge, resume

from memscheduler.driver import MemScheduler
from sw.python.examples import worked_example
from verif.tb import telemetry, top
from verif.tb.telemetry import Snapshot
from verif.tb.top import TopBench
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_software"
CLOCK_HZ = 75e6  # the guide's clock: the caps are in bytes per second at this rate
MIX = Mix(reads=0.5, max_len=7, open=8, addr_delays=(0, 0, 3), w_delays=(0, 0, 2))
PER_MANAGER = 400


class BenchBus:
    """The driver's Bus, on the bench's control-port master. Its methods
    are called from the bridge thread and block until the access is done."""

    def __init__(self, bench: TopBench) -> None:
        self.read = resume(bench.csr.read_word)
        self.write = resume(bench.csr.write_word)


def as_snapshot(interval: Any) -> Snapshot:
    snap = Snapshot(cycles=interval.cycles, w_hol_stall=interval.w_hol_stall)
    for per_direction in interval.managers:
        snap.managers.append(
            {
                d: {name: getattr(per_direction[d], name) for name in telemetry.present(d)}
                for d in telemetry.DIRECTIONS
            }
        )
    return snap


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def sw_3_driver(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)
    await bench.start()
    ms = MemScheduler(BenchBus(bench))
    cfg = bench.cfg

    # Discovery and the worked example, through the driver.
    await bridge(worked_example.configure)(ms, CLOCK_HZ)
    hw = ms.hw
    expected = {
        "managers": cfg["NUM_MANAGERS"],
        "s_id_width": cfg["S_ID_WIDTH"],
        "data_bytes": cfg["DATA_WIDTH"] // 8,
        "addr_width": cfg["ADDR_WIDTH"],
        "telemetry": bool(cfg["TELEMETRY_EN"]),
        "counter_width": cfg["COUNTER_WIDTH"] if cfg["TELEMETRY_EN"] else 0,
        "ar_queue_depth": cfg["AR_QUEUE_DEPTH"],
        "aw_queue_depth": cfg["AW_QUEUE_DEPTH"],
        "w_fifo_depth": cfg["W_FIFO_DEPTH"],
        "r_buf_depth": cfg["R_BUF_DEPTH"],
        "max_rd_outstanding": cfg["MAX_RD_OUTSTANDING"],
        "max_wr_outstanding": cfg["MAX_WR_OUTSTANDING"],
    }
    got = {name: getattr(hw, name) for name in expected}
    assert got == expected, f"discovery read {got}, expected {expected}"
    assert hw.version == (1, 0, 0), hw.version

    # The registers hold the guide's values, read by the bench itself.
    csr = bench.csr
    assert await csr.field("reg_period", "period") == 25
    for (manager, direction), (rate, cap) in {
        (0, "rd"): (200, 264),
        (0, "wr"): (100, 164),
        (2, "rd"): (50, 306),
    }.items():
        assert await csr.field(f"{direction}_tb_rate", "rate", manager) == rate
        assert await csr.field(f"{direction}_tb_cap", "cap", manager) == cap
    enabled = set()
    for m in range(bench.n):
        for d in ("rd", "wr"):
            if await csr.field("mgr_ctrl", f"{d}_tb_en", m):
                enabled.add((m, d))
    assert enabled == set(worked_example.CAPS), enabled
    strides = [await csr.field("mgr_stride", "stride", m) for m in range(4)]
    assert strides == [16, 64, 128, 255], strides
    assert await csr.field("mgr_ctrl", "prio", 0) == 1

    # One interval of traffic, measured through the driver.
    await bridge(ms.start_interval)()
    await Workload(bench, rng, MIX).run(PER_MANAGER)
    interval = await bridge(ms.end_interval)()
    telemetry.compare(
        as_snapshot(interval),
        telemetry.reference(dut, bench.n),
        hw.counter_width,
        "the driver's interval",
    )
    assert all(interval.counters(m, d).reqs for m in range(bench.n) for d in ("rd", "wr"))

    # NFR-6 over the interval: committed bytes ≤ CAP + the largest request
    # + RATE × ⌈T / PERIOD⌉ for each capped bucket.
    largest = (MIX.max_len + 1) * bench.bus_bytes
    for (manager, direction), (rate, cap) in {
        (0, "rd"): (200, 264),
        (0, "wr"): (100, 164),
        (2, "rd"): (50, 306),
    }.items():
        committed = interval.counters(manager, direction).bytes
        bound = cap + largest + rate * math.ceil(interval.cycles / 25)
        assert committed <= bound, (
            f"manager {manager} {direction}: {committed} bytes, bound {bound}"
        )
        cause = interval.stall_fraction(manager, direction, "budget")
        dut._log.info(
            "manager %d %s: %.1f MB/s at %.0f MHz, bound %d bytes, waited for budget %.0f %%",
            manager,
            direction,
            interval.bandwidth(manager, direction, CLOCK_HZ) / 1e6,
            CLOCK_HZ / 1e6,
            bound,
            100 * cause,
        )
    # The DMA's 2-byte-per-cycle read cap is below what it asks for, so the
    # bound above was tested where it binds.
    assert interval.counters(2, "rd").stall_budget > 0, "the DMA's read cap never held it"
    for line in worked_example.report(interval, CLOCK_HZ):
        dut._log.info("%s", line)
    await bench.drain()


@pytest.mark.full
@pytest.mark.req("FR-10", "FR-25", "FR-26")
def test_t_sw_3_driver_on_the_rtl() -> None:
    top.run(MODULE, "sw_3_driver", "CFG-DEF")
