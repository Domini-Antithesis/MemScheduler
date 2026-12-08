# Copyright (c) 2026 The MemScheduler authors
#
# T-UM-1: self-test of the upstream manager model (verif/tb/models), its
# agent (verif/tb/agents) and the traffic helpers (verif/tb/traffic.py).
#   1. Without a simulator: address and data timing (delays, W before and
#      after AW, the same cycle), VALID held until READY, READY patterns, the
#      WLAST fault, and rejection of responses that match nothing; byte lanes
#      against hand-worked cases.
#   2. In simulation, against the downstream model's adversarial profile on
#      the protocol checker's bench: random legal bursts with random skews and
#      READY patterns raise no checker flag and read back what the reference
#      memory predicts. A burst with a wrong WLAST raises AXI-W-1, so the
#      fault really reaches the port.
# Requirements: NFR-10

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.triggers import ClockCycles

from verif.tb import checker, runner, sim
from verif.tb.agents.downstream import DownstreamAgent
from verif.tb.agents.upstream import UpstreamAgent
from verif.tb.models.downstream import ADVERSARIAL, INCR, WRAP, Downstream
from verif.tb.models.upstream import (
    ManagerError,
    Transaction,
    Upstream,
    held_low,
    random_ready,
)
from verif.tb.traffic import (
    WRAP_LENGTHS,
    ReferenceMemory,
    lanes,
    make_read,
    make_write,
    random_burst,
)

MAX_OUTSTANDING = 16
BUS_BYTES = 4  # tb_axi_checker's DATA_WIDTH is 32

# ---------------------------------------------------------------------------
# 1. Without a simulator


def run(model: Upstream, cycles: int, **port: int) -> list[dict[str, int]]:
    """`cycles` cycles with the other side's signals fixed at `port`."""
    trace = []
    for _ in range(cycles):
        out = model.outputs()
        model.sample(lambda name, out=out: {**out, **port}.get(name, 0))
        trace.append(out)
    return trace


def write(**fields: Any) -> Transaction:
    beats = fields.pop("beats", 1)
    return Transaction(
        True, 1, 0x100, 2, beats - 1, data=[(i, 0xF) for i in range(beats)], **fields
    )


@pytest.mark.parametrize(
    ("addr_delay", "w_delay", "aw_cycle", "w_cycle"),
    [(0, 0, 1, 1), (4, 0, 5, 1), (0, 6, 1, 7), (3, 3, 4, 4)],
)
def test_address_and_data_timing(
    addr_delay: int, w_delay: int, aw_cycle: int, w_cycle: int
) -> None:
    model = Upstream(32, seed=1)
    model.submit(write(addr_delay=addr_delay, w_delay=w_delay))
    trace = run(model, 10)  # nothing ready: VALIDs rise, then hold
    assert [out["awvalid"] for out in trace].index(1) + 1 == aw_cycle
    assert [out["wvalid"] for out in trace].index(1) + 1 == w_cycle
    assert all(out["awvalid"] for out in trace[aw_cycle - 1 :]), "AWVALID dropped before AWREADY"
    assert all(out["wvalid"] for out in trace[w_cycle - 1 :]), "WVALID dropped before WREADY"


def test_payload_and_wlast() -> None:
    model = Upstream(32, seed=1)
    model.submit(write(beats=3))
    model.submit(write(beats=2, wlast=(1, 0)))  # the fault: WLAST on the wrong beat
    trace = run(model, 6, awready=1, wready=1)
    beats = [(out["wdata"], out["wlast"]) for out in trace if out["wvalid"]]
    assert beats == [(0, 0), (1, 0), (2, 1), (0, 1), (1, 0)]


def test_read_matching_and_ready_patterns() -> None:
    model = Upstream(32, seed=1, rready=held_low(2, 3))
    reads = [Transaction(False, ident, 0x40 * ident, 2, 1) for ident in (1, 2)]
    for read in reads:
        model.submit(read)
    trace = run(model, 6, arready=1)
    assert [out["rready"] for out in trace] == [1, 0, 0, 0, 1, 1]
    # Interleaved beats of the two IDs complete both reads.
    for rid, data, last in ((2, 0xB0, 0), (1, 0xA0, 0), (2, 0xB1, 1), (1, 0xA1, 1)):
        run(model, 1, rvalid=1, rid=rid, rdata=data, rlast=last)
    assert [r.rdata for r in reads] == [[0xA0, 0xA1], [0xB0, 0xB1]]
    assert model.idle


@pytest.mark.parametrize(
    ("port", "words"),
    [
        ({"rvalid": 1, "rid": 7, "rlast": 1}, "no read"),
        ({"bvalid": 1, "bid": 7}, "no write"),
        ({"rvalid": 1, "rid": 1, "rlast": 1}, "RLAST 1 on beat 0"),
    ],
)
def test_responses_that_match_nothing(port: dict[str, int], words: str) -> None:
    model = Upstream(32, seed=1)
    model.submit(Transaction(False, 1, 0, 2, 1))
    run(model, 1, arready=1)
    with pytest.raises(ManagerError, match=words):
        run(model, 1, **port)


def test_b_before_data_is_rejected() -> None:
    model = Upstream(32, seed=1)
    model.submit(write(beats=2))
    run(model, 1, awready=1)  # address accepted, no data yet
    with pytest.raises(ManagerError, match="before all its data"):
        run(model, 1, bvalid=1, bid=1)


@pytest.mark.parametrize(
    ("address", "size", "bus", "mask"),
    [(0x100, 2, 4, 0xF), (0x103, 2, 16, 0x8), (0x114, 2, 16, 0xF0), (0x105, 4, 16, 0xFFE0),
     (0x101, 0, 4, 0x2), (0x106, 1, 4, 0xC)],
)  # fmt: skip
def test_lanes(address: int, size: int, bus: int, mask: int) -> None:
    assert lanes(address, size, bus) == mask


@pytest.mark.parametrize("max_len", [0, 1, 2, 255])
def test_random_burst_limits(max_len: int) -> None:
    """Every burst is legal and within `max_len`, single beats included."""
    rng = random.Random(max_len)
    for _ in range(500):
        address, length, size, burst = random_burst(rng, 0x8000, 0x4000, 8, max_len=max_len)
        assert length <= max_len
        assert 0x8000 <= address < 0x8000 + 0x4000
        if burst == WRAP:
            assert length in WRAP_LENGTHS and address % (1 << size) == 0
        if burst == INCR:  # inside one 4 KiB page
            assert address // 4096 == (address + (length + 1) * (1 << size) - 1) // 4096


# ---------------------------------------------------------------------------
# 2. On a port, against the downstream model


async def bench(dut: Any, rng: random.Random, **manager: Any) -> tuple[UpstreamAgent, list[str]]:
    for name in ("awvalid", "wvalid", "bready", "arvalid", "rready",
                 "awready", "wready", "bvalid", "arready", "rvalid"):  # fmt: skip
        getattr(dut, f"axi_{name}").value = 0
    model = Upstream(len(dut.axi_wdata), seed=rng.getrandbits(32), **manager)
    agent = UpstreamAgent(dut, "axi", model, dut.aclk, dut.aresetn)
    downstream = Downstream(ADVERSARIAL, len(dut.axi_wdata), seed=rng.getrandbits(32))
    seen: list[str] = []
    cocotb.start_soon(checker.record(dut.u_chk, dut.aclk, seen))
    DownstreamAgent(dut, "axi", downstream).start()
    agent.start()
    await sim.start(dut)
    return agent, seen


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def random_bursts(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    agent, seen = await bench(
        dut, rng, rready=random_ready(0.6, rng.getrandbits(32)),
        bready=random_ready(0.6, rng.getrandbits(32)), w_gap=0.3,
    )  # fmt: skip
    reference = ReferenceMemory(BUS_BYTES)
    ids = iter(range(10**6))

    def timing() -> dict[str, int]:
        return {"addr_delay": rng.choice((0, 0, 1, 5, 20)), "w_delay": rng.choice((0, 0, 2, 9))}

    async def worker(base: int) -> None:  # each worker owns its region
        for _ in range(25):
            burst = random_burst(rng, base, 0x4000, BUS_BYTES, max_len=31)
            ident = next(ids) % 16
            txn = await agent.transact(make_write(rng, ident, *burst, BUS_BYTES, **timing()))
            assert txn.ok, f"write answered {txn.bresp}"
            reference.write(txn)
            read = await agent.transact(make_read(ident, *burst, **timing()))
            assert read.ok
            assert not reference.mismatches(read), reference.mismatches(read)

    tasks = [cocotb.start_soon(worker(base)) for base in range(0, 0x20000, 0x4000)]
    for task in tasks:
        await task
    await ClockCycles(dut.aclk, 5)
    assert agent.model.idle
    assert not seen, f"checker flags raised: {sorted(set(seen))}"


@cocotb.test(timeout_time=100, timeout_unit="us")
async def wlast_fault_reaches_the_port(dut: Any) -> None:
    # No downstream model: it would rightly refuse the burst. The subordinate
    # side just takes everything.
    for name in ("awvalid", "wvalid", "bready", "arvalid", "rready", "bvalid", "arready", "rvalid"):
        getattr(dut, f"axi_{name}").value = 0
    dut.axi_awready.value = 1
    dut.axi_wready.value = 1
    model = Upstream(len(dut.axi_wdata), seed=1)
    agent = UpstreamAgent(dut, "axi", model, dut.aclk, dut.aresetn)
    seen: list[str] = []
    cocotb.start_soon(checker.record(dut.u_chk, dut.aclk, seen))
    agent.start()
    await sim.start(dut)
    data = [(1, 0xF), (2, 0xF)]
    agent.model.submit(Transaction(True, 1, 0x100, 2, 1, INCR, data=data, wlast=(1, 0)))
    await ClockCycles(dut.aclk, 40)
    assert "v_w_1" in seen, f"the wrong WLAST was not seen on the port: {sorted(set(seen))}"


@pytest.mark.req("NFR-10")
def test_t_um_1_upstream_model() -> None:
    root = runner.ROOT / "verif"
    runner.run(
        toplevel="tb_axi_checker",
        test_module="verif.tests.unit.test_upstream_model",
        sources=[
            root / "assertions" / "msch_axi_checker.sv",
            root / "tb" / "hdl" / "tb_axi_checker.sv",
        ],
        parameters={"MAX_OUTSTANDING": MAX_OUTSTANDING},
        assertions=False,
    )
