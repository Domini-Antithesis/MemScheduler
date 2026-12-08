# Copyright (c) 2026 The MemScheduler authors
#
# T-CHK-1: self-test of msch_axi_checker.
#   1. Legal traffic from an independent implementation (cocotbext-axi
#      AxiMaster against AxiRam, random back-pressure, narrow and unaligned
#      transfers, 4 KiB splits) never raises a rule flag.
#   2. Legal cases those models never produce (data before address, read
#      data interleaved across IDs, exclusive access, WRAP) raise nothing.
#   3. Each rule is broken in turn by a raw driver: exactly that rule's flag
#      rises, in the cycle the violation is presented, and none before.
# Requirements: NFR-10

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import cocotb
import pytest
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge
from cocotbext.axi import AxiBus, AxiMaster, AxiRam

from verif.tb import checker, runner, sim

INPUTS = (
    "awid", "awaddr", "awlen", "awsize", "awburst", "awlock", "awcache", "awprot", "awqos",
    "awvalid", "awready", "wdata", "wstrb", "wlast", "wvalid", "wready",
    "bid", "bresp", "bvalid", "bready",
    "arid", "araddr", "arlen", "arsize", "arburst", "arlock", "arcache", "arprot", "arqos",
    "arvalid", "arready", "rid", "rdata", "rresp", "rlast", "rvalid", "rready",
)  # fmt: skip

MAX_OUTSTANDING = 16
MEMORY_BYTES = 2**16
WORKERS = 4
OPERATIONS_PER_WORKER = 40
PAUSE_PROBABILITY = 0.3

INCR, WRAP, FIXED, RESERVED = 1, 2, 0, 3
EXOKAY = 1


def raised(dut: Any) -> set[str]:
    return checker.raised(dut.u_chk)


def flag_of(rule: str) -> str:
    """AXI-HS-1 -> v_hs_1, CHK-1 -> v_chk_1."""
    return "v_" + rule.removeprefix("AXI-").lower().replace("-", "_")


# ---------------------------------------------------------------------------
# 1. Legal traffic from cocotbext-axi


def pauses(rng: random.Random) -> Iterator[bool]:
    while True:
        yield rng.random() < PAUSE_PROBABILITY


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def legal_traffic(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    for name in INPUTS:
        getattr(dut, f"axi_{name}").value = 0
    bus = AxiBus.from_prefix(dut, "axi")
    master = AxiMaster(bus, dut.aclk, dut.aresetn, reset_active_level=False)
    ram = AxiRam(bus, dut.aclk, dut.aresetn, reset_active_level=False, size=MEMORY_BYTES)
    for side in (master.write_if, master.read_if, ram.write_if, ram.read_if):
        for channel in ("aw_channel", "w_channel", "b_channel", "ar_channel", "r_channel"):
            if hasattr(side, channel):
                getattr(side, channel).set_pause_generator(pauses(random.Random(rng.random())))

    seen: list[str] = []
    handshakes = {"aw": 0, "ar": 0}

    async def watch() -> None:
        while True:
            await FallingEdge(dut.aclk)
            await ReadOnly()
            seen.extend(sorted(raised(dut)))
            handshakes["aw"] += int(dut.axi_awvalid.value) & int(dut.axi_awready.value)
            handshakes["ar"] += int(dut.axi_arvalid.value) & int(dut.axi_arready.value)

    async def worker(index: int) -> None:
        region = index * (MEMORY_BYTES // WORKERS)
        for _ in range(OPERATIONS_PER_WORKER):
            # Lengths and offsets that give single beats, partial beats and
            # bursts the master must split at a 4 KiB boundary.
            length = rng.choice((1, 2, 3, 4, 7, 16, 64, 100, 256, 300, 1500))
            offset = rng.choice((0, 1, 2, 3, 0xFF0, rng.randrange(0, 0x3000)))
            size = rng.choice((None, None, 0, 1))
            address = region + offset
            data = rng.randbytes(length)
            await master.write(address, data, size=size)
            readback = await master.read(address, length, size=size)
            assert readback.data == data, "cocotbext-axi read back different data"

    cocotb.start_soon(watch())
    await sim.start(dut)
    workers = [cocotb.start_soon(worker(i)) for i in range(WORKERS)]
    for task in workers:
        await task
    for _ in range(10):
        await RisingEdge(dut.aclk)

    assert not seen, f"flags raised by legal traffic: {sorted(set(seen))}"
    assert handshakes["aw"] >= WORKERS * OPERATIONS_PER_WORKER, "too little write traffic"
    assert handshakes["ar"] >= WORKERS * OPERATIONS_PER_WORKER, "too little read traffic"


# ---------------------------------------------------------------------------
# 2 and 3. Directed legal cases and injected violations


def aw(**fields: int) -> dict[str, int]:
    """An AW handshake in this cycle (legal defaults: ID 1, 4-byte INCR at 0x100)."""
    beat = {"awid": 1, "awaddr": 0x100, "awlen": 0, "awsize": 2, "awburst": INCR}
    return {"awvalid": 1, "awready": 1, **beat, **fields}


def ar(**fields: int) -> dict[str, int]:
    beat = {"arid": 1, "araddr": 0x100, "arlen": 0, "arsize": 2, "arburst": INCR}
    return {"arvalid": 1, "arready": 1, **beat, **fields}


def w(last: int, **fields: int) -> dict[str, int]:
    return {"wvalid": 1, "wready": 1, "wlast": last, "wstrb": 0xF, **fields}


def r(rid: int, last: int, **fields: int) -> dict[str, int]:
    return {"rvalid": 1, "rready": 1, "rid": rid, "rlast": last, **fields}


def b(bid: int, **fields: int) -> dict[str, int]:
    return {"bvalid": 1, "bready": 1, "bid": bid, **fields}


NO_AW = {"awvalid": 0, "awready": 0}
NO_W = {"wvalid": 0, "wready": 0}
NO_AR = {"arvalid": 0, "arready": 0}
NO_R = {"rvalid": 0, "rready": 0}
NO_B = {"bvalid": 0, "bready": 0}


@dataclass(frozen=True)
class Case:
    name: str
    steps: tuple[dict[str, int], ...]  # one per cycle; values persist until changed
    rule: str | None = None  # None: legal, nothing may be raised
    at: int = 0  # the step at which `rule` must be raised

    def __post_init__(self) -> None:
        assert self.rule is None or self.at < len(self.steps)


LEGAL = (
    Case("data before address, then B", (
        w(0), w(1), {**NO_W, **aw(awlen=1)}, {**NO_AW, **b(1)}, NO_B)),
    Case("address and first data together; WRAP", (
        {**aw(awburst=WRAP, awlen=3, awaddr=0x104), **w(0)}, {**NO_AW, **w(0)}, w(0), w(1),
        {**NO_W, **b(1)}, NO_B)),
    Case("read data interleaved across IDs", (
        ar(arid=1, arlen=1), ar(arid=2, arlen=1),
        {**NO_AR, **r(2, 0)}, r(1, 0), r(2, 1), r(1, 1), NO_R)),
    Case("exclusive read answered EXOKAY", (
        ar(arlock=1), {**NO_AR, **r(1, 1, rresp=EXOKAY)}, NO_R)),
    Case("stall then handshake with stable payload", (
        {**ar(arready=0)}, {"arready": 0}, {"arready": 1}, NO_AR)),
)  # fmt: skip

VIOLATIONS = (
    Case("VALID during reset", ({"aresetn": 0, "awvalid": 1}, {}), "AXI-RST-1", at=1),
    Case("VALID in the first cycle after reset", (
        {"aresetn": 0}, {"aresetn": 1, "wvalid": 1}), "AXI-RST-1", at=1),
    Case("RVALID during reset", ({"aresetn": 0, "rvalid": 1}, {}), "AXI-RST-2", at=1),
    Case("ARVALID dropped before ARREADY", (ar(arready=0), {"arvalid": 0}), "AXI-HS-1", at=1),
    Case("AWADDR changed while stalled", (aw(awready=0), {"awaddr": 0x200}), "AXI-HS-2", at=1),
    Case("RVALID dropped before RREADY", (
        ar(), {**NO_AR, **r(1, 1, rready=0)}, {"rvalid": 0}), "AXI-HS-3", at=2),
    Case("RDATA changed while stalled", (
        ar(), {**NO_AR, **r(1, 1, rready=0)}, {"rdata": 0x55}), "AXI-HS-4", at=2),
    Case("reserved burst type", (aw(awready=0, awburst=RESERVED),), "AXI-ADDR-1"),
    Case("size wider than the bus", (ar(arready=0, arsize=3),), "AXI-ADDR-2"),
    Case("WRAP of 3 beats", (aw(awready=0, awburst=WRAP, awlen=2),), "AXI-ADDR-3"),
    Case("WRAP start not aligned", (aw(awready=0, awburst=WRAP, awlen=3, awaddr=0x102),),
         "AXI-ADDR-3"),
    Case("FIXED of 17 beats", (ar(arready=0, arburst=FIXED, arlen=16),), "AXI-ADDR-4"),
    Case("INCR across 4 KiB", (aw(awready=0, awaddr=0xFF8, awlen=3),), "AXI-ADDR-5"),
    Case("exclusive of 12 bytes", (ar(arready=0, arlock=1, arlen=2),), "AXI-ADDR-6"),
    Case("cacheable but not modifiable", (aw(awready=0, awcache=0b0100),), "AXI-ADDR-7"),
    Case("WLAST on the first of two beats", (aw(awlen=1), {**NO_AW, **w(1)}), "AXI-W-1", at=1),
    Case("WLAST missing on the last beat", (aw(awlen=1), {**NO_AW, **w(0)}, w(0)), "AXI-W-1",
         at=2),
    Case("two beats of data, then a one-beat address", (
        w(0), w(1), {**NO_W, **aw(awlen=0)}), "AXI-W-1", at=2),
    Case("data begun before a one-beat address goes on past it", (
        w(0), {**NO_W, **aw(awlen=0)}, {**NO_AW, **w(0)}), "AXI-W-1", at=2),
    Case("R with no read outstanding", (r(3, 1),), "AXI-R-1"),
    Case("RLAST on the first of two beats", (ar(arlen=1), {**NO_AR, **r(1, 1)}), "AXI-R-2",
         at=1),
    Case("B before any write data", (aw(), {**NO_AW, **b(1)}), "AXI-B-1", at=1),
    Case("B in the same cycle as WLAST", (aw(), {**NO_AW, **w(1), **b(1)}), "AXI-B-1", at=1),
    Case("EXOKAY for a normal read", (ar(), {**NO_AR, **r(1, 1, rresp=EXOKAY)}), "AXI-RESP-1",
         at=1),
    Case("one read more than the checker holds", (ar(),) * (MAX_OUTSTANDING + 1), "CHK-1",
         at=MAX_OUTSTANDING),
    # Rules that are an OR over channels or conditions: one case per term, so
    # that losing any term fails a case. The exception is CHK-1's AW-length
    # FIFO term: that FIFO holds only writes still in the write table, so it
    # can be full only when the table is, and the write case covers both.
    Case("ARVALID during reset", ({"aresetn": 0, "arvalid": 1}, {}), "AXI-RST-1", at=1),
    Case("BVALID during reset", ({"aresetn": 0, "bvalid": 1}, {}), "AXI-RST-2", at=1),
    Case("AWVALID dropped before AWREADY", (aw(awready=0), {"awvalid": 0}), "AXI-HS-1", at=1),
    Case("WVALID dropped before WREADY", (w(0, wready=0), {"wvalid": 0}), "AXI-HS-1", at=1),
    Case("WDATA changed while stalled", (w(0, wready=0), {"wdata": 0x55}), "AXI-HS-2", at=1),
    Case("ARADDR changed while stalled", (ar(arready=0), {"araddr": 0x200}), "AXI-HS-2", at=1),
    Case("BVALID dropped before BREADY", (
        aw(), {**NO_AW, **w(1)}, {**NO_W, **b(1, bready=0)}, {"bvalid": 0}), "AXI-HS-3", at=3),
    Case("BRESP changed while stalled", (
        aw(), {**NO_AW, **w(1)}, {**NO_W, **b(1, bready=0)}, {"bresp": 2}), "AXI-HS-4", at=3),
    Case("256 beats of data before any address", (w(0),) * 256, "AXI-W-1", at=255),
    Case("B with no write outstanding", (b(1),), "AXI-B-1"),
    Case("EXOKAY for a normal write", (
        aw(), {**NO_AW, **w(1)}, {**NO_W, **b(1, bresp=EXOKAY)}), "AXI-RESP-1", at=2),
    Case("one write more than the checker holds", ({**aw(), **w(1)},) * (MAX_OUTSTANDING + 1),
         "CHK-1", at=MAX_OUTSTANDING),
    Case("one early burst more than the checker holds", (w(1),) * (MAX_OUTSTANDING + 1),
         "CHK-1", at=MAX_OUTSTANDING),
)  # fmt: skip


async def restart(dut: Any) -> None:
    """All inputs idle and a fresh reset; returns when the checker is out of
    reset (so the next step is the first normal cycle)."""
    await FallingEdge(dut.aclk)
    for name in INPUTS:
        getattr(dut, f"axi_{name}").value = 0
    dut.aresetn.value = 0
    for _ in range(sim.RESET_CYCLES):
        await RisingEdge(dut.aclk)
    await FallingEdge(dut.aclk)
    dut.aresetn.value = 1
    await RisingEdge(dut.aclk)


async def play(dut: Any, case: Case) -> None:
    await restart(dut)
    for index, step in enumerate(case.steps):
        await FallingEdge(dut.aclk)
        for name, value in step.items():
            handle = dut.aresetn if name == "aresetn" else getattr(dut, f"axi_{name}")
            handle.value = value
        await ReadOnly()
        expected = {flag_of(case.rule)} if case.rule and index == case.at else set()
        got = raised(dut)
        assert got == expected, (
            f"{case.name}, step {index}: raised {sorted(got)}, expected {sorted(expected)}"
        )
        if case.rule and index == case.at:
            return


@cocotb.test(timeout_time=100, timeout_unit="us")
async def directed_cases(dut: Any) -> None:
    for name in INPUTS:
        getattr(dut, f"axi_{name}").value = 0
    await sim.start(dut)
    for case in LEGAL + VIOLATIONS:
        await play(dut, case)
    covered = {case.rule for case in VIOLATIONS}
    every_rule = {f"AXI-{f[2:].upper().replace('_', '-')}" for f in checker.FLAGS} - {"AXI-CHK-1"}
    assert covered == every_rule | {"CHK-1"}, f"rules without a case: {every_rule - covered}"


@pytest.mark.req("NFR-10")
def test_t_chk_1_checker() -> None:
    root = runner.ROOT / "verif"
    runner.run(
        toplevel="tb_axi_checker",
        test_module="verif.tests.unit.test_msch_axi_checker",
        sources=[
            root / "assertions" / "msch_axi_checker.sv",
            root / "tb" / "hdl" / "tb_axi_checker.sv",
        ],
        parameters={"MAX_OUTSTANDING": MAX_OUTSTANDING},
        assertions=False,
    )
