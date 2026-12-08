# Copyright (c) 2026 The MemScheduler authors
#
# downstream agent: connects a Downstream model (verif/tb/models) to the
# subordinate side of a simulated AXI4 port. Outputs change at falling clock
# edges, and handshakes are read once the other side has settled, so the agent
# works both with DUT outputs from flip-flops and with cocotb drivers that act
# at rising edges.

from __future__ import annotations

from typing import Any

import cocotb
from cocotb.task import Task
from cocotb.triggers import FallingEdge, ReadOnly

from verif.tb.models.downstream import SIGNALS, Downstream

# The handshake outputs, held low during reset (AXI-RST-1, AXI-RST-2).
HANDSHAKE_OUTPUTS = ("awready", "wready", "bvalid", "arready", "rvalid")


class DownstreamAgent:
    """Runs `model` on the port whose signals are `<prefix>_<signal>` on `dut`,
    clocked by `dut.aclk` and reset by `dut.aresetn`."""

    def __init__(self, dut: Any, prefix: str, model: Downstream) -> None:
        self.model = model
        self._clock = dut.aclk
        self._reset_n = dut.aresetn
        self._signals = {name: getattr(dut, f"{prefix}_{name}") for name in SIGNALS}
        width = len(self._signals["wdata"])
        if width != model.data_width:
            raise ValueError(f"port data width {width} differs from the model's {model.data_width}")
        self._task: Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = cocotb.start_soon(self._run())

    def _get(self, name: str) -> int:
        return int(self._signals[name].value)

    async def _run(self) -> None:
        while True:
            await FallingEdge(self._clock)
            if not int(self._reset_n.value):
                self.model.reset()
                for name in HANDSHAKE_OUTPUTS:
                    self._signals[name].value = 0
                continue
            for name, value in self.model.outputs().items():
                self._signals[name].value = value
            await ReadOnly()
            self.model.sample(self._get)
