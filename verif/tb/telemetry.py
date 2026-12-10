# Copyright (c) 2026 The MemScheduler authors
#
# telemetry: reads MemScheduler's telemetry snapshot over the control port
# and compares it with the bench's own count (tb_telemetry_ref in the
# wrapper), for T-TEL-1 at the end of every top-level test and for T-TEL-2.
# Requests and bytes are also compared with the downstream port, as the
# fan-in scoreboard saw it, which needs no internal signal at all.
# Requirements: FR-25, NFR-13

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cocotb.triggers import ClockCycles

from memscheduler import regs
from verif.tb.csr import Csr

# The counters of one manager and direction, in the order of the bench's
# reference (TEL_* in msch_pkg) and named as their registers.
COUNTERS = (
    "reqs",
    "bytes",
    "occ_acc",
    "queue_acc",
    "stall_down",
    "stall_limit",
    "stall_budget",
    "stall_arb",
    "stall_wdata",
)
DIRECTIONS = ("rd", "wr")  # DIR_RD, DIR_WR
WORD_64 = (1 << 64) - 1
# From the CMD write's response until the command has reached telemetry; a
# counter read made earlier would also be correct, because the design holds
# it until the snapshot is written.
SETTLE_CYCLES = 4


class TelemetryError(AssertionError):
    """A telemetry counter disagrees with the bench's count."""


@dataclass
class Snapshot:
    """One set of telemetry values: per manager and direction a dict by
    counter name (head_wait_max among them), and the global counters."""

    managers: list[dict[str, dict[str, int]]] = field(default_factory=list)
    cycles: int = 0
    w_hol_stall: int = 0


def present(direction: str) -> tuple[str, ...]:
    """The values that exist for a direction: reads have no write-data stall."""
    names = COUNTERS if direction == "wr" else COUNTERS[:-1]
    return (*names, "head_wait_max")


async def read_snapshot(csr: Csr, managers: int) -> Snapshot:
    """Read every snapshot register over the control port."""

    async def pair(name: str, mgr: int | None = None) -> int:
        low = await csr.read(f"{name}_lo", mgr)
        high = await csr.read(f"{name}_hi", mgr)
        return high << 32 | low

    snap = Snapshot(cycles=await pair("cycles"), w_hol_stall=await pair("w_hol_stall"))
    for m in range(managers):
        per_dir: dict[str, dict[str, int]] = {}
        for d in DIRECTIONS:
            values = {name: await pair(f"{d}_{name}", m) for name in present(d)[:-1]}
            values["head_wait_max"] = await csr.read(f"{d}_head_wait_max", m)
            per_dir[d] = values
        snap.managers.append(per_dir)
    return snap


def reference(dut: Any, managers: int) -> Snapshot:
    """The bench's own count at its last snapshot (tb_telemetry_ref)."""
    ref = dut.u_tel_ref
    snap = Snapshot(cycles=int(ref.cycles_snap_q.value), w_hol_stall=int(ref.w_hol_snap_q.value))
    for m in range(managers):
        per_dir: dict[str, dict[str, int]] = {}
        for index, d in enumerate(DIRECTIONS):
            scope = ref.gen_mgr[m].gen_dir[index]
            packed = int(scope.snap_q.value)
            values = {
                name: packed >> (64 * k) & WORD_64
                for k, name in enumerate(COUNTERS)
                if name in present(d)
            }
            values["head_wait_max"] = int(scope.wait_max_snap_q.value)
            per_dir[d] = values
        snap.managers.append(per_dir)
    return snap


async def take(dut: Any, csr: Csr, *, clear: bool = False) -> None:
    """Write CMD (snapshot, and clear if asked) and wait until the snapshot
    registers hold the result."""
    command = regs.GLOBAL["cmd"]
    word = command.field("snapshot").put(1)
    if clear:
        word |= command.field("clear").put(1)
    await csr.write("cmd", word)
    await ClockCycles(dut.aclk, SETTLE_CYCLES)


def compare(actual: Snapshot, expected: Snapshot, width: int, what: str) -> None:
    """Every value of `actual` equals `expected` modulo 2^width (32 bits for
    the head-wait maxima, which saturate instead)."""
    mask = (1 << width) - 1
    problems = []
    for name in ("cycles", "w_hol_stall"):
        got, want = getattr(actual, name), getattr(expected, name) & mask
        if got != want:
            problems.append(f"{name.upper()} is {got}, expected {want}")
    for m, (got_m, want_m) in enumerate(zip(actual.managers, expected.managers, strict=True)):
        for d in DIRECTIONS:
            for name in present(d):
                got = got_m[d][name]
                want = want_m[d][name] if name == "head_wait_max" else want_m[d][name] & mask
                if got != want:
                    problems.append(
                        f"manager {m} {d.upper()}_{name.upper()} is {got}, expected {want}"
                    )
    if problems:
        raise TelemetryError(f"{what}: " + "; ".join(problems))


async def check(bench: Any) -> Snapshot | None:
    """T-TEL-1: take a snapshot and compare every counter with the bench's
    count, and requests and bytes with the downstream port unless the test
    cleared the counters. Without telemetry, every telemetry word reads zero.
    Returns the snapshot read, if telemetry is present."""
    dut, csr, n = bench.dut, bench.csr, bench.n
    present_bit = await csr.field("hw_cfg0", "telemetry")
    width = await csr.field("hw_cfg0", "counter_width")
    if not bench.cfg["TELEMETRY_EN"]:
        if present_bit or width:
            raise TelemetryError(f"HW_CFG0 reports telemetry {present_bit}, width {width}")
        await take(dut, csr)
        actual = await read_snapshot(csr, n)
        compare(actual, Snapshot([zeros() for _ in range(n)]), 64, "telemetry absent")
        return None
    if present_bit != 1 or width != bench.cfg["COUNTER_WIDTH"]:
        raise TelemetryError(f"HW_CFG0 reports telemetry {present_bit}, width {width}")
    await take(dut, csr)
    actual = await read_snapshot(csr, n)
    compare(actual, reference(dut, n), width, "T-TEL-1")
    if not int(dut.u_tel_ref.cleared_q.value):
        issued = bench.scoreboard.issued()
        port = Snapshot([zeros() for _ in range(n)])
        for m in range(n):
            for d, channel in zip(DIRECTIONS, ("ar", "aw"), strict=True):
                port.managers[m][d]["reqs"] = issued[channel][m][0]
                port.managers[m][d]["bytes"] = issued[channel][m][1]
        for m in range(n):
            for d in DIRECTIONS:
                for name in ("reqs", "bytes"):
                    want = port.managers[m][d][name] & ((1 << width) - 1)
                    got = actual.managers[m][d][name]
                    if got != want:
                        raise TelemetryError(
                            f"T-TEL-1: manager {m} {d.upper()}_{name.upper()} is {got}; "
                            f"the downstream port saw {want}"
                        )
    return actual


def zeros() -> dict[str, dict[str, int]]:
    return {d: dict.fromkeys(present(d), 0) for d in DIRECTIONS}
