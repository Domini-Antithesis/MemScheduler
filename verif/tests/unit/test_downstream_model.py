# Copyright (c) 2026 The MemScheduler authors
#
# T-DM-1 and T-DM-2: self-test of the downstream model (verif/tb/models) and
# its agent (verif/tb/agents). T-DM-1 covers the core profiles, T-DM-2 the
# advanced behaviours: reordering, interleaving, AWREADY after WVALID and errors.
#   1. Without a simulator: burst address arithmetic and the sparse memory
#      against cases worked out by hand from the AXI4 burst rules, and the
#      model's cycle-by-cycle timing, data, early write data and limits.
#   2. In simulation, for every profile: cocotbext-axi's AxiMaster
#      writes and reads back through the model. The data must match, the
#      model's memory must hold what was written, the protocol checker on the
#      port must stay silent, and the profile's latencies, back-pressure and
#      limits, and each advanced behaviour, must be visible in what the model
#      observed. Under the error profile, a write answered with an error must
#      leave the memory unchanged.
# Requirements: NFR-10

from __future__ import annotations

import os
import random
from typing import Any

import cocotb
import pytest
from cocotb.triggers import RisingEdge
from cocotbext.axi import AxiBus, AxiMaster

from verif.tb import checker, runner, sim
from verif.tb.agents.downstream import DownstreamAgent
from verif.tb.models.downstream import (
    ADVANCED_PROFILES,
    CORE_PROFILES,
    EXOKAY,
    FIXED,
    INCR,
    OKAY,
    PROFILES,
    SLVERR,
    WRAP,
    Downstream,
    Profile,
    SparseMemory,
    Stats,
    beat_addresses,
)

MAX_OUTSTANDING = 16
REGION_BYTES = 2**14
WORKERS = 6  # more than the slow profile's limits, so they are reached
OPERATIONS_PER_WORKER = 25

# ---------------------------------------------------------------------------
# 1. The model alone, without a simulator


@pytest.mark.parametrize(
    ("address", "beats", "size", "burst", "expected"),
    [
        (0x100, 4, 2, INCR, [0x100, 0x104, 0x108, 0x10C]),
        (0x103, 3, 2, INCR, [0x103, 0x104, 0x108]),  # unaligned start
        (0x0FF, 2, 0, INCR, [0x0FF, 0x100]),
        (0x040, 3, 1, FIXED, [0x040] * 3),
        (0x108, 4, 2, WRAP, [0x108, 0x10C, 0x100, 0x104]),
        (0x038, 2, 3, WRAP, [0x038, 0x030]),
        (0x00F, 16, 0, WRAP, [0x00F, *range(0x000, 0x00F)]),
        (0x100, 8, 2, WRAP, [0x100 + 4 * i for i in range(8)]),  # starts at the boundary
    ],
)
def test_beat_addresses(
    address: int, beats: int, size: int, burst: int, expected: list[int]
) -> None:
    assert beat_addresses(address, beats, size, burst) == expected


def test_beat_addresses_reject_reserved_burst() -> None:
    with pytest.raises(ValueError):
        beat_addresses(0, 1, 0, 3)


def test_sparse_memory() -> None:
    memory = SparseMemory()
    assert memory.read(0x12345, 4) == bytes(4)
    memory.write(0x0FFE, b"\x01\x02\x03\x04")  # across a page boundary
    assert memory.read(0x0FFD, 6) == b"\x00\x01\x02\x03\x04\x00"
    memory.write(0x2000, b"\xaa\xbb\xcc\xdd", strobe=0b1010)
    assert memory.read(0x2000, 4) == b"\x00\xbb\x00\xdd"


@pytest.mark.parametrize(
    "fields",
    [{"read_latency": 0}, {"max_writes": 0}, {"ar_ready": 0.0}, {"b_valid": 1.5}, {"jitter": -1}],
)
def test_profile_rejects_impossible_values(fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Profile("bad", **fields)


def step(model: Downstream, **inputs: int) -> dict[str, int]:
    """One cycle without a simulator: the model's outputs, then the port as
    the model sees it (its outputs plus `inputs`; anything else is 0)."""
    out = model.outputs()
    port = {**out, **inputs}
    model.sample(lambda name: port.get(name, 0))
    return out


def test_read_timing_and_data() -> None:
    model = Downstream(Profile("t", read_latency=3), data_width=32, seed=1)
    model.memory.write(0x100, bytes(range(8)))
    ar = {"arvalid": 1, "arid": 5, "araddr": 0x100, "arlen": 1, "arsize": 2, "arburst": INCR}
    assert step(model, **ar)["arready"] == 1  # cycle 1: accepted
    assert [step(model, rready=1)["rvalid"] for _ in range(2)] == [0, 0]  # cycles 2 and 3
    first = step(model, rready=0)  # cycle 4: the first beat, not taken
    held = step(model, rready=1)  # cycle 5: the same beat, taken
    last = step(model, rready=1)  # cycle 6
    beat = ("rvalid", "rid", "rdata", "rresp", "rlast")
    assert [first[k] for k in beat] == [1, 5, 0x03020100, 0, 0]
    assert [held[k] for k in beat] == [first[k] for k in beat]
    assert [last[k] for k in beat] == [1, 5, 0x07060504, 0, 1]
    assert step(model, rready=1)["rvalid"] == 0
    assert model.stats.read_latencies == [3]


def test_write_data_before_address() -> None:
    model = Downstream(Profile("t", write_latency=2), data_width=32, seed=1)
    step(model, wvalid=1, wdata=0xDDCCBBAA, wstrb=0b0101, wlast=1)  # cycle 1: data only
    aw = {"awvalid": 1, "awid": 3, "awaddr": 0x200, "awlen": 0, "awsize": 2, "awburst": INCR}
    step(model, **aw)  # cycle 2: the address completes the write
    assert model.memory.read(0x200, 4) == b"\xaa\x00\xcc\x00"
    assert step(model)["bvalid"] == 0  # cycle 3
    response = step(model, bready=1)  # cycle 4
    assert (response["bvalid"], response["bid"], response["bresp"]) == (1, 3, 0)
    assert step(model)["bvalid"] == 0
    assert model.stats.early_bursts == 1
    assert model.stats.write_latencies == [2]


def test_outstanding_read_limit() -> None:
    model = Downstream(Profile("t", read_latency=50, max_reads=2), data_width=32, seed=1)
    ar = {"arvalid": 1, "arid": 1, "araddr": 0, "arlen": 0, "arsize": 2, "arburst": INCR}
    assert [step(model, **ar)["arready"] for _ in range(3)] == [1, 1, 0]


def run_reads(model: Downstream, reads: list[dict[str, int]], cycles: int) -> list[dict[str, int]]:
    """Offer `reads` one per cycle, keep RREADY high, and return every R beat."""
    beats = []
    pending = list(reads)
    for _ in range(cycles):
        ar = {"arvalid": 1, "arsize": 2, "arburst": INCR, **pending[0]} if pending else {}
        out = step(model, rready=1, **ar)
        if pending and out["arready"]:
            pending.pop(0)
        if out["rvalid"]:
            beats.append(out)
    assert not pending
    return beats


def test_reorder_keeps_same_id_order() -> None:
    reads = [
        {"arid": 1, "araddr": 0x000, "arlen": 0},
        {"arid": 2, "araddr": 0x100, "arlen": 0},
        {"arid": 1, "araddr": 0x200, "arlen": 0},
        {"arid": 3, "araddr": 0x300, "arlen": 0},
    ]
    orders = set()
    for seed in range(40):
        model = Downstream(
            Profile("t", read_latency=6, r_valid=0.3, reorder=True), data_width=32, seed=seed
        )
        for read in reads:
            model.memory.write(read["araddr"], read["araddr"].to_bytes(4, "little"))
        beats = run_reads(model, reads, cycles=60)
        order = tuple(beat["rdata"] for beat in beats)
        assert sorted(order) == [0x000, 0x100, 0x200, 0x300]
        assert order.index(0x000) < order.index(0x200), "ID 1 answered out of order"
        orders.add(order)
    assert len(orders) > 3, "responses were never reordered"


def test_reorder_keeps_same_id_order_for_writes() -> None:
    """A B may overtake other IDs' writes but never its own ID's. The port
    cannot tell two writes of one ID apart, so this looks inside the model:
    the write each B answers must be the oldest open write of its ID."""
    writes = [(1, 0x000), (2, 0x100), (1, 0x200), (3, 0x300), (1, 0x400)]
    reordered = 0
    for seed in range(40):
        profile = Profile("t", write_latency=6, b_valid=0.3, jitter=8, reorder=True)
        model = Downstream(profile, data_width=32, seed=seed)
        pending, order = list(writes), []
        for _ in range(100):
            aw = {}
            if pending:
                awid, address = pending[0]
                aw = {"awvalid": 1, "awid": awid, "awaddr": address, "awlen": 0, "awsize": 2,
                      "awburst": INCR, "wvalid": 1, "wdata": address, "wstrb": 0xF,
                      "wlast": 1}  # fmt: skip
            open_writes = list(model._writes)
            out = step(model, bready=1, **aw)
            if pending and out["awready"] and out["wready"]:
                pending.pop(0)
            if out["bvalid"]:
                answered = [w for w in open_writes if all(w is not x for x in model._writes)]
                oldest = next(w for w in open_writes if w.bid == out["bid"])
                assert answered == [oldest], f"seed {seed}: ID {out['bid']} answered out of order"
                order.append(out["bid"])
        assert not pending and sorted(order) == sorted(ident for ident, _ in writes)
        reordered += order != [ident for ident, _ in writes]
    assert reordered > 3, "responses were never reordered"


def test_interleave_keeps_beat_order() -> None:
    reads = [{"arid": 1, "araddr": 0x000, "arlen": 3}, {"arid": 2, "araddr": 0x100, "arlen": 3}]
    interleaved = 0
    for seed in range(20):
        model = Downstream(Profile("t", interleave=True), data_width=32, seed=seed)
        for address in range(0, 0x110, 4):
            model.memory.write(address, address.to_bytes(4, "little"))
        beats = run_reads(model, reads, cycles=20)
        for rid, base in ((1, 0x000), (2, 0x100)):
            mine = [beat for beat in beats if beat["rid"] == rid]
            assert [beat["rdata"] for beat in mine] == [base + 4 * i for i in range(4)]
            assert [beat["rlast"] for beat in mine] == [0, 0, 0, 1]
        ids = [beat["rid"] for beat in beats]
        interleaved += ids != sorted(ids) and ids != sorted(ids, reverse=True)
    assert interleaved, "beats of the two bursts never interleaved"


def test_without_interleave_a_burst_finishes_first() -> None:
    reads = [{"arid": 1, "araddr": 0x000, "arlen": 3}, {"arid": 2, "araddr": 0x100, "arlen": 3}]
    for seed in range(20):
        model = Downstream(Profile("t", reorder=True, r_valid=0.5), data_width=32, seed=seed)
        ids = [beat["rid"] for beat in run_reads(model, reads, cycles=40)]
        assert ids in ([1] * 4 + [2] * 4, [2] * 4 + [1] * 4)


def test_aw_after_w() -> None:
    model = Downstream(Profile("t", aw_after_w=True), data_width=32, seed=1)
    aw = {"awvalid": 1, "awid": 3, "awaddr": 0x200, "awlen": 1, "awsize": 2, "awburst": INCR}
    assert [step(model, **aw)["awready"] for _ in range(5)] == [0] * 5
    assert step(model, **aw, wvalid=1, wdata=1, wstrb=0xF, wlast=0)["awready"] == 0
    # Data has started: the address is now taken, and the burst completes.
    assert step(model, **aw, wvalid=1, wdata=2, wstrb=0xF, wlast=1)["awready"] == 1
    assert model.memory.read(0x200, 8) == b"\x01\x00\x00\x00\x02\x00\x00\x00"
    assert model.stats.early_bursts == 0  # the address arrived before the last beat


def test_error_responses() -> None:
    model = Downstream(Profile("t", error_rate=1.0), data_width=32, seed=1)
    aw = {"awvalid": 1, "awid": 3, "awaddr": 0x200, "awlen": 0, "awsize": 2, "awburst": INCR}
    step(model, **aw, wvalid=1, wdata=0x11223344, wstrb=0xF, wlast=1)
    responses = [step(model, bready=1) for _ in range(3)]
    b = next(out for out in responses if out["bvalid"])
    assert b["bresp"] >= SLVERR
    assert model.memory.read(0x200, 4) == bytes(4), "a write answered with an error changed memory"
    beats = run_reads(model, [{"arid": 1, "araddr": 0, "arlen": 2}], cycles=8)
    assert len(beats) == 3 and len({beat["rresp"] for beat in beats}) == 1
    assert beats[0]["rresp"] >= SLVERR
    assert model.stats.errors == 2


@pytest.mark.parametrize("exclusive", [False, True])
def test_exclusive_responses(exclusive: bool) -> None:
    """With an exclusive monitor, exclusive accesses are answered EXOKAY and
    others OKAY; without one, all are answered OKAY."""
    model = Downstream(Profile("t", exclusive=exclusive), data_width=32, seed=1)
    reads = [
        {"arid": 1, "araddr": 0, "arlen": 0, "arlock": 1},
        {"arid": 2, "araddr": 8, "arlen": 0},
    ]
    beats = run_reads(model, reads, cycles=8)
    by_id = {beat["rid"]: beat["rresp"] for beat in beats}
    assert by_id == {1: EXOKAY if exclusive else OKAY, 2: OKAY}
    aw = {"awvalid": 1, "awid": 3, "awaddr": 0x200, "awlen": 0, "awsize": 2, "awburst": INCR}
    step(model, **aw, awlock=1, wvalid=1, wdata=0x11223344, wstrb=0xF, wlast=1)
    b = next(out for out in (step(model, bready=1) for _ in range(3)) if out["bvalid"])
    assert b["bresp"] == (EXOKAY if exclusive else OKAY)
    assert model.memory.read(0x200, 4) == bytes.fromhex("44332211")


# ---------------------------------------------------------------------------
# 2. The model on a port, under every profile of the selected set

PROFILE_SET_ENV = "MSCH_DM_PROFILES"  # T-DM-1: core profiles; T-DM-2: the advanced ones


def selected_profiles() -> list[str]:
    test_id = os.environ.get(PROFILE_SET_ENV, "T-DM-1")
    return list(CORE_PROFILES if test_id == "T-DM-1" else ADVANCED_PROFILES)


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(profile_name=selected_profiles())
async def write_and_read_back(dut: Any, profile_name: str) -> None:
    profile = PROFILES[profile_name]
    rng = random.Random(cocotb.RANDOM_SEED)
    for name in (
        "awvalid", "wvalid", "bready", "arvalid", "rready",
        "awready", "wready", "bvalid", "arready", "rvalid",
    ):  # fmt: skip
        getattr(dut, f"axi_{name}").value = 0
    model = Downstream(profile, len(dut.axi_wdata), seed=rng.getrandbits(32))
    master = AxiMaster(
        AxiBus.from_prefix(dut, "axi"), dut.aclk, dut.aresetn, reset_active_level=False
    )
    seen: list[str] = []
    cocotb.start_soon(checker.record(dut.u_chk, dut.aclk, seen))
    DownstreamAgent(dut, "axi", model).start()
    await sim.start(dut)

    async def worker(index: int) -> None:
        region = index * REGION_BYTES
        for _ in range(OPERATIONS_PER_WORKER):
            length = rng.choice((1, 3, 4, 8, 64, 100, 300))
            address = region + rng.choice((0, 1, 2, 0xFF0, rng.randrange(0, REGION_BYTES - 300)))
            size = rng.choice((None, None, 0, 1))
            data = rng.randbytes(length)
            written = await master.write(address, data, size=size)
            readback = await master.read(address, length, size=size)
            if profile.error_rate == 0:
                assert (written.resp, readback.resp) == (OKAY, OKAY)
            # A write split into several bursts can partly fail, so only an
            # OKAY write is checked against the memory (test_error_responses
            # checks that a failed burst changes nothing).
            if written.resp == OKAY:
                assert model.memory.read(address, length) == data, "model memory differs"
            if readback.resp == OKAY:
                assert readback.data == model.memory.read(address, length), "read back differs"

    tasks = [cocotb.start_soon(worker(i)) for i in range(WORKERS)]
    for task in tasks:
        await task
    for _ in range(5):
        await RisingEdge(dut.aclk)

    stats = model.stats
    assert not seen, f"{profile.name}: checker flags raised: {sorted(set(seen))}"
    assert min(stats.read_latencies) >= profile.read_latency
    assert min(stats.write_latencies) >= profile.write_latency
    assert stats.peak_reads <= profile.max_reads
    assert stats.peak_writes <= profile.max_writes
    random_stalls = profile.ar_ready < 1
    if random_stalls:
        quiet = [ch for ch, count in stats.stalls.items() if not count and can_stall(profile, ch)]
        assert not quiet, f"{profile.name}: channels never stalled: {quiet}"
        assert stats.early_bursts, f"{profile.name}: no write data arrived before its address"
    elif profile in CORE_PROFILES.values():
        # Nothing added: the first response comes exactly at the minimum latency.
        assert min(stats.read_latencies) == profile.read_latency
        assert min(stats.write_latencies) == profile.write_latency
    if profile.max_reads < WORKERS:
        assert stats.peak_reads == profile.max_reads, "the read limit was never reached"
        assert stats.peak_writes == profile.max_writes, "the write limit was never reached"
    if profile.reorder or profile.interleave:
        assert stats.reordered, f"{profile.name}: no response overtook an older one"
    if profile.interleave:
        assert stats.interleaved, f"{profile.name}: R beats never interleaved"
    if profile.aw_after_w:
        assert stats.stalls["aw"], f"{profile.name}: AWREADY never waited"
    assert bool(stats.errors) == (profile.error_rate > 0)
    cocotb.log.info("%s: %s", profile.name, summary(stats))


def can_stall(profile: Profile, channel: str) -> bool:
    chance = {"ar": profile.ar_ready, "aw": profile.aw_ready, "w": profile.w_ready,
              "r": profile.r_valid, "b": profile.b_valid}[channel]  # fmt: skip
    return chance < 1


def summary(stats: Stats) -> str:
    return (
        f"reads {len(stats.read_latencies)}, writes {len(stats.write_latencies)}, "
        f"read latency {min(stats.read_latencies)}..{max(stats.read_latencies)}, "
        f"write latency {min(stats.write_latencies)}..{max(stats.write_latencies)}, "
        f"stalls {stats.stalls}, early bursts {stats.early_bursts}, "
        f"peak outstanding {stats.peak_reads} reads / {stats.peak_writes} writes, "
        f"reordered {stats.reordered}, interleaved beats {stats.interleaved}, "
        f"errors {stats.errors}"
    )


@pytest.mark.req("NFR-10")
@pytest.mark.parametrize("test_id", ["T-DM-1", "T-DM-2"])
def test_t_dm_downstream_model(test_id: str) -> None:
    root = runner.ROOT / "verif"
    runner.run(
        toplevel="tb_axi_checker",
        test_module="verif.tests.unit.test_downstream_model",
        sources=[
            root / "assertions" / "msch_axi_checker.sv",
            root / "tb" / "hdl" / "tb_axi_checker.sv",
        ],
        parameters={"MAX_OUTSTANDING": MAX_OUTSTANDING},
        assertions=False,
        extra_env={PROFILE_SET_ENV: test_id},
    )
