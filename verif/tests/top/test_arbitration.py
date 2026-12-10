# Copyright (c) 2026 The MemScheduler authors
#
# Arbitration and configuration under traffic, on the own
# manager models. Every test runs the ArbitrationObserver: in every cycle it
# reads each direction's eligibility, can-commit and grant, the heads'
# AxLEN and AxSIZE and the configuration from the core, steps the reference
# model (verif/tb/models/arbiter.py) with them, and requires the same grant;
# it also requires the core's pass increment of every eligible head to be
# the model's cost × stride.
#   T-ARB-1  Every manager saturates both directions against an ideal
#            downstream: reads and writes commit in the same cycle, and
#            downstream AR and AW handshakes coincide (FR-13).
#   T-ARB-2  Random traffic against a random downstream while levels,
#            strides and both cost units change at random: the grant order
#            matches the model in every cycle (FR-14, FR-15).
#   T-ARB-3  Request cost, equal strides, bursts of random length: in every
#            spell in which all managers stay eligible, service is exactly
#            cyclic in index order after the first round.
#   T-ARB-4  Manager 0 at level 3 and manager 1 at level 0 both saturate
#            reads. Uncapped, level 0 gets nothing while level 3 is eligible,
#            and, with telemetry, manager 0 never waits on arbitration; level
#            3 takes at least 85 % of the commits (it may wait on its own R
#            credits where the read buffer is small). With a token bucket on
#            manager 0 set by the helper library, manager 0 is held to the
#            bucket's rate and manager 1 receives the rest of the commit
#            capacity (FR-14, FR-10).
#   T-CTL-3  Random writes to every configuration register that changes
#            behaviour (levels, strides, cost units, outstanding caps, token
#            buckets, refill period, write gating, admission) during random
#            traffic: the scoreboard and reference memory stay clean, the
#            grant order matches the model throughout, and the traffic
#            completes once the configuration is permissive again (FR-17).
# Requirements: FR-10, FR-13, FR-14, FR-15, FR-17

from __future__ import annotations

import random
from collections.abc import Sequence
from typing import Any

import cocotb
import pytest
from cocotb.task import Task
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from memscheduler import helpers
from verif.tb import sim, telemetry, top
from verif.tb.models.arbiter import Arbiter, pass_inc, pass_width
from verif.tb.models.downstream import INCR, Profile
from verif.tb.monitors.axi import Handshake, PortMonitor, Request
from verif.tb.settings import permissive, write_any_setting, write_arbitration_setting
from verif.tb.top import TopBench
from verif.tb.traffic import make_read, make_write
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_arbitration"
DIRECTIONS = ("ar", "aw")

# Field widths of msch_pkg's packed structures, most significant first.
MGR_CFG_FIELDS = (
    ("enable", 1), ("prio", 2), ("stride", 8), ("wgate_en", 1), ("qos_ovr_en", 1),
    ("qos_ovr_value", 4), ("rd", 49), ("wr", 49),
)  # fmt: skip
GLB_CFG_FIELDS = (("enable", 1), ("rd_cost", 2), ("wr_cost", 2), ("reg_period", 16))
# The low end of msch_core's address descriptor, least significant first;
# ADDR_WIDTH + S_ID_WIDTH bits of address and ID sit above it.
DESC_LOW_FIELDS = (
    ("qos", 4), ("prot", 3), ("cache", 4), ("lock", 1), ("burst", 2), ("size", 3), ("len", 8),
)  # fmt: skip


def unpack_struct(word: int, fields: Sequence[tuple[str, int]]) -> dict[str, int]:
    """A packed structure's fields, from `fields` listed most significant first."""
    values = {}
    for name, width in reversed(fields):
        values[name] = word & ((1 << width) - 1)
        word >>= width
    return values


def struct_width(fields: Sequence[tuple[str, int]]) -> int:
    return sum(width for _, width in fields)


def bits(word: int, count: int) -> list[bool]:
    return [bool(word >> i & 1) for i in range(count)]


class ArbitrationObserver:
    """Both arbiters against the reference model, every cycle (see the header)."""

    def __init__(self, bench: TopBench, record: bool = False) -> None:
        self.bench = bench
        self.core = bench.dut.u_dut.u_core
        self.n = bench.n
        self.data_bytes = bench.bus_bytes
        self.pass_w = pass_width(self.data_bytes)
        self.desc_w = bench.cfg["ADDR_WIDTH"] + bench.s_id_width + struct_width(DESC_LOW_FIELDS)
        self.models = {ch: Arbiter(self.n, self.pass_w) for ch in DIRECTIONS}
        self.record = record
        # Per direction, per cycle when recording: (eligible mask, granted manager or None).
        self.history: dict[str, list[tuple[int, int | None]]] = {ch: [] for ch in DIRECTIONS}
        self.decisions = dict.fromkeys(DIRECTIONS, 0)
        self.both = 0  # cycles in which both directions commit
        self.cycles = 0
        self.units_seen: dict[str, set[int]] = {ch: set() for ch in DIRECTIONS}
        self.priority_wins = 0  # a grant while a lower level was eligible
        self.level_changes = 0
        self._task: Task[None] | None = None
        self._check_widths()

    def _check_widths(self) -> None:
        widths = {
            "mgr_cfg": self.n * struct_width(MGR_CFG_FIELDS),
            "glb_cfg": struct_width(GLB_CFG_FIELDS),
            "ar_head": self.n * self.desc_w,
            "ar_inc": self.n * (self.pass_w - 1),
            "mgr_level": self.n * 2,
        }
        for name, width in widths.items():
            actual = len(getattr(self.core, name).value)
            assert actual == width, f"u_core.{name} is {actual} bits, the observer expects {width}"

    def start(self) -> None:
        self._task = cocotb.start_soon(self._run())

    async def _run(self) -> None:
        clock, reset_n = self.bench.dut.aclk, self.bench.dut.aresetn
        while True:
            await FallingEdge(clock)
            await ReadOnly()
            if not int(reset_n.value):
                self.models = {ch: Arbiter(self.n, self.pass_w) for ch in DIRECTIONS}
                continue
            self._sample()

    def _sample(self) -> None:
        core, n = self.core, self.n
        self.cycles += 1
        mgr_word = int(core.mgr_cfg.value)
        width = struct_width(MGR_CFG_FIELDS)
        mgr = [unpack_struct(mgr_word >> (i * width), MGR_CFG_FIELDS) for i in range(n)]
        glb = unpack_struct(int(core.glb_cfg.value), GLB_CFG_FIELDS)
        level_word = int(core.mgr_level.value)
        level = [(level_word >> (2 * i)) & 3 for i in range(n)]
        assert level == [m["prio"] for m in mgr], "the arbiters' levels are not MGR_CTRL.PRIO"
        units = {"ar": glb["rd_cost"], "aw": glb["wr_cost"]}
        inc_w = self.pass_w - 1

        committed = 0
        for ch in DIRECTIONS:
            model = self.models[ch]
            if level != model.level:
                self.level_changes += 1
            eligible = bits(int(getattr(core, f"{ch}_eligible").value), n)
            can_commit = bool(int(getattr(core, f"{ch}_can_commit").value))
            grant_word = int(getattr(core, f"{ch}_grant").value)
            head_word = int(getattr(core, f"{ch}_head").value)
            core_inc_word = int(getattr(core, f"{ch}_inc").value)
            self.units_seen[ch].add(units[ch])

            inc = []
            for i in range(n):
                head = unpack_struct(head_word >> (i * self.desc_w), DESC_LOW_FIELDS[::-1])
                value = pass_inc(
                    units[ch], mgr[i]["stride"], head["len"], head["size"], self.data_bytes
                )
                inc.append(value)
                core_inc = (core_inc_word >> (i * inc_w)) & ((1 << inc_w) - 1)
                assert not eligible[i] or core_inc == value, (
                    f"{ch} manager {i}: pass increment {core_inc}, expected {value} (unit "
                    f"{units[ch]}, stride {mgr[i]['stride']}, AxLEN {head['len']}, AxSIZE "
                    f"{head['size']})"
                )

            want = model.select(eligible, can_commit)
            got = grant_word.bit_length() - 1 if grant_word else None
            assert grant_word & (grant_word - 1) == 0 and got == want, (
                f"{ch} cycle {self.cycles}: grant {grant_word:#x}, model grants {want}; "
                f"eligible {eligible}, can_commit {can_commit}, levels {model.level}, "
                f"passes {model.p}, virtual times {model.v}, rr {model.rr}, increments {inc}"
            )
            if want is not None:
                self.decisions[ch] += 1
                committed += 1
                if any(eligible[j] and model.level[j] < model.level[want] for j in range(n)):
                    self.priority_wins += 1
            if self.record:
                mask = sum(1 << i for i in range(n) if eligible[i])
                self.history[ch].append((mask, want))
            model.step(eligible, level, inc, can_commit)
        if committed == 2:
            self.both += 1


def full_size(bench: TopBench) -> int:
    return bench.bus_bytes.bit_length() - 1


def submit(
    bench: TopBench, rng: random.Random, m: int, write: bool, length: int, size: int, k: int
) -> None:
    """A transaction for manager `m` at the start of page `k % 64` of its region."""
    address = bench.region(m) + (k % 64) * 0x1000
    ident = rng.randrange(1 << bench.s_id_width)
    if write:
        txn = make_write(rng, ident, address, length, size, INCR, bench.bus_bytes)
    else:
        txn = make_read(ident, address, length, size, INCR)
    bench.managers[m].submit(txn)


# --- T-ARB-1 -------------------------------------------------------------------


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def arb_1_read_and_write_together(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, own_managers=True)  # ideal downstream
    observer = ArbitrationObserver(bench)
    request_cycles: dict[str, set[int]] = {ch: set() for ch in DIRECTIONS}

    def handshakes(channel: str, item: Handshake) -> None:
        if isinstance(item, Request):
            request_cycles[channel].add(item.cycle)

    bench.sampler.add(dut, "m_axi", PortMonitor(handshakes))
    await bench.start()
    observer.start()
    size = full_size(bench)
    per_manager = 150
    for k in range(per_manager):
        for m in range(bench.n):
            submit(bench, rng, m, False, 0, size, k)
            submit(bench, rng, m, True, 0, size, k)
    await bench.drain()
    coincident = len(request_cycles["ar"] & request_cycles["aw"])
    cocotb.log.info(
        "%d cycles: %d reads, %d writes committed; both in %d cycles; %d coincident "
        "AR and AW handshakes",
        observer.cycles, observer.decisions["ar"], observer.decisions["aw"], observer.both,
        coincident,
    )  # fmt: skip
    total = per_manager * bench.n
    assert observer.decisions == {"ar": total, "aw": total}
    # The observer has already required a grant in each direction whenever
    # that direction could commit, whatever the other did; these counts show
    # that the coincidence was exercised. CFG-MIN, with one transaction open
    # per direction and manager, reaches about 40 %; CFG-DEF all.
    assert observer.both >= total // 4, "reads and writes seldom commit in the same cycle"
    assert coincident >= total // 4, "AR and AW seldom leave in the same cycle"


# --- T-ARB-2 and T-CTL-3 --------------------------------------------------------


def random_downstream(rng: random.Random) -> Profile:
    def ready() -> float:
        return rng.choice((1.0, 0.9, 0.6, 0.3))

    return Profile(
        "random",
        read_latency=rng.randint(1, 8),
        write_latency=rng.randint(1, 8),
        ar_ready=ready(),
        aw_ready=ready(),
        w_ready=ready(),
        r_valid=ready(),
        b_valid=ready(),
        max_reads=rng.choice((8, 32)),
        max_writes=rng.choice((8, 32)),
        jitter=rng.choice((0, 4)),
        reorder=rng.random() < 0.5,
    )


async def traffic_with_changes(dut: Any, transactions: int, every_register: bool) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    profile = random_downstream(rng)
    bench = TopBench(dut, rng, profile=profile, own_managers=True)
    observer = ArbitrationObserver(bench)
    await bench.start()
    observer.start()
    mix = Mix(reads=0.5, max_len=rng.choice((3, 15)), open=8, addr_delays=(0, 0, 4))
    workload = Workload(bench, rng, mix)
    traffic = cocotb.start_soon(workload.run(per_manager=-(-transactions // bench.n)))
    writes = 0
    while not traffic.done():
        if every_register:
            await write_any_setting(bench, rng)
        else:
            await write_arbitration_setting(bench, rng)
        writes += 1
        await ClockCycles(dut.aclk, rng.randint(20, 300))
        if every_register and writes % 8 == 0:
            await permissive(bench)  # let stopped managers move on
    await permissive(bench)
    await bench.drain()
    cocotb.log.info(
        "%s; %d configuration writes; %d cycles: %d reads and %d writes committed, %d level "
        "changes, %d grants over an eligible lower level; cost units seen %s",
        profile, writes, observer.cycles, observer.decisions["ar"], observer.decisions["aw"],
        observer.level_changes, observer.priority_wins, observer.units_seen,
    )  # fmt: skip
    assert observer.level_changes > 0 and observer.priority_wins > 0
    if not every_register:  # T-ARB-2 writes cost units three times as often
        for ch in DIRECTIONS:
            assert {0, 1, 2} <= observer.units_seen[ch], f"cost units seen {observer.units_seen}"


@cocotb.test(timeout_time=300, timeout_unit="ms")
async def arb_2_grant_order(dut: Any) -> None:
    await traffic_with_changes(dut, 3000, every_register=False)


@cocotb.test(timeout_time=300, timeout_unit="ms")
async def ctl_3_random_configuration(dut: Any) -> None:
    await traffic_with_changes(dut, 3000, every_register=True)


# --- T-ARB-3 -------------------------------------------------------------------


def cyclic_checked(history: list[tuple[int, int | None]], n: int) -> int:
    """Check that, within every spell in which all n managers stay eligible,
    the grants after the first n are in cyclic index order. Returns
    the number of grants checked."""
    everyone = (1 << n) - 1
    checked = 0
    spell: list[int] = []
    for mask, granted in history:
        if mask != everyone:
            spell = []
            continue
        if granted is None:
            continue
        if len(spell) >= n:
            assert granted == (spell[-1] + 1) % n, (
                f"not cyclic: {granted} after {spell[-1]} (spell so far {spell[-2 * n :]})"
            )
            checked += 1
        spell.append(granted)
    return checked


@cocotb.test(timeout_time=50, timeout_unit="ms")
async def arb_3_request_cost_round_robin(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    # Slow address acceptance makes the commit slot the bottleneck, so every
    # manager's head stays eligible; bursts are short enough (at most 4 beats
    # at a quarter of a commit per cycle) that R and W data never back up.
    profile = Profile("slow_addresses", ar_ready=0.25, aw_ready=0.25, max_reads=64, max_writes=64)
    bench = TopBench(dut, rng, profile=profile, own_managers=True)
    observer = ArbitrationObserver(bench, record=True)
    await bench.start()
    observer.start()
    await bench.csr.update("ctrl", rd_cost=0, wr_cost=0)  # request cost; strides stay 16
    size = full_size(bench)
    for k in range(240):
        for m in range(bench.n):
            submit(bench, rng, m, False, rng.randrange(4), rng.randrange(size + 1), k)
            submit(bench, rng, m, True, rng.randrange(2), size, k)
    await bench.drain()
    for ch in DIRECTIONS:
        checked = cyclic_checked(observer.history[ch], bench.n)
        cocotb.log.info("%s: %d grants checked cyclic", ch, checked)
        assert checked >= 100 * bench.n, f"{ch}: only {checked} grants in all-eligible spells"


# --- T-ARB-4 -------------------------------------------------------------------

PHASE = 12_000  # cycles in each phase
CAPACITY = 0.25  # commits per cycle: the downstream's ARREADY probability
CAPPED_SHARE = 0.4  # manager 0's share of the capacity under its token bucket


@cocotb.test(timeout_time=100, timeout_unit="ms")
async def arb_4_priority_and_cap(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    profile = Profile("slow_addresses", ar_ready=CAPACITY, max_reads=64)
    bench = TopBench(dut, rng, profile=profile, own_managers=True)
    observer = ArbitrationObserver(bench, record=True)
    await bench.start()
    observer.start()
    csr = bench.csr
    await csr.update("mgr_ctrl", 0, prio=3)

    # Two-beat reads of the full width, so that R data (half a beat per cycle)
    # never backs up; enough of them to keep both managers busy throughout.
    size = full_size(bench)
    request_bytes = 2 * bench.bus_bytes
    # Manager 0 takes all the capacity in the first phase and its share in
    # the second; manager 1 at most all of it in the second. 20 % spare.
    submitted0 = int(1.2 * PHASE * CAPACITY * (1 + CAPPED_SHARE))
    for k in range(submitted0):
        submit(bench, rng, 0, False, 1, size, k)
    for k in range(int(1.2 * PHASE * CAPACITY)):
        submit(bench, rng, 1, False, 1, size, k)

    # Uncapped: level 0 starves. Telemetry, cleared now and read at the end
    # of the phase, shows whether manager 0 ever waited on arbitration.
    with_telemetry = bool(bench.cfg["TELEMETRY_EN"])
    if with_telemetry:
        await telemetry.take(dut, csr, clear=True)
    await ClockCycles(dut.aclk, PHASE)
    start = len(observer.history["ar"])
    if with_telemetry:
        await telemetry.take(dut, csr)
        # Manager 0's read STALL_ARB only. The whole snapshot takes thousands
        # of cycles to read with 16 managers, and manager 0, still uncapped,
        # would use up its requests in them.
        low = await csr.read("rd_stall_arb_lo", 0)
        level3_stall_arb = (await csr.read("rd_stall_arb_hi", 0)) << 32 | low

    # Capped with the helper library: CAPPED_SHARE of the capacity, in bytes
    # per second at the bench clock.
    clock_hz = 1e9 / sim.CLOCK_PERIOD_NS
    bandwidth = CAPPED_SHARE * CAPACITY * request_bytes * clock_hz
    plan = helpers.buckets([bandwidth], clock_hz, request_bytes)
    bucket = plan.buckets[0]
    await csr.update("reg_period", period=plan.reg_period)
    await csr.update("rd_tb_rate", 0, rate=bucket.rate)
    await csr.update("rd_tb_cap", 0, cap=bucket.cap)
    await csr.update("mgr_ctrl", 0, rd_tb_en=1)
    settle = len(observer.history["ar"])
    await ClockCycles(dut.aclk, PHASE)
    end = len(observer.history["ar"])

    await csr.update("mgr_ctrl", 0, rd_tb_en=0)
    await bench.drain()

    uncapped = observer.history["ar"][:start]
    starved = [g for mask, g in uncapped if g == 1 and mask & 1]
    level0 = sum(1 for _, g in uncapped if g == 1)
    level3 = sum(1 for _, g in uncapped if g == 0)
    # FR-14 exactly: level 0 commits only in cycles where level 3 is not
    # eligible, which happens when manager 0 waits on its own limits (its R
    # credits on a small read buffer, CFG-NPOT), never on arbitration.
    assert not starved, "level 0 was served while level 3 was eligible"
    if with_telemetry:
        assert level3_stall_arb == 0, (
            f"manager 0 at level 3 waited {level3_stall_arb} cycles on arbitration"
        )
    # The phase really contended: level 3 had nearly all the commits.
    assert level3 >= 0.85 * (level0 + level3), f"level 3 got only {level3} of {level0 + level3}"

    # The capped phase is meaningful only if manager 0 still had requests
    # waiting at its end.
    granted0 = sum(1 for _, g in observer.history["ar"][:end] if g == 0)
    assert granted0 < submitted0, "manager 0 ran out of requests before the capped phase ended"
    capped = observer.history["ar"][settle + 500 : end]  # past the initial burst of CAP
    cycles = len(capped)
    rate0 = sum(1 for _, g in capped if g == 0) / cycles
    rate1 = sum(1 for _, g in capped if g == 1) / cycles
    target0 = bucket.rate / plan.reg_period / request_bytes
    predicted1 = CAPACITY - target0
    cocotb.log.info(
        "uncapped: level 3 %d, level 0 %d commits; capped (REG_PERIOD %d, RATE %d, CAP %d): "
        "manager 0 %.4f/cycle (bucket %.4f), manager 1 %.4f/cycle (predicted %.4f)",
        level3, level0, plan.reg_period, bucket.rate, bucket.cap, rate0, target0, rate1,
        predicted1,
    )  # fmt: skip
    assert abs(rate0 / target0 - 1) <= 0.03, f"manager 0 at {rate0:.4f}, bucket {target0:.4f}"
    assert abs(rate1 / predicted1 - 1) <= 0.08, f"manager 1 at {rate1:.4f}, not {predicted1:.4f}"


# --- pytest --------------------------------------------------------------------


@pytest.mark.req("FR-13")
@pytest.mark.parametrize("config", top.configs())
def test_t_arb_1_read_and_write_together(config: str) -> None:
    top.run(MODULE, "arb_1_read_and_write_together", config)


@pytest.mark.req("FR-14", "FR-15")
@pytest.mark.parametrize("config", top.configs())
def test_t_arb_2_grant_order(config: str) -> None:
    top.run(MODULE, "arb_2_grant_order", config)


# T-ARB-3 and T-ARB-4 need managers that keep their heads eligible while they
# wait. On CFG-MIN a manager has one read and one write open at most, so it
# cannot; T-ARB-2 checks the same policy there, cycle by cycle.
DEEP_CONFIGS = top.configs(("CFG-DEF", "CFG-NPOT", "CFG-MAX"))


@pytest.mark.req("FR-15")
@pytest.mark.parametrize("config", DEEP_CONFIGS)
def test_t_arb_3_request_cost_round_robin(config: str) -> None:
    top.run(MODULE, "arb_3_request_cost_round_robin", config)


@pytest.mark.req("FR-14", "FR-10")
@pytest.mark.parametrize("config", DEEP_CONFIGS)
def test_t_arb_4_priority_and_cap(config: str) -> None:
    top.run(MODULE, "arb_4_priority_and_cap", config)


@pytest.mark.req("FR-17")
@pytest.mark.parametrize("config", top.configs())
def test_t_ctl_3_random_configuration(config: str) -> None:
    top.run(MODULE, "ctl_3_random_configuration", config)
