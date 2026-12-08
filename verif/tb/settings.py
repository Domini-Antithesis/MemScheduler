# Copyright (c) 2026 The MemScheduler authors
#
# settings: random register writes that change MemScheduler's behaviour while
# traffic runs, for T-ARB-2, T-CTL-3 and the random configuration of T-RND-1,
# and a write that lets every manager move again.

from __future__ import annotations

import random

from cocotb.triggers import ClockCycles

from verif.tb.models.arbiter import LEVELS
from verif.tb.top import TopBench


async def write_arbitration_setting(bench: TopBench, rng: random.Random) -> None:
    """One random write to a level, a stride or a cost unit."""
    csr, n = bench.csr, bench.n
    choice = rng.random()
    if choice < 0.2:
        await csr.update("ctrl", **{rng.choice(("rd_cost", "wr_cost")): rng.randrange(4)})
    elif choice < 0.6:
        await csr.update("mgr_ctrl", rng.randrange(n), prio=rng.randrange(LEVELS))
    else:
        stride = rng.choice((0, 1, 2, 16, 255, rng.randrange(256)))
        await csr.update("mgr_stride", rng.randrange(n), stride=stride)


async def write_any_setting(bench: TopBench, rng: random.Random) -> None:
    """One random write to any register that changes behaviour, except the
    QoS override (its effect on AxQOS is T-CTL-4's)."""
    csr, n, b = bench.csr, bench.n, bench.bus_bytes
    m = rng.randrange(n)
    d = rng.choice(("rd", "wr"))
    choice = rng.random()
    if choice < 0.35:
        await write_arbitration_setting(bench, rng)
    elif choice < 0.5:
        await csr.update("mgr_limit", m, **{f"{d}_limit": rng.choice((0, 1, 2, 3, 255))})
    elif choice < 0.65:
        await csr.update(f"{d}_tb_rate", m, rate=rng.randint(b // 2, 4 * b))
        await csr.update(f"{d}_tb_cap", m, cap=rng.choice((1, b, 64 * b, rng.randint(1, 1 << 16))))
        await csr.update("mgr_ctrl", m, **{f"{d}_tb_en": rng.randrange(2)})
    elif choice < 0.72:
        await csr.update("reg_period", period=rng.choice((0, 1, 4, 16, 64)))
    elif choice < 0.82:
        await csr.update("mgr_ctrl", m, wgate_en=rng.randrange(2))
    elif choice < 0.95:
        await csr.update("mgr_ctrl", m, enable=0)
        await ClockCycles(bench.dut.aclk, rng.randint(1, 200))
        await csr.update("mgr_ctrl", m, enable=1)
    else:
        await csr.update("ctrl", enable=0)
        await ClockCycles(bench.dut.aclk, rng.randint(1, 100))
        await csr.update("ctrl", enable=1)


async def permissive(bench: TopBench) -> None:
    """Every manager admitted, uncapped and unthrottled, so traffic can finish."""
    csr = bench.csr
    await csr.update("ctrl", enable=1)
    for m in range(bench.n):
        await csr.update("mgr_ctrl", m, enable=1, rd_tb_en=0, wr_tb_en=0)
        await csr.update("mgr_limit", m, rd_limit=255, wr_limit=255)
