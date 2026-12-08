# Copyright (c) 2026 The MemScheduler authors
#
# upstream agent: connects an Upstream manager model (verif/tb/models) to the
# manager side of a simulated AXI4 port. Like the downstream agent, it drives
# at falling clock edges and reads handshakes once the port has settled. Only
# signals whose value changes are written, which keeps simulator traffic low.

from __future__ import annotations

from typing import Any

import cocotb
from cocotb.task import Task
from cocotb.triggers import Event, FallingEdge, ReadOnly

from verif.tb.models.upstream import DRIVEN, HANDSHAKE_OUTPUTS, Transaction, Upstream


class UpstreamAgent:
    """Runs `model` on the port whose signals are `<prefix>_<signal>` in
    `scope`, clocked by `clock` and reset by the active-low `reset_n`."""

    def __init__(self, scope: Any, prefix: str, model: Upstream, clock: Any, reset_n: Any) -> None:
        self.model = model
        self._clock = clock
        self._reset_n = reset_n
        self._handles = {name: getattr(scope, f"{prefix}_{name}") for name in DRIVEN}
        self._inputs: dict[str, Any] = {}
        self._scope = scope
        self._prefix = prefix
        self._driven: dict[str, int] = {}
        width = len(self._handles["wdata"])
        if width != model.data_width:
            raise ValueError(f"port data width {width} differs from the model's {model.data_width}")
        self._task: Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = cocotb.start_soon(self._run())

    async def transact(self, txn: Transaction) -> Transaction:
        """Submit `txn` and wait until it completes."""
        done = Event()
        previous = txn.on_done

        def finished(t: Transaction) -> None:
            if previous is not None:
                previous(t)
            done.set()

        txn.on_done = finished
        self.model.submit(txn)
        await done.wait()
        return txn

    def _drive(self, name: str, value: int) -> None:
        if self._driven.get(name) != value:
            self._handles[name].value = value
            self._driven[name] = value

    def _get(self, name: str) -> int:
        handle = self._inputs.get(name)
        if handle is None:
            handle = self._inputs[name] = getattr(self._scope, f"{self._prefix}_{name}")
        return int(handle.value)

    async def _run(self) -> None:
        while True:
            await FallingEdge(self._clock)
            if not int(self._reset_n.value):
                self.model.reset()
                for name in HANDSHAKE_OUTPUTS:
                    self._drive(name, 0)
                continue
            for name, value in self.model.outputs().items():
                self._drive(name, value)
            await ReadOnly()
            self.model.sample(self._get)
