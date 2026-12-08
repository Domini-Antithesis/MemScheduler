# Copyright (c) 2026 The MemScheduler authors
#
# csr: register access over the control port by register and field name,
# using the register model generated from regs/memscheduler.rdl. Every access
# must end with an OKAY response; anything else fails the test.

from __future__ import annotations

from typing import Any

from cocotbext.axi import AxiLiteBus, AxiLiteMaster, AxiResp

from memscheduler import regs

WORD = 4


class CsrError(AssertionError):
    """A control-port access did not respond OKAY."""


class Csr:
    """The control port of tb_memscheduler, driven by a cocotbext-axi
    AxiLiteMaster. Registers are named as in the register model: a global
    register by name, a manager window's register by name and manager index."""

    def __init__(self, dut: Any) -> None:
        for name in ("awvalid", "wvalid", "bready", "arvalid", "rready"):
            getattr(dut, f"s_axil_{name}").value = 0
        self.master = AxiLiteMaster(
            AxiLiteBus.from_prefix(dut, "s_axil"),
            dut.aclk,
            dut.aresetn,
            reset_active_level=False,
        )

    @staticmethod
    def register(name: str, mgr: int | None = None) -> regs.Register:
        return regs.GLOBAL[name] if mgr is None else regs.MANAGER[name]

    @staticmethod
    def address(name: str, mgr: int | None = None) -> int:
        return regs.global_address(name) if mgr is None else regs.manager_address(mgr, name)

    # --- Raw word access ----------------------------------------------------

    async def read_word(self, address: int) -> int:
        response = await self.master.read(address, WORD)
        if response.resp != AxiResp.OKAY:
            raise CsrError(f"read of 0x{address:04X} responded {response.resp!r}")
        return int.from_bytes(response.data, "little")

    async def write_word(self, address: int, value: int, strobe: int = 0xF) -> None:
        data = value.to_bytes(WORD, "little")
        if strobe == 0xF:
            response = await self.master.write(address, data)
        else:
            # cocotbext-axi derives WSTRB from the byte span: write the
            # enabled bytes as contiguous runs.
            for start, run in _runs(strobe):
                response = await self.master.write(address + start, data[start : start + run])
                if response.resp != AxiResp.OKAY:
                    break
        if response.resp != AxiResp.OKAY:
            raise CsrError(f"write of 0x{address:04X} responded {response.resp!r}")

    # --- By name ------------------------------------------------------------

    async def read(self, name: str, mgr: int | None = None) -> int:
        return await self.read_word(self.address(name, mgr))

    async def write(self, name: str, value: int, mgr: int | None = None) -> None:
        await self.write_word(self.address(name, mgr), value)

    async def field(self, name: str, field: str, mgr: int | None = None) -> int:
        return self.register(name, mgr).field(field).get(await self.read(name, mgr))

    async def update(self, name: str, mgr: int | None = None, **fields: int) -> None:
        """Read-modify-write the named fields of a read-write register."""
        reg = self.register(name, mgr)
        word = await self.read(name, mgr)
        for field_name, value in fields.items():
            f = reg.field(field_name)
            if f.access != "RW":
                raise ValueError(f"{name}.{field_name} is {f.access}, not RW")
            word = (word & ~f.mask) | f.put(value)
        await self.write(name, word, mgr)


def _runs(strobe: int) -> list[tuple[int, int]]:
    """Contiguous runs of set bits in a 4-bit strobe, as (first byte, length)."""
    runs: list[tuple[int, int]] = []
    byte = 0
    while byte < WORD:
        if strobe >> byte & 1:
            start = byte
            while byte < WORD and strobe >> byte & 1:
                byte += 1
            runs.append((start, byte - start))
        else:
            byte += 1
    return runs
