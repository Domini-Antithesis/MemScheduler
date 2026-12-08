# Copyright (c) 2026 The MemScheduler authors
#
# sampler: feeds PortMonitors from simulated ports. Once per clock cycle,
# after the falling edge and once every driver has settled, it reads each port
# as the next rising edge will see it. While aresetn is low it reports reset
# instead, so that listeners can forget transactions in flight.

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.task import Task
from cocotb.triggers import FallingEdge, ReadOnly

from verif.tb.monitors.axi import PortMonitor


class _Port:
    def __init__(self, scope: Any, prefix: str, monitor: PortMonitor) -> None:
        self.monitor = monitor
        self._scope = scope
        self._prefix = prefix
        self._handles: dict[str, Any] = {}

    def get(self, name: str) -> int:
        handle = self._handles.get(name)
        if handle is None:
            handle = self._handles[name] = getattr(self._scope, f"{self._prefix}_{name}")
        return int(handle.value)


class Sampler:
    """Samples every added port once per cycle of `dut.aclk`."""

    def __init__(self, dut: Any) -> None:
        self._clock = dut.aclk
        self._reset_n = dut.aresetn
        self._ports: list[_Port] = []
        self._reset_listeners: list[Callable[[], None]] = []
        self._task: Task[None] | None = None
        self.cycle = 0  # cycles out of reset since the start of the test

    def add(self, scope: Any, prefix: str, monitor: PortMonitor) -> None:
        """Monitor the port whose signals are `<prefix>_<AXI name>` in `scope`."""
        self._ports.append(_Port(scope, prefix, monitor))

    def on_reset(self, listener: Callable[[], None]) -> None:
        self._reset_listeners.append(listener)

    def start(self) -> None:
        if self._task is None:
            self._task = cocotb.start_soon(self._run())

    async def _run(self) -> None:
        while True:
            await FallingEdge(self._clock)
            await ReadOnly()
            if not int(self._reset_n.value):
                for listener in self._reset_listeners:
                    listener()
                continue
            self.cycle += 1
            for port in self._ports:
                port.monitor.sample(self.cycle, port.get)
