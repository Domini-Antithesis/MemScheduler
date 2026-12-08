# Copyright (c) 2026 The MemScheduler authors
#
# register_checks: expected register values for the tests, from the register
# model generated from regs/memscheduler.rdl and the configuration, never from
# the RTL; and whole-map checks built on them.

from __future__ import annotations

import random

from memscheduler import regs
from verif.tb.top import TopBench


def log2(n: int) -> int:
    return n.bit_length() - 1


def word(reg: regs.Register, **fields: int) -> int:
    return sum(reg.field(name).put(value) for name, value in fields.items())


def expected_after_reset(cfg: dict[str, int], name: str, mgr: int | None) -> int:
    """The value a register reads just after reset, while idle."""
    n = cfg["NUM_MANAGERS"]
    if mgr is not None and mgr >= n:
        return 0  # an absent manager's window reads zero
    reg = regs.GLOBAL[name] if mgr is None else regs.MANAGER[name]
    if name == "hw_cfg0":
        return word(
            reg,
            num_managers=n,
            s_id_width=cfg["S_ID_WIDTH"],
            data_bytes_log2=log2(cfg["DATA_WIDTH"] // 8),
            addr_width=cfg["ADDR_WIDTH"],
            telemetry=cfg["TELEMETRY_EN"],
            counter_width=cfg["COUNTER_WIDTH"] if cfg["TELEMETRY_EN"] else 0,
        )
    if name == "hw_cfg1":
        r_buf = cfg["R_BUF_DEPTH"]
        return word(
            reg,
            ar_queue_depth_log2=log2(cfg["AR_QUEUE_DEPTH"]),
            aw_queue_depth_log2=log2(cfg["AW_QUEUE_DEPTH"]),
            w_fifo_depth_log2=log2(cfg["W_FIFO_DEPTH"]),
            r_buf_depth_log2=log2(r_buf) if r_buf else 0,
            max_rd_outstanding=cfg["MAX_RD_OUTSTANDING"],
            max_wr_outstanding=cfg["MAX_WR_OUTSTANDING"],
        )
    if name == "source_rev":
        return cfg.get("SOURCE_REV", 0)
    if name in ("status", "mgr_status1"):
        return word(reg, idle=1)  # idle, no interrupt, nothing outstanding
    if reg.reset is not None:
        return reg.reset
    return 0  # live values that are zero when idle: levels, buckets; snapshots not yet taken


def every_register(n_windows: int) -> list[tuple[str, int | None]]:
    return [(name, None) for name in regs.GLOBAL] + [
        (name, i) for i in range(n_windows) for name in regs.MANAGER
    ]


def rw_mask(reg: regs.Register) -> int:
    return sum(f.mask for f in reg.fields if f.access == "RW")


async def check_reset_values(bench: TopBench, note: str) -> None:
    """Every register of every window reads its value after reset (idle)."""
    for name, mgr in every_register(regs.MGR_COUNT):
        got = await bench.csr.read(name, mgr)
        want = expected_after_reset(bench.cfg, name, mgr)
        where = name if mgr is None else f"mgr[{mgr}].{name}"
        assert got == want, f"{note}: {where} reads 0x{got:08X}, expected 0x{want:08X}"


async def scramble(bench: TopBench, rng: random.Random) -> None:
    """Random values in every read-write register of the present windows."""
    for name, mgr in every_register(bench.n):
        if rw_mask(bench.csr.register(name, mgr)):
            await bench.csr.write(name, rng.getrandbits(32), mgr)
