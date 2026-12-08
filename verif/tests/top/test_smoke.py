# Copyright (c) 2026 The MemScheduler authors
#
# T-SMK-1: out of reset, with no register access, every manager completes one
# write and one read, and reads back what it wrote. The
# scoreboard checks every transaction on its way through.
# Requirements: FR-1, FR-22

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest

from verif.tb import top
from verif.tb.top import TopBench


@cocotb.test(timeout_time=50, timeout_unit="us")
async def one_write_one_read_per_manager(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng)
    await bench.start()

    async def manager(i: int) -> None:
        address = bench.region(i) + 0x40
        data = rng.randbytes(64)
        await bench.masters[i].write(address, data)
        readback = await bench.masters[i].read(address, len(data))
        assert readback.data == data, f"manager {i} read back different data"
        assert bench.downstream.memory.read(address, len(data)) == data

    tasks = [cocotb.start_soon(manager(i)) for i in range(bench.n)]
    for task in tasks:
        await task
    await bench.drain()
    assert [c.b_responses for c in bench.scoreboard.counts] == [1] * bench.n


@pytest.mark.req("FR-1", "FR-22")
@pytest.mark.parametrize("config", top.configs())
def test_t_smk_1_smoke(config: str) -> None:
    top.run("verif.tests.top.test_smoke", "one_write_one_read_per_manager", config)
