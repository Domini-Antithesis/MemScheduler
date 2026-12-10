# Copyright (c) 2026 The MemScheduler authors
#
# T-U-2: msch_arbiter against the reference model, cycle by cycle: the grant
# in every cycle, and after every edge each manager's offset, the state the
# arbiter keeps, against P − V of the model's passes and virtual times. Random
# eligibility with idle spells (so that the catch-up clamp acts), levels
# that change now and then, strides that change, heads of random length and
# size in each cost unit, and random back-pressure. The run asserts that the
# edge cases it exists to check were reached: pass wrap-around, the clamp,
# round-robin tie-breaks, strict priority, and level changes, including the
# winner's own and one into the winner's level in the same cycle.
# The Quick tier runs DECISIONS grants per cost unit; the Full tier, on the
# default configuration, at least 10^6.
# Requirements: FR-14, FR-15, FR-16, FR-17, NFR-5

from __future__ import annotations

import os
import random
from typing import Any

import cocotb
import pytest
from cocotb.triggers import FallingEdge, RisingEdge

from verif.tb import runner, sim
from verif.tb.models.arbiter import (
    COST_BEAT,
    COST_BYTE,
    COST_NAMES,
    COST_REQUEST,
    LEVELS,
    Arbiter,
    pass_inc,
    pass_width,
)

DECISIONS = 20_000
DECISIONS_FULL = 1_000_000
DECISIONS_ENV = "MSCH_ARB_DECISIONS"
DATA_BYTES_ENV = "MSCH_ARB_DATA_BYTES"


class Stimulus:
    """Inputs of one cycle, from a slowly changing random state."""

    def __init__(self, rng: random.Random, n: int, unit: int, data_bytes: int) -> None:
        self.rng = rng
        self.n = n
        self.unit = unit
        self.data_bytes = data_bytes
        self.on = [True] * n  # eligibility, a two-state chain per manager
        self.p_stay = [0.97] * n
        self.p_wake = [0.2] * n
        self.level = [0] * n
        self.stride = [16] * n
        self.head = [self.new_head() for _ in range(n)]
        self.solo = False

    def new_head(self) -> tuple[int, int]:
        length = self.rng.choice([0, 0, 1, 3, 15, 255, self.rng.randrange(256)])
        return length, self.rng.randrange(8)

    def solo_phase(self) -> None:
        """One manager alone at the largest stride, its level held: its pass
        wraps soonest, and every other manager is clamped behind it."""
        alone = self.rng.randrange(self.n)
        for i in range(self.n):
            self.p_stay[i] = self.p_wake[i] = float(i == alone)
        self.stride[alone] = 255
        self.solo = True

    def new_phase(self) -> None:
        rng = self.rng
        self.solo = False
        mode = rng.choice(["same", "same", "two", "mixed"])
        if mode == "same":
            self.level = [rng.randrange(LEVELS)] * self.n
        elif mode == "two":
            pair = rng.sample(range(LEVELS), 2)
            self.level = [rng.choice(pair) for _ in range(self.n)]
        else:
            self.level = [rng.randrange(LEVELS) for _ in range(self.n)]
        for i in range(self.n):
            self.stride[i] = rng.choice([0, 1, 1, 2, 16, 255, rng.randrange(256)])
            self.p_stay[i] = rng.choice([1.0, 0.99, 0.9, 0.5])
            self.p_wake[i] = rng.choice([0.01, 0.2, 0.9])

    def cycle(self) -> tuple[list[bool], list[int], list[int], bool]:
        rng = self.rng
        for i in range(self.n):
            p = self.p_stay[i] if self.on[i] else self.p_wake[i]
            self.on[i] = rng.random() < p
        if not self.solo and rng.random() < 0.005:
            self.level[rng.randrange(self.n)] = rng.randrange(LEVELS)
        if not self.solo and rng.random() < 0.001:
            self.stride[rng.randrange(self.n)] = rng.randrange(256)
        inc = [
            pass_inc(self.unit, self.stride[i], *self.head[i], self.data_bytes)
            for i in range(self.n)
        ]
        return list(self.on), list(self.level), inc, rng.random() < 0.85

    def granted(self, i: int) -> None:
        self.head[i] = self.new_head()


def pack(values: list[int], width: int) -> int:
    word = 0
    for i, value in enumerate(values):
        word |= value << (i * width)
    return word


def unpack(word: int, width: int, count: int) -> list[int]:
    mask = (1 << width) - 1
    return [(word >> (i * width)) & mask for i in range(count)]


def note(
    seen: set[str], model: Arbiter, eligible: list[bool], level: list[int], winner: int | None
) -> None:
    """Record which edge cases this cycle exercises, from the model state
    before the edge."""
    n = model.n
    if any(level[j] != model.level[j] for j in range(n)):
        seen.add("level change")
    if winner is None:
        if any(eligible):
            seen.add("back-pressure")
        return
    lw = model.level[winner]
    off_w = model.offset(winner)
    if any(eligible[j] and model.level[j] < lw for j in range(n)):
        seen.add("priority")
    if any(
        j != winner and eligible[j] and model.level[j] == lw and model.offset(j) == off_w
        for j in range(n)
    ):
        seen.add("round-robin tie")
    if any(j != winner and model.level[j] == lw and model.offset(j) < off_w for j in range(n)):
        seen.add("clamp")
    if level[winner] != lw:
        seen.add("winner changes level")
    if any(j != winner and level[j] != model.level[j] and level[j] == lw for j in range(n)):
        seen.add("change into the winner's level")


async def run_unit(dut: Any, unit: int) -> None:
    params = sim.parameters()
    n = params["N"]
    pass_w = params["PASS_W"]
    data_bytes = int(os.environ[DATA_BYTES_ENV])
    assert pass_width(data_bytes) == pass_w
    inc_w = pass_w - 1
    decisions = int(os.environ.get(DECISIONS_ENV, DECISIONS))
    rng = random.Random(cocotb.RANDOM_SEED * 4 + unit)

    model = Arbiter(n, pass_w)
    stim = Stimulus(rng, n, unit, data_bytes)
    seen: set[str] = set()

    dut.eligible.value = 0
    dut.level.value = 0
    dut.inc.value = 0
    dut.can_commit.value = 0
    await sim.start(dut)

    # The run opens with a solo phase long enough for one pass to wrap even
    # in request cost (increment 255), then changes phase at random.
    solo_cycles = int(1.2 * (1 << pass_w) / (255 * 0.85))
    stim.solo_phase()
    phase_end = solo_cycles
    granted = 0
    cycle = 0
    while cycle <= solo_cycles or granted < decisions:
        if cycle == phase_end:
            if cycle == solo_cycles:
                granted = 0  # decisions are counted after the solo phase
            stim.new_phase()
            phase_end = cycle + rng.randint(500, 5000)
        eligible, level, inc, can_commit = stim.cycle()
        dut.eligible.value = pack([int(e) for e in eligible], 1)
        dut.level.value = pack(level, 2)
        dut.inc.value = pack(inc, inc_w)
        dut.can_commit.value = int(can_commit)

        # Mid-cycle: the registers hold the state after the last edge, and
        # the grant has settled for this cycle's inputs.
        await FallingEdge(dut.aclk)
        offsets = unpack(int(dut.off_q.value), inc_w, n)
        expected = [model.offset(i) for i in range(n)]
        assert offsets == expected, (
            f"cycle {cycle}: offsets {offsets}, expected {expected}; passes {model.p}, "
            f"virtual times {model.v}, levels {model.level}"
        )
        want = model.select(eligible, can_commit)
        got_word = int(dut.grant.value)
        got = got_word.bit_length() - 1 if got_word else None
        assert got_word & (got_word - 1) == 0 and got == want, (
            f"cycle {cycle}: grant {got_word:#x}, expected manager {want}; eligible {eligible}, "
            f"can_commit {can_commit}, levels {model.level}, passes {model.p}, "
            f"virtual times {model.v}, rr {model.rr}"
        )
        note(seen, model, eligible, level, want)

        await RisingEdge(dut.aclk)
        p_before, level_before = list(model.p), list(model.level)
        model.step(eligible, level, inc, can_commit)
        if want is not None:
            granted += 1
            stim.granted(want)
            if model.p[want] < p_before[want] and level[want] == level_before[want]:
                seen.add("pass wraps")
        cycle += 1

    wanted = {
        "level change",
        "back-pressure",
        "priority",
        "round-robin tie",
        "clamp",
        "winner changes level",
        "change into the winner's level",
        "pass wraps",
    }
    assert wanted <= seen, f"{COST_NAMES[unit]}: not reached: {sorted(wanted - seen)}"
    dut._log.info("%s cost: %d decisions in %d cycles", COST_NAMES[unit], granted, cycle)


# About 1.2 cycles per decision; 10^6 decisions are 12 ms of simulated time.
@cocotb.test(timeout_time=200, timeout_unit="ms")
async def random_request_cost(dut: Any) -> None:
    await run_unit(dut, COST_REQUEST)


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def random_beat_cost(dut: Any) -> None:
    await run_unit(dut, COST_BEAT)


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def random_byte_cost(dut: Any) -> None:
    await run_unit(dut, COST_BYTE)


def run(n: int, data_bytes: int, decisions: int) -> None:
    runner.run(
        toplevel="tb_msch_arbiter",
        test_module="verif.tests.unit.test_msch_arbiter",
        sources=[runner.ROOT / "verif" / "tb" / "hdl" / "tb_msch_arbiter.sv"],
        parameters={"N": n, "PASS_W": pass_width(data_bytes)},
        extra_env={DATA_BYTES_ENV: str(data_bytes), DECISIONS_ENV: str(decisions)},
    )


# (N, data bytes per beat): the default; N not a power of two on the narrowest
# bus; the smallest N; the largest N on the widest bus.
SETS = [(4, 16), (3, 4), (2, 4), (16, 64)]


@pytest.mark.req("FR-14", "FR-15", "FR-16", "FR-17", "NFR-5")
@pytest.mark.parametrize(("n", "data_bytes"), SETS, ids=[f"n{n}-db{db}" for n, db in SETS])
def test_t_u_2_arbiter(n: int, data_bytes: int) -> None:
    run(n, data_bytes, DECISIONS)


@pytest.mark.full
@pytest.mark.req("FR-14", "FR-15", "FR-16", "FR-17", "NFR-5")
def test_t_u_2_arbiter_million() -> None:
    run(4, 16, DECISIONS_FULL)
