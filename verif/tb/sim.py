# Copyright (c) 2026 The MemScheduler authors
#
# sim: clock and reset for cocotb tests. Every testbench uses `aclk` and the
# synchronous active-low `aresetn`.

from __future__ import annotations

import json
import os
from typing import Any

from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

from verif.tb.runner import PARAMETERS_ENV

CLOCK_PERIOD_NS = 10
RESET_CYCLES = 2  # NFR-15: reset is held for at least 2 cycles


def parameters() -> dict[str, int]:
    """The HDL parameters this model was built with (set by verif.tb.runner)."""
    return json.loads(os.environ.get(PARAMETERS_ENV, "{}"))


async def start(dut: Any, reset_cycles: int = RESET_CYCLES) -> None:
    """Start the clock and apply reset. Returns just after the first clock
    edge at which `aresetn` is sampled high.

    The bench declares `aclk` and `aresetn` as variables that start at 0 (see
    verif/tb/hdl). The clock starts low too, so the first rising edge comes
    half a period in, with reset already settled in every module."""
    dut.aresetn.value = 0
    Clock(dut.aclk, CLOCK_PERIOD_NS, unit="ns").start(start_high=False)
    await ClockCycles(dut.aclk, reset_cycles)
    dut.aresetn.value = 1
    await RisingEdge(dut.aclk)
