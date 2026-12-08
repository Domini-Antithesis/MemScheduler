# Copyright (c) 2026 The MemScheduler authors
#
# T-ISO-1, T-RST-1 and T-RST-2.
#   T-ISO-1  Manager 0 holds BREADY low for 10 000 cycles while it keeps
#            writing. Downstream BREADY stays high in every cycle, and the other
#            managers complete all their traffic while manager 0 is held.
#   T-RST-1  Reset while idle, before and after traffic: from the first edge
#            in reset every VALID and READY output and irq are low; in the
#            first cycle after reset every VALID is low and every READY high
#            (idle). Reset returns every register to its reset value, also
#            after random values were written to every read-write field.
#   T-RST-2  Reset of the whole bench at random points during heavy traffic,
#            three times; then traffic runs clean and drains.
# Requirements: FR-18, FR-26, NFR-15

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge

from verif.tb import top
from verif.tb.models.downstream import STALLS
from verif.tb.models.upstream import held_low
from verif.tb.register_checks import check_reset_values, scramble
from verif.tb.top import TopBench
from verif.tb.workload import PAGES_PER_MANAGER, Mix, Workload

MODULE = "verif.tests.top.test_isolation_reset"
HOLD = 10_000


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def iso_1_bready_held_low(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)
    bench.managers[0].bready = held_low(1, HOLD)  # from the first cycle after reset
    await bench.start()

    low: list[int] = []

    async def watch_bready() -> None:
        while True:
            await FallingEdge(dut.aclk)
            await ReadOnly()
            if not int(dut.m_axi_bready.value):
                low.append(bench.sampler.cycle)

    cocotb.start_soon(watch_bready())
    held = Workload(bench, rng, Mix(reads=0.0, max_len=3))
    held_task = cocotb.start_soon(held.run(per_manager=2 * bench.cfg["MAX_WR_OUTSTANDING"] + 4,
                                           managers=[0]))  # fmt: skip
    others = Workload(bench, rng, Mix(reads=0.3, max_len=7))
    await others.run(per_manager=150, managers=list(range(1, bench.n)))
    finished = bench.sampler.cycle
    assert finished < HOLD, f"the other managers needed {finished} cycles"
    assert bench.scoreboard.counts[0].b_responses == 0, "manager 0 took a B while holding BREADY"
    await held_task
    await bench.drain()
    assert not low, f"downstream BREADY fell in cycles {low[:10]}"
    assert held.completed[0] == 2 * bench.cfg["MAX_WR_OUTSTANDING"] + 4


def outputs(dut: Any, n: int) -> tuple[dict[str, int], dict[str, int]]:
    """(VALID outputs, READY outputs) of the DUT by name."""
    valid = {
        f"m_axi_{c}valid": int(getattr(dut, f"m_axi_{c}valid").value) for c in ("aw", "w", "ar")
    }
    ready = {f"m_axi_{c}ready": int(getattr(dut, f"m_axi_{c}ready").value) for c in ("b", "r")}
    valid |= {name: int(getattr(dut, name).value) for name in ("s_axil_bvalid", "s_axil_rvalid")}
    valid["irq"] = int(dut.irq.value)
    ready |= {
        f"s_axil_{c}ready": int(getattr(dut, f"s_axil_{c}ready").value) for c in ("aw", "w", "ar")
    }
    for i in range(n):
        port = dut.gen_mgr[i]
        for c in ("b", "r"):
            valid[f"s_axi_{c}valid[{i}]"] = int(getattr(port, f"s_axi_{c}valid").value)
        for c in ("aw", "w", "ar"):
            ready[f"s_axi_{c}ready[{i}]"] = int(getattr(port, f"s_axi_{c}ready").value)
    return valid, ready


async def reset_and_check(bench: TopBench, cycles: int) -> None:
    dut = bench.dut
    await FallingEdge(dut.aclk)
    dut.aresetn.value = 0
    for _ in range(cycles):
        await RisingEdge(dut.aclk)
        await ReadOnly()
        valid, ready = outputs(dut, bench.n)
        high = {name for name, v in {**valid, **ready}.items() if v}
        assert not high, f"high during reset: {sorted(high)}"
    await FallingEdge(dut.aclk)
    dut.aresetn.value = 1
    await RisingEdge(dut.aclk)
    await ReadOnly()
    valid, ready = outputs(dut, bench.n)
    assert not any(valid.values()), f"VALID high after reset: {valid}"
    assert all(ready.values()), f"READY low when idle after reset: {ready}"


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def rst_1_reset_while_idle(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)
    await bench.start()
    await reset_and_check(bench, cycles=2)
    await check_reset_values(bench, "after the first reset")
    workload = Workload(bench, rng, Mix(max_len=15))
    await workload.run(per_manager=30)
    await bench.drain()
    await scramble(bench, rng)
    await reset_and_check(bench, cycles=5)
    await check_reset_values(bench, "after reset with every register written")
    # Idle again, it works as before.
    workload = Workload(bench, rng, Mix(max_len=15), first_page=PAGES_PER_MANAGER)
    await workload.run(per_manager=30)
    await bench.drain()


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def rst_2_reset_during_traffic(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=STALLS, own_managers=True)
    await bench.start()
    for round_ in range(3):
        # Each round uses fresh pages: writes cut short by reset leave
        # memory in a state no reference memory predicts.
        workload = Workload(bench, rng, Mix(max_len=15), first_page=round_ * PAGES_PER_MANAGER)
        task = cocotb.start_soon(workload.run(per_manager=10**6))
        await ClockCycles(dut.aclk, rng.randrange(150, 600))
        open_ = sum(not model.idle for model in bench.managers)
        assert open_, "nothing was in flight when reset came"
        workload.stop()
        task.cancel()
        await bench.reset(cycles=rng.randrange(2, 6))
        assert not bench.scoreboard.pending()
    workload = Workload(bench, rng, Mix(max_len=15), first_page=3 * PAGES_PER_MANAGER)
    await workload.run(per_manager=60)
    await bench.drain()
    assert workload.reads_checked > 0


@pytest.mark.req("FR-18")
@pytest.mark.parametrize("config", top.configs())
def test_t_iso_1_bready_held_low(config: str) -> None:
    top.run(MODULE, "iso_1_bready_held_low", config)


@pytest.mark.req("NFR-15")
@pytest.mark.parametrize("config", top.configs())
def test_t_rst_1_reset_while_idle(config: str) -> None:
    top.run(MODULE, "rst_1_reset_while_idle", config)


@pytest.mark.req("NFR-15")
@pytest.mark.parametrize("config", top.configs())
def test_t_rst_2_reset_during_traffic(config: str) -> None:
    top.run(MODULE, "rst_2_reset_during_traffic", config)
