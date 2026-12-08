# Copyright (c) 2026 The MemScheduler authors
#
# T-CTL-1: every register's reset value and access type, WSTRB, W1C and WP
# behaviour, unmapped addresses and absent managers' windows, and the
# discovery values. T-ERR-1 to T-ERR-4: invalid prefixes and unexpected
# responses are dropped and reported, the interrupt follows its enables,
# ERR_INFO keeps the first error, and error responses pass through.
# Expected values come from the register model generated from
# regs/memscheduler.rdl and from the configuration, not from the RTL.
# Requirements: FR-2, FR-4, FR-21, FR-23, FR-26

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.triggers import ClockCycles, RisingEdge

from memscheduler import regs
from verif.tb import top
from verif.tb.models.downstream import ERRORS
from verif.tb.register_checks import (
    check_reset_values,
    every_register,
    expected_after_reset,
    rw_mask,
    word,
)
from verif.tb.top import TopBench

SOURCE_REV = 0x1234ABCD
POLL_CYCLES = 2_000


UNMAPPED_GLOBAL = (0x014, 0x018, 0x01C, 0x03C, 0x050, 0x0A0, 0x0FC)
UNMAPPED_IN_WINDOW = (0x0C, 0x30, 0x3C, 0x84, 0x9C, 0xEC, 0xFC)
UNMAPPED_ABOVE = (0x1100, 0x1104, 0x1800, 0x1F00, 0x1FFC)


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def registers(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng)
    await bench.start()
    csr, cfg, n = bench.csr, bench.cfg, bench.n
    everything = every_register(regs.MGR_COUNT)

    async def check_all(note: str) -> None:
        await check_reset_values(bench, note)

    # Reset values and discovery.
    await check_all("after reset")
    assert await csr.read("id") == 0x4D534348

    # Read-write registers keep exactly their fields' bits; then restore.
    for name, mgr in every_register(n):
        reg = csr.register(name, mgr)
        mask = rw_mask(reg)
        if not mask:
            continue
        value = rng.getrandbits(32)
        await csr.write(name, value, mgr)
        got = await csr.read(name, mgr)
        assert got == value & mask, f"{name}[{mgr}] reads 0x{got:08X} after 0x{value:08X}"
        await csr.write(name, expected_after_reset(cfg, name, mgr), mgr)

    # Read-only, write-1-to-clear (nothing to clear) and write-pulse
    # registers ignore writes or read zero; absent windows ignore everything.
    # CMD is checked last: a write to it takes a telemetry snapshot.
    for name, mgr in everything:
        reg = csr.register(name, mgr)
        if name == "cmd":
            continue
        if (mgr is not None and mgr >= n) or not rw_mask(reg):
            await csr.write(name, 0xFFFFFFFF, mgr)
    await check_all("after writes to read-only registers and absent windows")

    # WSTRB: each byte lane alone, on a register whose field spans three.
    for lane in range(4):
        await csr.write_word(regs.manager_address(0, "rd_tb_cap"), 0xFFFFFFFF, 1 << lane)
        got = await csr.read("rd_tb_cap", 0)
        want = (0xFF << 8 * lane) & 0x00FFFFFF
        assert got == want, f"byte lane {lane}: rd_tb_cap reads 0x{got:08X}, expected 0x{want:08X}"
        await csr.write("rd_tb_cap", 0, 0)

    # Unmapped addresses read zero and ignore writes, with OKAY (Csr checks it).
    unmapped = [*UNMAPPED_GLOBAL, *UNMAPPED_ABOVE] + [
        regs.MGR_BASE + i * regs.MGR_SPACING + offset
        for i in (0, n - 1)
        for offset in UNMAPPED_IN_WINDOW
    ]
    for address in unmapped:
        await csr.write_word(address, 0xFFFFFFFF)
        got = await csr.read_word(address)
        assert got == 0, f"unmapped 0x{address:04X} reads 0x{got:08X}"
    await check_all("after writes to unmapped addresses")

    # The settings at reset forward traffic (FR-22): nothing above broke that.
    await bench.masters[0].write(bench.region(0), b"\x5a" * 16)
    assert (await bench.masters[0].read(bench.region(0), 16)).data == b"\x5a" * 16

    # CMD's bits pulse and read zero; the snapshot they took is checked
    # against the bench's count (telemetry.check, in drain below).
    await csr.write("cmd", 0xFFFFFFFF)
    got = await csr.read("cmd")
    assert got == 0, f"cmd reads 0x{got:08X} after a write"
    await bench.drain()


# --- Errors and interrupt ---------------------------------------------------


async def wait_for_errors(bench: TopBench, bits: int) -> int:
    """Poll ERR_STATUS until every bit in `bits` is set; returns it."""
    status = 0
    for _ in range(POLL_CYCLES // 20):
        status = await bench.csr.read("err_status")
        if status & bits == bits:
            return status
        await ClockCycles(bench.dut.aclk, 10)
    raise AssertionError(f"ERR_STATUS is 0x{status:02X}, expected bits 0x{bits:02X}")


def err_bit(name: str) -> int:
    return regs.GLOBAL["err_status"].field(name).mask


def err_info(**fields: int) -> int:
    return word(regs.GLOBAL["err_info"], valid=1, **fields)


async def irq_after_settling(bench: TopBench) -> int:
    await ClockCycles(bench.dut.aclk, 3)  # the interrupt is a register
    await RisingEdge(bench.dut.aclk)
    level = int(bench.dut.irq.value)
    status = await bench.csr.field("status", "irq")
    assert status == level, "STATUS.IRQ differs from the irq output"
    return level


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def invalid_prefix(dut: Any) -> None:
    """T-ERR-1: with N = 5, prefixes 5 to 7 name no manager."""
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng)
    await bench.start()
    s_id = bench.s_id_width
    r_id, b_id = (6 << s_id) | 2, (7 << s_id) | 1

    bench.downstream.inject_read(r_id, beats=3)
    status = await wait_for_errors(bench, err_bit("r_id_invalid"))
    assert status == err_bit("r_id_invalid")
    assert await bench.csr.read("err_info") == err_info(err_type=0, mgr=6, dn_id=r_id)

    bench.downstream.inject_write_response(b_id)
    status = await wait_for_errors(bench, err_bit("b_id_invalid"))
    assert status == err_bit("r_id_invalid") | err_bit("b_id_invalid")
    # The first error stays in ERR_INFO.
    assert await bench.csr.read("err_info") == err_info(err_type=0, mgr=6, dn_id=r_id)

    # Normal traffic is unaffected, and nothing was delivered upstream.
    for i in range(bench.n):
        await bench.masters[i].write(bench.region(i), bytes([i]) * 32)
        assert (await bench.masters[i].read(bench.region(i), 32)).data == bytes([i]) * 32
    await bench.drain()


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def unexpected_response(dut: Any) -> None:
    """T-ERR-2 and T-ERR-3: responses for managers with nothing outstanding,
    while another manager is busy; interrupt enables; ERR_INFO capture and
    clear."""
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng)
    await bench.start()
    csr, s_id = bench.csr, bench.s_id_width

    async def busy_manager() -> None:
        for k in range(20):
            data = rng.randbytes(64)
            await bench.masters[0].write(bench.region(0) + 64 * k, data)
            assert (await bench.masters[0].read(bench.region(0) + 64 * k, 64)).data == data

    traffic = cocotb.start_soon(busy_manager())
    # Managers other than 0 are idle; the low ID bits are any that fit.
    r_mgr, b_mgr, id_mask = bench.n - 1, 1, (1 << s_id) - 1

    # Only the B error may interrupt.
    await csr.write("irq_en", err_bit("b_unexpected"))
    r_id = (r_mgr << s_id) | (3 & id_mask)
    bench.downstream.inject_read(r_id, beats=2)
    await wait_for_errors(bench, err_bit("r_unexpected"))
    assert await irq_after_settling(bench) == 0, "a disabled error raised the interrupt"
    assert await csr.read("err_info") == err_info(err_type=1, mgr=r_mgr, dn_id=r_id)

    b_id = (b_mgr << s_id) | (5 & id_mask)
    bench.downstream.inject_write_response(b_id)
    await wait_for_errors(bench, err_bit("b_unexpected"))
    assert await irq_after_settling(bench) == 1, "an enabled error did not raise the interrupt"

    # Enables gate the level, whatever the status.
    await csr.write("irq_en", 0)
    assert await irq_after_settling(bench) == 0
    await csr.write("irq_en", err_bit("r_unexpected"))
    assert await irq_after_settling(bench) == 1

    # Clearing one bit leaves the other, and ERR_INFO keeps the first error.
    await csr.write("err_status", err_bit("r_unexpected"))
    assert await csr.read("err_status") == err_bit("b_unexpected")
    assert await irq_after_settling(bench) == 0
    assert await csr.read("err_info") == err_info(err_type=1, mgr=r_mgr, dn_id=r_id)

    # Clearing the last bit clears ERR_INFO; the next error is captured.
    await csr.write("err_status", 0xFFFFFFFF)
    assert await csr.read("err_status") == 0
    assert await csr.read("err_info") == 0
    bench.downstream.inject_write_response(b_id)
    await wait_for_errors(bench, err_bit("b_unexpected"))
    assert await csr.read("err_info") == err_info(err_type=3, mgr=b_mgr, dn_id=b_id)

    await traffic
    await bench.drain()


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def error_responses_pass_through(dut: Any) -> None:
    """T-ERR-4: SLVERR and DECERR reach the manager unchanged (the scoreboard
    compares every response) and are not MemScheduler errors."""
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=ERRORS)
    await bench.start()

    async def manager(i: int) -> None:
        for k in range(16):
            address = bench.region(i) + 256 * k
            await bench.masters[i].write(address, rng.randbytes(32))
            await bench.masters[i].read(address, 32)

    tasks = [cocotb.start_soon(manager(i)) for i in range(bench.n)]
    for task in tasks:
        await task
    await bench.drain()
    assert bench.downstream.stats.errors > 0, "the profile produced no error responses"
    assert await bench.csr.read("err_status") == 0


def run(test: str, config: str, **parameters: int) -> None:
    top.run("verif.tests.top.test_registers", test, config, parameters=parameters)


@pytest.mark.req("FR-21", "FR-26")
@pytest.mark.parametrize("config", top.configs())
def test_t_ctl_1_registers(config: str) -> None:
    run("registers", config, SOURCE_REV=SOURCE_REV)


@pytest.mark.req("FR-23")
def test_t_err_1_invalid_prefix() -> None:
    run("invalid_prefix", "CFG-NPOT", UNCHECKED_DOWNSTREAM=1)


@pytest.mark.req("FR-21", "FR-23")
@pytest.mark.parametrize("config", top.configs())
def test_t_err_2_3_unexpected_response_and_interrupt(config: str) -> None:
    run("unexpected_response", config, UNCHECKED_DOWNSTREAM=1)


@pytest.mark.req("FR-2", "FR-4")
@pytest.mark.parametrize("config", top.configs())
def test_t_err_4_error_responses(config: str) -> None:
    run("error_responses_pass_through", config)
