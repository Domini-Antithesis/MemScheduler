# Copyright (c) 2026 The MemScheduler authors
#
# checker: reads the rule flags of an msch_axi_checker instance. Benches that
# build without MSCH_ASSERTIONS (checker and model self-tests) watch the flags
# instead of stopping at the first failed assertion.

from __future__ import annotations

from typing import Any

from cocotb.triggers import FallingEdge, ReadOnly

FLAGS = (
    "v_rst_1", "v_rst_2", "v_hs_1", "v_hs_2", "v_hs_3", "v_hs_4",
    "v_addr_1", "v_addr_2", "v_addr_3", "v_addr_4", "v_addr_5", "v_addr_6", "v_addr_7",
    "v_w_1", "v_r_1", "v_r_2", "v_b_1", "v_resp_1", "v_chk_1",
)  # fmt: skip


def raised(checker: Any) -> set[str]:
    """The flags `checker` raises in the current cycle."""
    return {flag for flag in FLAGS if int(getattr(checker, flag).value)}


async def record(checker: Any, clock: Any, seen: list[str]) -> None:
    """Append every flag `checker` raises, once per cycle, until cancelled.
    Flags are read mid-cycle, after the inputs have settled."""
    while True:
        await FallingEdge(clock)
        await ReadOnly()
        seen.extend(sorted(raised(checker)))
