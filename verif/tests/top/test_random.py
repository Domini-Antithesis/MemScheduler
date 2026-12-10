# Copyright (c) 2026 The MemScheduler authors
#
# T-RND-1: constrained-random traffic from every manager against a randomly
# behaving downstream. The seed chooses the downstream profile
# (latencies, jitter, back-pressure, limits, reordering, interleaving,
# AWREADY after WVALID, error responses), each manager's RREADY and BREADY
# patterns and W gaps, and the traffic mix (read share, IDs, burst classes,
# AW/W skew, transactions open), and the register configuration: a random
# start, then random writes to every register that changes behaviour while
# the traffic runs (levels, strides, cost units, caps, token buckets, the
# refill period, gating, admission), as in T-CTL-3. The scoreboard checks
# every transaction, the reference memory every read, the protocol checkers
# every port and T-TEL-1 the telemetry.
# T-RND-2: the same with faults. Error responses are more frequent; the
# downstream also sends R and B responses for the last manager, which issues
# nothing, and, where N is not a power of two, responses with a prefix that
# names no manager; manager 0 sends wrong WLAST patterns. None may reach a
# manager, the rest of the traffic must be unaffected, and ERR_STATUS must
# show exactly the kinds of fault injected (FR-7, FR-21, FR-23).
# Seeds: the Full tier runs 20 of each test on every configuration, plus every
# seed pinned in verif/regressions/seeds.toml; the Quick tier runs T-RND-1's
# first seed on CFG-DEF; the Sign-off tier (make regress) adds 63 more of each
# on every configuration, 504 seed-runs.
# Requirements: FR-2, FR-3, FR-4, FR-5, FR-6, FR-7, FR-8, FR-18, FR-21, FR-23

from __future__ import annotations

import os
import random
import tomllib
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import cocotb
import pytest
from cocotb.triggers import ClockCycles

from memscheduler import regs
from verif.tb import top
from verif.tb.models.downstream import Profile
from verif.tb.models.upstream import always, random_ready
from verif.tb.settings import permissive, write_any_setting
from verif.tb.top import TopBench
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_random"
TRANSACTIONS = int(os.environ.get("MSCH_RND_TRANSACTIONS", 20_000))  # per seed
DRAIN_CYCLES = 100_000
FULL_SEEDS = range(1, 21)  # the Full tier's 20 seeds; the Quick tier runs the first
SIGNOFF_SEEDS = range(21, 84)  # the Sign-off tier's own seeds, at least 500 runs in all
SIGNOFF_RUNS = 500  # the Sign-off tier's minimum
PINNED_SEEDS = Path(__file__).resolve().parents[2] / "regressions" / "seeds.toml"


def random_profile(rng: random.Random) -> Profile:
    def ready() -> float:
        return rng.choice((1.0, 1.0, 0.9, 0.6, 0.3))

    interleave = rng.random() < 0.4
    return Profile(
        "random",
        read_latency=rng.randint(1, 12),
        write_latency=rng.randint(1, 12),
        ar_ready=ready(),
        aw_ready=ready(),
        w_ready=ready(),
        r_valid=ready(),
        b_valid=ready(),
        max_reads=rng.choice((2, 8, 32, 64)),
        max_writes=rng.choice((2, 8, 32, 64)),
        jitter=rng.choice((0, 4, 16)),
        reorder=interleave or rng.random() < 0.5,
        interleave=interleave,
        aw_after_w=rng.random() < 0.3,
        error_rate=rng.choice((0.0, 0.0, 0.0, 0.05)),
    )


def random_mix(rng: random.Random) -> Mix:
    skews = rng.choice(((0,), (0, 0, 1, 4), (0, 2, 8, 32)))
    return Mix(
        reads=rng.uniform(0.2, 0.8),
        ids=tuple(range(rng.randint(1, 4))),
        max_len=rng.choice((0, 3, 15, 63, 255)),
        open=rng.choice((1, 4, 8, 16)),
        addr_delays=skews,
        w_delays=rng.choice(((0,), skews)),
    )


class Faults:
    """T-RND-2's faults: what was injected, and the checks at the end."""

    def __init__(self, bench: TopBench, rng: random.Random) -> None:
        self.bench, self.rng = bench, rng
        self.quiet = bench.n - 1  # issues nothing, so any response for it is unexpected
        prefix_bits = max(1, (bench.n - 1).bit_length())  # msch_pkg::idx_width
        self.invalid = range(bench.n, 1 << prefix_bits)  # prefixes that name no manager
        self.injected: Counter[str] = Counter()

    def inject(self) -> None:
        bench, rng = self.bench, self.rng
        kinds = ["r_unexpected", "b_unexpected"]
        if self.invalid:
            kinds += ["r_id_invalid", "b_id_invalid"]
        kind = rng.choice(kinds)
        prefix = rng.choice(self.invalid) if "invalid" in kind else self.quiet
        dn_id = (prefix << bench.s_id_width) | rng.randrange(1 << bench.s_id_width)
        if kind.startswith("r"):
            beats = rng.randint(1, 4)
            bench.downstream.inject_read(dn_id, beats=beats)
            self.injected[kind] += beats
        else:
            bench.downstream.inject_write_response(dn_id)
            self.injected[kind] += 1

    async def check(self, workload: Workload) -> None:
        counts = self.bench.scoreboard.counts
        assert counts[self.quiet].dropped_r == self.injected["r_unexpected"]
        assert counts[self.quiet].dropped_b == self.injected["b_unexpected"]
        assert counts[0].wlast_faults == workload.wrong_wlast_beats
        assert all(c.wlast_faults == 0 for c in counts[1:])
        kinds = {kind for kind, n in self.injected.items() if n}
        if workload.wrong_wlast_beats:
            kinds.add("wlast_mismatch")
        field = regs.GLOBAL["err_status"].field
        expected = sum(field(kind).mask for kind in kinds)
        status = await self.bench.csr.read("err_status")
        assert status == expected, f"ERR_STATUS 0x{status:02X}, expected 0x{expected:02X}"


async def random_run(dut: Any, faulty: bool) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    profile = random_profile(rng)
    if faulty:
        profile = replace(profile, error_rate=rng.choice((0.02, 0.1)))
    mix = random_mix(rng)
    bench = TopBench(dut, rng, profile=profile, own_managers=True)
    for model in bench.managers:
        for name in ("rready", "bready"):
            chance = rng.choice((1.0, 1.0, 0.8, 0.4))
            setattr(
                model, name, always if chance == 1 else random_ready(chance, rng.getrandbits(32))
            )
        model.w_gap = rng.choice((0.0, 0.0, 0.1, 0.5))
    cocotb.log.info("chosen: %s; %s", profile, mix)
    await bench.start()
    for _ in range(rng.randint(0, 2 * bench.n)):
        await write_any_setting(bench, rng)
    faults = Faults(bench, rng) if faulty else None
    managers = list(range(bench.n - 1 if faulty else bench.n))
    workload = Workload(bench, rng, mix, wlast_faults={0: 0.1} if faulty else None)
    per_manager = -(-TRANSACTIONS // len(managers))
    traffic = cocotb.start_soon(workload.run(per_manager=per_manager, managers=managers))
    writes = 0
    while not traffic.done():
        await ClockCycles(dut.aclk, rng.randint(100, 3000))
        await write_any_setting(bench, rng)
        writes += 1
        if writes % 8 == 0:
            await permissive(bench)  # let capped and stopped managers move on
        if faults and rng.random() < 0.5:
            faults.inject()
    await permissive(bench)
    for _ in range(DRAIN_CYCLES):  # until the injected responses have been sent
        if bench.downstream.idle:
            break
        await ClockCycles(dut.aclk, 1)
    await bench.drain()
    if faults:
        await faults.check(workload)
    stats = bench.downstream.stats
    counts = bench.scoreboard.counts
    total = sum(c.reads + c.writes for c in counts)
    assert total >= TRANSACTIONS, f"only {total} transactions"
    cocotb.log.info(
        "%d transactions in %d cycles, %d configuration writes; %d reads checked, %d error "
        "responses; downstream: stalls %s, early bursts %d, reordered %d, interleaved beats %d; "
        "faults injected %s, wrong WLAST beats %d",
        total, bench.sampler.cycle, writes, workload.reads_checked, workload.errors,
        stats.stalls, stats.early_bursts, stats.reordered, stats.interleaved,
        dict(faults.injected) if faults else {}, workload.wrong_wlast_beats,
    )  # fmt: skip


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def rnd_1_random_traffic(dut: Any) -> None:
    await random_run(dut, faulty=False)


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def rnd_2_random_faults(dut: Any) -> None:
    await random_run(dut, faulty=True)


def pinned(test_id: str, path: Path = PINNED_SEEDS) -> list[int]:
    """The seeds pinned for `test_id` in verif/regressions/seeds.toml, each
    entry checked, so that a mistyped entry fails collection instead of
    silently running nothing."""
    entries = tomllib.loads(path.read_text(encoding="utf-8")).get("seed", [])
    found = []
    for entry in entries:
        if set(entry) != {"test", "seed", "defect", "found"}:
            raise ValueError(f"{path.name}: entry {entry} needs test, seed, defect and found")
        if entry["test"] not in ("T-RND-1", "T-RND-2"):
            raise ValueError(f"{path.name}: unknown test {entry['test']!r}")
        if not isinstance(entry["seed"], int) or entry["seed"] < 1:
            raise ValueError(f"{path.name}: seed {entry['seed']!r} is not a positive integer")
        if entry["test"] == test_id and entry["seed"] not in found:
            found.append(entry["seed"])
    return found


def seeds(test_id: str, quick: bool = True) -> list[Any]:
    """The Full tier's seeds, then the seeds pinned for `test_id`, then the
    Sign-off tier's own; the Quick tier runs the first, if `quick`. All but the
    first are a sweep, which make coverage leaves out. A pinned seed stays in
    the Full tier even where it is also a sign-off seed."""
    params: list[Any] = []
    extra = [s for s in pinned(test_id) if s not in FULL_SEEDS]
    signoff = [s for s in SIGNOFF_SEEDS if s not in extra]
    for seed in [*FULL_SEEDS, *extra, *signoff]:
        marks = [] if seed == 1 and quick else [pytest.mark.full]
        if seed > 1:
            marks.append(pytest.mark.sweep)
        if seed in signoff:
            marks.append(pytest.mark.signoff)
        params.append(pytest.param(seed, marks=marks) if marks else seed)
    return params


@pytest.mark.req("FR-2", "FR-3", "FR-4", "FR-5", "FR-6", "FR-8", "FR-18")
@pytest.mark.parametrize("seed", seeds("T-RND-1"))
@pytest.mark.parametrize("config", top.configs(second_seed=False))
def test_t_rnd_1_random_traffic(config: str, seed: int) -> None:
    top.run(MODULE, "rnd_1_random_traffic", config, seed=seed)


# The injected responses break the downstream protocol and manager 0 breaks
# its own, so those two ports have no checker here.
FAULTY = {"UNCHECKED_DOWNSTREAM": 1, "UNCHECKED_MANAGERS": 1}


@pytest.mark.req("FR-7", "FR-21", "FR-23")
@pytest.mark.parametrize("seed", seeds("T-RND-2", quick=False))
@pytest.mark.parametrize("config", top.configs(second_seed=False))
def test_t_rnd_2_random_faults(config: str, seed: int) -> None:
    top.run(MODULE, "rnd_2_random_faults", config, seed=seed, parameters=FAULTY)


def test_signoff_seed_runs() -> None:
    """The Sign-off tier's own seeds of T-RND-1 and T-RND-2 on every
    configuration make at least the 500 seed-runs it requires, apart
    from the Full tier's. Without a simulator."""
    assert not set(SIGNOFF_SEEDS) & set(FULL_SEEDS)
    runs = 0
    for test_id, quick in (("T-RND-1", True), ("T-RND-2", False)):
        own = [
            p
            for p in seeds(test_id, quick)
            if not isinstance(p, int) and any(m.name == "signoff" for m in p.marks)
        ]
        assert all(any(m.name == "full" for m in p.marks) for p in own)
        runs += len(own) * len(top.configs(second_seed=False))
    assert runs >= SIGNOFF_RUNS, runs


@pytest.mark.req("NFR-11")
def test_pinned_seeds_file(tmp_path: Path) -> None:
    """The pinned-seed list parses, and a malformed entry stops collection
    instead of silently pinning nothing. Without a simulator."""
    assert all(isinstance(s, int) and s >= 1 for s in pinned("T-RND-1") + pinned("T-RND-2"))
    good = tmp_path / "seeds.toml"
    good.write_text(
        '[[seed]]\ntest = "T-RND-2"\nseed = 77\ndefect = "example"\nfound = "CFG-MIN"\n'
        '[[seed]]\ntest = "T-RND-2"\nseed = 77\ndefect = "example"\nfound = "CFG-MAX"\n'
        '[[seed]]\ntest = "T-RND-1"\nseed = 3\ndefect = "example"\nfound = "CFG-DEF"\n',
        encoding="utf-8",
    )
    assert pinned("T-RND-2", good) == [77]
    assert pinned("T-RND-1", good) == [3]
    bad_entries = (
        'test = "T-RND-1"\nseed = 5\ndefect = "example"\n',
        'test = "T-RND-3"\nseed = 5\ndefect = "example"\nfound = "CFG-DEF"\n',
        'test = "T-RND-1"\nseed = 0\ndefect = "example"\nfound = "CFG-DEF"\n',
        'test = "T-RND-1"\nseed = "5"\ndefect = "example"\nfound = "CFG-DEF"\n',
    )
    for body in bad_entries:
        bad = tmp_path / "bad.toml"
        bad.write_text("[[seed]]\n" + body, encoding="utf-8")
        with pytest.raises(ValueError):
            pinned("T-RND-1", bad)
