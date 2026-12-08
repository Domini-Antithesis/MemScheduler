# Copyright (c) 2026 The MemScheduler authors
#
# T-U-1: msch_fifo against a Python deque, cycle by cycle. Directed cases
# (reset state, one-cycle fall-through, full, refused push while full,
# simultaneous push and pop, drain) and random traffic in phases of
# different push and pop rates, with checks that each case was reached.
# Requirements: NFR-10

from __future__ import annotations

import random
from collections import deque
from typing import Any

import cocotb
import pytest
from cocotb.triggers import FallingEdge

from verif.tb import runner, sim

RANDOM_CYCLES = 4000
PHASE_CYCLES = 200
RATES = (0.1, 0.5, 0.9, 1.0)


class FifoBench:
    """Drives the FIFO at falling edges and checks it there against a deque.

    The FIFO's outputs depend only on its registers, so the values seen at a
    falling edge are the state after the previous rising edge, and whether a
    handshake happens at the next rising edge is known as soon as the inputs
    are driven."""

    def __init__(self, dut: Any) -> None:
        params = sim.parameters()
        self.dut = dut
        self.width = params["WIDTH"]
        self.depth = params["DEPTH"]
        self.model: deque[int] = deque()
        self.seen: set[str] = set()

    async def cycle(self, push_valid: bool, data: int, pop_ready: bool) -> tuple[bool, bool]:
        """Check the outputs, drive one cycle of inputs and update the model.
        Returns whether a push and a pop happen at the next rising edge."""
        await FallingEdge(self.dut.aclk)
        self.check()
        push_ready = bool(self.dut.push_ready.value)
        pop_valid = bool(self.dut.pop_valid.value)
        self.dut.push_valid.value = int(push_valid)
        self.dut.push_data.value = data
        self.dut.pop_ready.value = int(pop_ready)

        push = push_valid and push_ready
        pop = pop_valid and pop_ready
        if pop:
            self.model.popleft()
        if push:
            self.model.append(data)
        self.note(push_valid, push, pop)
        return push, pop

    def check(self) -> None:
        level = len(self.model)
        assert int(self.dut.level.value) == level, "level"
        assert bool(self.dut.pop_valid.value) == (level > 0), "pop_valid"
        assert bool(self.dut.push_ready.value) == (level < self.depth), "push_ready"
        if level:
            assert int(self.dut.pop_data.value) == self.model[0], "pop_data is not the head"

    def note(self, push_valid: bool, push: bool, pop: bool) -> None:
        level = len(self.model)
        if level == self.depth:
            self.seen.add("full")
        if push and pop:
            self.seen.add("push_and_pop")
        if push_valid and not push:
            self.seen.add("push_refused")
        if pop and level == 0:
            self.seen.add("emptied")

    def random_data(self, rng: random.Random) -> int:
        return rng.getrandbits(self.width)


async def idle(bench: FifoBench) -> None:
    await bench.cycle(False, 0, False)


@cocotb.test(timeout_time=10, timeout_unit="us")
async def directed(dut: Any) -> None:
    bench = FifoBench(dut)
    rng = random.Random(cocotb.RANDOM_SEED)
    dut.push_valid.value = 0
    dut.pop_ready.value = 0
    await sim.start(dut)

    # Reset state.
    await idle(bench)

    # One-cycle fall-through: the check at the start of the next cycle
    # requires the entry at the head with pop_valid high.
    await bench.cycle(True, bench.random_data(rng), False)
    await idle(bench)
    await bench.cycle(False, 0, True)

    # Fill, then a push while full is refused even when a pop happens.
    for _ in range(bench.depth):
        push, _ = await bench.cycle(True, bench.random_data(rng), False)
        assert push
    push, pop = await bench.cycle(True, bench.random_data(rng), True)
    assert not push and pop, "a full FIFO must refuse a push in the cycle it pops"

    # Simultaneous push and pop below full keeps the level.
    if bench.depth >= 2:
        before = len(bench.model)
        push, pop = await bench.cycle(True, bench.random_data(rng), True)
        assert push and pop
        await idle(bench)
        assert len(bench.model) == before

    # Drain.
    while bench.model:
        await bench.cycle(False, 0, True)
    await idle(bench)


@cocotb.test(timeout_time=500, timeout_unit="us")
async def random_traffic(dut: Any) -> None:
    bench = FifoBench(dut)
    rng = random.Random(cocotb.RANDOM_SEED)
    dut.push_valid.value = 0
    dut.pop_ready.value = 0
    await sim.start(dut)

    for _ in range(RANDOM_CYCLES // PHASE_CYCLES):
        push_rate, pop_rate = rng.choice(RATES), rng.choice(RATES)
        for _ in range(PHASE_CYCLES):
            await bench.cycle(
                rng.random() < push_rate, bench.random_data(rng), rng.random() < pop_rate
            )
    await idle(bench)

    expected = {"full", "push_refused", "emptied"}
    if bench.depth >= 2:
        expected.add("push_and_pop")
    assert expected <= bench.seen, f"not reached: {sorted(expected - bench.seen)}"


@pytest.mark.req("NFR-10")
@pytest.mark.parametrize(("width", "depth"), [(1, 1), (8, 3), (8, 4), (32, 16)])
def test_t_u_1_fifo(width: int, depth: int) -> None:
    runner.run(
        toplevel="tb_msch_fifo",
        test_module="verif.tests.unit.test_msch_fifo",
        sources=[runner.ROOT / "verif" / "tb" / "hdl" / "tb_msch_fifo.sv"],
        parameters={"WIDTH": width, "DEPTH": depth},
    )
