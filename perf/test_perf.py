# Copyright (c) 2026 The MemScheduler authors
#
# test_perf: one performance run: a workload file, one of its
# variants and one seed, on tb_memscheduler. The protocol checkers bound in
# the wrapper still watch every port; the fan-in scoreboard and the coverage
# monitors are left out, because a performance run checks timing, not data,
# and runs ten times longer than a regression test.
#
# After the warm-up, telemetry is cleared; at the end of the window it is
# snapshot. Every transaction records its address handshake and completion
# at its manager; the core's commits and downstream completions are sampled
# every cycle, so the queueing delay and downstream latency the bench
# measures can be set beside what telemetry derives by Little's law (P9).
# The results go to the JSON file that perf/run.py names.

from __future__ import annotations

import json
import os
import random
from pathlib import Path
from typing import Any

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from memscheduler import helpers
from perf import measure
from perf.server import Server
from perf.workload import COST, Traffic, Variant, Workload, load
from verif.tb import sim, telemetry
from verif.tb.agents.downstream import DownstreamAgent
from verif.tb.agents.upstream import UpstreamAgent
from verif.tb.csr import Csr
from verif.tb.models.downstream import INCR
from verif.tb.models.upstream import Transaction, Upstream, always, random_ready
from verif.tb.top import config

WORKLOAD_ENV = "PERF_WORKLOAD"
VARIANT_ENV = "PERF_VARIANT"
OUT_ENV = "PERF_OUT"
SEED_ENV = "PERF_SEED"  # the workload's seed; cocotb's own is derived from it
REGION = 1 << 20  # each manager's address region


async def program(
    csr: Csr, workload: Workload, variant: Variant, bus_bytes: int
) -> list[dict[str, Any]]:
    """Set the registers of `variant` before traffic starts.
    Returns the token buckets set, one entry per capped manager and direction."""
    n = len(workload.managers)
    if variant.base == "B0":
        await csr.update("ctrl", rd_cost=COST["request"], wr_cost=COST["request"])
        for i in range(n):
            await csr.update("mgr_stride", i, stride=1)
            await csr.update("mgr_ctrl", i, wgate_en=0)
    if variant.weights:
        for i, stride in enumerate(helpers.strides(variant.weights)):
            await csr.update("mgr_stride", i, stride=stride)
    for i, prio in enumerate(variant.prio):
        await csr.update("mgr_ctrl", i, prio=prio)
    for i, gate in enumerate(variant.wgate):
        await csr.update("mgr_ctrl", i, wgate_en=int(gate))
    # A cap is a fraction of the downstream's data capacity in bytes per
    # cycle (the helper library takes a clock of 1 Hz), for the manager as a
    # whole: it is split between the read and write buckets by the manager's
    # mix of reads and writes.
    capacity = workload.downstream.service_rate * bus_bytes
    wanted = []
    for i, cap in enumerate(variant.caps):
        traffic = workload.managers[i]
        for d, share in (("rd", traffic.reads), ("wr", 1 - traffic.reads)):
            if cap > 0 and share > 0:
                wanted.append(
                    (i, d, cap * share * capacity, (max(traffic.lengths) + 1) * bus_bytes)
                )
    if not wanted:
        return []
    plan = helpers.buckets([w[2] for w in wanted], 1, [w[3] for w in wanted])
    await csr.update("reg_period", period=plan.reg_period)
    set_up = []
    for (i, d, bandwidth, burst), bucket in zip(wanted, plan.buckets, strict=True):
        await csr.update(f"{d}_tb_rate", i, rate=bucket.rate)
        await csr.update(f"{d}_tb_cap", i, cap=bucket.cap)
        await csr.update("mgr_ctrl", i, **{f"{d}_tb_en": 1})
        set_up.append(
            {
                "manager": i,
                "direction": d,
                "asked": bandwidth,
                "rate": bucket.rate,
                "cap": bucket.cap,
                "period": plan.reg_period,
                "max_request": burst,
            }
        )
    return set_up


class Generator:
    """One manager's traffic: submits transactions to its
    Upstream model as the arrival process allows and the open window has room."""

    def __init__(
        self, index: int, traffic: Traffic, model: Upstream, rng: random.Random, bus_bytes: int
    ) -> None:
        self.index = index
        self.traffic = traffic
        self.model = model
        self.rng = rng
        self.bus_bytes = bus_bytes
        self.size = (bus_bytes - 1).bit_length()
        self.open = 0
        self.next_addr = index * REGION
        self.done: list[Transaction] = []
        # Per direction, in submission order: the order of address handshakes.
        self.issued: dict[str, list[Transaction]] = {"rd": [], "wr": []}
        weights = traffic.length_weights or None
        self._pick_len = lambda: rng.choices(traffic.lengths, weights)[0]

    def wants(self, cycle: int) -> bool:
        t = self.traffic
        if not t.active or self.open >= t.open:
            return False
        if t.arrival == "rate":
            return self.rng.random() < t.rate
        if t.arrival == "on_off":
            return cycle % (t.on_cycles + t.off_cycles) < t.on_cycles
        return True

    def submit(self) -> None:
        t = self.traffic
        length = self._pick_len()
        span = (length + 1) * self.bus_bytes
        # Sequential addresses inside the region, each burst inside a 4 KiB page.
        if self.next_addr % 4096 + span > 4096:
            self.next_addr += 4096 - self.next_addr % 4096
        if self.next_addr + span > (self.index + 1) * REGION:
            self.next_addr = self.index * REGION
        addr, self.next_addr = self.next_addr, self.next_addr + span
        ident = self.rng.choice(t.ids)
        write = self.rng.random() >= t.reads
        if write:
            strobe = (1 << self.bus_bytes) - 1
            txn = Transaction(
                True,
                ident,
                addr,
                self.size,
                length,
                INCR,
                data=[(0, strobe)] * (length + 1),
                w_delay=t.w_delay,
            )
        else:
            txn = Transaction(False, ident, addr, self.size, length, INCR)
        txn.on_done = self._finished
        self.issued["wr" if write else "rd"].append(txn)
        self.open += 1
        self.model.submit(txn)

    def _finished(self, txn: Transaction) -> None:
        self.open -= 1
        self.done.append(txn)


class Probe:
    """Samples the core every cycle: commits and downstream completions per
    manager and direction, in the managers' cycle count. Both are
    combinational, of handshakes the next rising edge completes, and the
    inputs change at the falling edge: so they are sampled once the falling
    edge has settled. After the rising edge they would show the next cycle's
    registers with this cycle's inputs, and miss a completion whose buffer
    fills at that edge."""

    def __init__(self, dut: Any, n: int, clock_of: Any) -> None:
        core = dut.u_dut.u_core
        self.signals = {
            ("rd", "commit"): core.ar_grant,
            ("wr", "commit"): core.aw_grant,
            ("rd", "done"): core.r_done,
            ("wr", "done"): core.b_done,
        }
        self.n = n
        self.clock_of = clock_of
        self.events: dict[tuple[str, str], list[list[int]]] = {
            key: [[] for _ in range(n)] for key in self.signals
        }

    async def run(self, clock: Any) -> None:
        while True:
            await FallingEdge(clock)
            await ReadOnly()
            cycle = self.clock_of()
            for key, signal in self.signals.items():
                word = int(signal.value)
                while word:
                    low = word & -word
                    self.events[key][low.bit_length() - 1].append(cycle)
                    word ^= low


@cocotb.test()
async def perf_run(dut: Any) -> None:
    cfg = config()
    n = cfg["NUM_MANAGERS"]
    bus_bytes = cfg["DATA_WIDTH"] // 8
    workload = load(Path(os.environ[WORKLOAD_ENV]), n)
    variant = next(v for v in workload.variants if v.name == os.environ[VARIANT_ENV])
    rng = random.Random(cocotb.RANDOM_SEED)

    for i in range(n):
        for name in ("awvalid", "wvalid", "bready", "arvalid", "rready"):
            getattr(dut.gen_mgr[i], f"s_axi_{name}").value = 0
    for name in ("awready", "wready", "bvalid", "arready", "rvalid"):
        getattr(dut, f"m_axi_{name}").value = 0

    server = Server(workload.downstream, cfg["DATA_WIDTH"], seed=rng.getrandbits(32))
    DownstreamAgent(dut, "m_axi", server).start()
    models, generators = [], []
    for i, traffic in enumerate(workload.managers):
        ready = {
            name: always if p >= 1 else random_ready(p, rng.getrandbits(32))
            for name, p in (("rready", traffic.rready), ("bready", traffic.bready))
        }
        model = Upstream(cfg["DATA_WIDTH"], seed=rng.getrandbits(32), **ready)
        UpstreamAgent(dut.gen_mgr[i], "s_axi", model, dut.aclk, dut.aresetn).start()
        models.append(model)
        generators.append(
            Generator(i, traffic, model, random.Random(rng.getrandbits(32)), bus_bytes)
        )
    csr = Csr(dut)
    await sim.start(dut)
    buckets = await program(csr, workload, variant, bus_bytes)

    probe = Probe(dut, n, lambda: models[0].cycle)
    cocotb.start_soon(probe.run(dut.aclk))

    async def traffic() -> None:
        while True:
            await FallingEdge(dut.aclk)
            cycle = models[0].cycle
            for gen in generators:
                if gen.wants(cycle):
                    gen.submit()

    cocotb.start_soon(traffic())

    await ClockCycles(dut.aclk, workload.warmup)
    await telemetry.take(dut, csr, clear=True)
    start = models[0].cycle
    server_start = measure.server_counts(server)
    await ClockCycles(dut.aclk, workload.window)
    end = models[0].cycle
    server_end = measure.server_counts(server)
    await telemetry.take(dut, csr)
    snap = await telemetry.read_snapshot(csr, n)

    result = measure.summarise(
        workload=workload,
        variant=variant,
        seed=int(os.environ.get(SEED_ENV, "0")),
        parameters=cfg,
        bus_bytes=bus_bytes,
        window=(start, end),
        generators=generators,
        probe=probe,
        server=(server_start, server_end),
        snapshot=snap,
        buckets=buckets,
    )
    result["cocotb_seed"] = cocotb.RANDOM_SEED
    Path(os.environ[OUT_ENV]).write_text(json.dumps(result, indent=1) + "\n")
    dut._log.info(
        "%s %s seed %d: %s", workload.id, variant.name, result["seed"], measure.one_line(result)
    )
