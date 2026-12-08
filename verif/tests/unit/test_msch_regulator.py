# Copyright (c) 2026 The MemScheduler authors
#
# T-U-3: msch_regulator against the reference model, cycle by cycle, under
# random configuration and traffic: outstanding count and cap, B slots, R
# credits for normal and oversized bursts, the token bucket and the stall
# cause. Commits are granted only where the model says the head is eligible,
# as the arbiter does, and responses come from a model of a legal system. In
# buffered read mode that model also checks the point of the credits: a beat
# of a normal burst always finds space in the read-data buffer (RSP-2).
# Requirements: FR-9, FR-10, FR-18, FR-19, NFR-6

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass, replace
from typing import Any

import cocotb
import pytest
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from verif.tb import runner, sim
from verif.tb.models.regulator import STALL_NAMES, Config, Inputs, Regulator

CYCLES = 20_000
BYTES_W = 13
BYTES_MAX = 1 << (BYTES_W - 1)


@dataclass
class Burst:
    beats: int
    arrived: int = 0
    delivered: int = 0


class Responses:
    """Completions a legal system can produce for the commits so far.

    Writes: a B for a committed write (done), then its delivery upstream.
    Buffered reads: the oldest burst's beats arrive in order into the read
    buffer, the last one counting as done; beats leave the buffer upstream in
    the same order. Cut-through reads: a completion for an outstanding read."""

    def __init__(self, write: bool, depth: int) -> None:
        self.write = write
        self.depth = depth
        self.owed = 0  # committed, not yet done
        self.waiting = 0  # writes: done, not yet delivered
        self.bursts: deque[Burst] = deque()

    def buffered(self) -> int:
        return sum(b.arrived - b.delivered for b in self.bursts)

    def choose(self, rng: random.Random) -> tuple[bool, bool, bool, Burst | None, Burst | None]:
        """(done, deliver, deliver_beat, arriving burst, delivering burst) for one cycle."""
        if self.write or self.depth == 0:
            done = self.owed > 0 and rng.random() < 0.3
            deliver = self.write and self.waiting > 0 and rng.random() < 0.5
            return done, deliver, False, None, None

        arriving = next((b for b in self.bursts if b.arrived < b.beats), None)
        if arriving is not None and rng.random() < 0.6:
            normal = arriving.beats <= self.depth
            room = self.buffered() < self.depth
            if normal:
                assert room, "a beat of a normal burst found the read buffer full (RSP-2)"
            if not room:
                arriving = None  # an oversized burst waits: flow control
        else:
            arriving = None
        done = arriving is not None and arriving.arrived + 1 == arriving.beats

        delivering = next((b for b in self.bursts if b.delivered < b.arrived), None)
        if delivering is not None and rng.random() >= 0.5:
            delivering = None
        deliver_beat = delivering is not None
        deliver = deliver_beat and delivering.delivered + 1 == delivering.beats
        return done, deliver, deliver_beat, arriving, delivering

    def apply(self, commit_beats: int | None, chosen: tuple[bool, bool, bool, Any, Any]) -> None:
        done, deliver, _, arriving, delivering = chosen
        self.owed += (commit_beats is not None) - int(done)
        if self.write:
            self.waiting += int(done) - int(deliver)
        if arriving is not None:
            arriving.arrived += 1
        if delivering is not None:
            delivering.delivered += 1
            if delivering.delivered == delivering.beats:
                assert self.bursts[0] is delivering
                self.bursts.popleft()
        if commit_beats is not None and not self.write and self.depth:
            self.bursts.append(Burst(commit_beats))


def random_config(rng: random.Random, max_outstanding: int) -> Config:
    return Config(
        limit=rng.choice([0, 1, max_outstanding, max_outstanding + 1, 255, rng.randrange(256)]),
        tb_en=rng.random() < 0.6,
        tb_rate=rng.choice([0, 1, 64, 1000, 0xFFFF, rng.randrange(1 << 16)]),
        tb_cap=rng.choice([0, 1, 4096, 20_000, (1 << 24) - 1, rng.randrange(1 << 24)]),
    )


def random_beats(rng: random.Random, depth: int) -> int:
    choices = [1, 2, 4, 16, 256, rng.randint(1, 256)]
    if depth:
        choices += [depth, depth + 1]
    return rng.choice(choices)


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def against_model(dut: Any) -> None:
    params = sim.parameters()
    write = bool(params["WRITE"])
    max_outstanding = params["MAX_OUTSTANDING"]
    depth = 0 if write else params["R_BUF_DEPTH"]
    rng = random.Random(cocotb.RANDOM_SEED)

    model = Regulator(write, max_outstanding, depth)
    env = Responses(write, depth)
    cfg = Config()
    seen: set[str] = set()

    def drive(c: Config, i: Inputs) -> None:
        dut.cfg_limit.value = c.limit
        dut.cfg_tb_en.value = int(c.tb_en)
        dut.cfg_tb_rate.value = c.tb_rate
        dut.cfg_tb_cap.value = c.tb_cap
        for name in (
            "tick",
            "head_valid",
            "gate_ok",
            "can_commit",
            "commit",
            "done",
            "deliver",
            "deliver_beat",
        ):
            getattr(dut, name).value = int(getattr(i, name))
        dut.head_beats.value = i.head_beats
        dut.head_bytes.value = i.head_bytes

    drive(cfg, Inputs())
    await sim.start(dut)

    head: tuple[int, int] | None = None
    for cycle in range(CYCLES):
        await FallingEdge(dut.aclk)
        if cycle % 400 == 0:
            cfg = random_config(rng, max_outstanding)
        if head is None and rng.random() < 0.7:
            head = (random_beats(rng, depth), rng.randint(1, BYTES_MAX))
        chosen = env.choose(rng)
        done, deliver, deliver_beat, _, _ = chosen
        inputs = Inputs(
            tick=rng.random() < 0.05,
            head_valid=head is not None,
            head_beats=head[0] if head else rng.randint(1, 256),
            head_bytes=head[1] if head else rng.randrange(BYTES_MAX + 1),
            gate_ok=rng.random() < 0.7,
            can_commit=rng.random() < 0.8,
            done=done,
            deliver=deliver,
            deliver_beat=deliver_beat,
        )
        # The arbiter grants only an eligible head, and only when the issue
        # register can accept.
        eligible = model.outputs(cfg, inputs).eligible
        inputs.commit = eligible and inputs.can_commit and rng.random() < 0.7
        expected = model.outputs(cfg, inputs)
        drive(cfg, inputs)

        await ReadOnly()
        got = (
            bool(dut.eligible.value),
            int(dut.stall.value),
            int(dut.outstanding.value),
            dut.tb_level.value.to_signed(),
        )
        want = (expected.eligible, expected.stall, expected.outstanding, expected.tb_level)
        assert got == want, (
            f"cycle {cycle}: (eligible, stall, outstanding, tb_level) = {got}, expected {want} "
            f"(stall {STALL_NAMES[got[1]]} vs {STALL_NAMES[want[1]]}); state {vars(model)}, "
            f"inputs {inputs}, config {cfg}"
        )
        note(seen, model, cfg, inputs, expected)

        await RisingEdge(dut.aclk)
        model.step(cfg, replace(inputs))
        env.apply(inputs.head_beats if inputs.commit else None, chosen)
        if inputs.commit:
            head = None

    wanted = {"DOWN", "LIMIT", "BUDGET", "ARB", "cap reached", "bucket in debt", "commit"}
    if write:
        wanted |= {"WDATA", "no B slot"}
    elif depth:
        wanted |= {"oversized commit", "credits exhausted"}
    assert wanted <= seen, f"not reached: {sorted(wanted - seen)}"


def note(seen: set[str], model: Regulator, cfg: Config, i: Inputs, out: Any) -> None:
    seen.add(STALL_NAMES[out.stall])
    if i.commit:
        seen.add("commit")
        if not model.write and model.depth and i.head_beats > model.depth:
            seen.add("oversized commit")
    if model.o == min(cfg.limit, model.max) and model.o > 0:
        seen.add("cap reached")
    if model.t < 0:
        seen.add("bucket in debt")
    if model.write and model.k == 0:
        seen.add("no B slot")
    if not model.write and model.depth and model.c == 0 and not model.x:
        seen.add("credits exhausted")


@pytest.mark.req("FR-9", "FR-10", "FR-18", "FR-19", "NFR-6")
@pytest.mark.parametrize(
    ("write", "max_outstanding", "r_buf_depth"),
    [(0, 3, 4), (0, 1, 2), (0, 5, 0), (1, 3, 0), (1, 1, 0)],
    ids=["read-buffered", "read-buffered-min", "read-cut-through", "write", "write-min"],
)
def test_t_u_3_regulator(write: int, max_outstanding: int, r_buf_depth: int) -> None:
    runner.run(
        toplevel="tb_msch_regulator",
        test_module="verif.tests.unit.test_msch_regulator",
        sources=[runner.ROOT / "verif" / "tb" / "hdl" / "tb_msch_regulator.sv"],
        parameters={
            "WRITE": write,
            "MAX_OUTSTANDING": max_outstanding,
            "R_BUF_DEPTH": r_buf_depth,
            "BYTES_W": BYTES_W,
        },
    )
