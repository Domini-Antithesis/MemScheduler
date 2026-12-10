# Copyright (c) 2026 The MemScheduler authors
#
"""A small driver for MemScheduler over any 32-bit register bus, following
the programming sequences of the register map.

The driver needs only an object with `read(offset)` and `write(offset,
value)` for 32-bit words at byte offsets in the 8 KiB control window
(`Bus`); how the words reach the hardware is the platform's business.

    ms = MemScheduler(bus)
    hw = ms.discover()                        # checks ID and the major version
    ms.set_weights({1: 4, 2: 2, 3: 1})        # strides from weights
    ms.set_priority(0, 1)
    ms.set_caps({(0, "rd"): 600e6}, clock_hz=75e6, max_burst_bytes=64)
    ms.start_interval()
    ...                                       # let the interval pass
    interval = ms.end_interval()
    interval.bandwidth(0, "rd", 75e6)         # bytes per second

Telemetry means are exact in steady state; at an interval's edges the
transactions in flight move them by at most the change in outstanding count
divided by the requests.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from memscheduler import helpers, regs

ID_VALUE = 0x4D53_4348  # "MSCH"
SUPPORTED_MAJOR = 1
DIRECTIONS = ("rd", "wr")
LEVELS = 4  # MGR_CTRL.PRIO, 3 highest
# The per-manager counters of each direction, as named in the register map.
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
STALL_CAUSES = ("down", "limit", "budget", "arb", "wdata")


class Bus(Protocol):
    """32-bit register access at byte offsets of the control window."""

    def read(self, offset: int) -> int: ...

    def write(self, offset: int, value: int) -> None: ...


class DriverError(RuntimeError):
    """The hardware is not a supported MemScheduler, or a request does not fit it."""


@dataclass(frozen=True)
class HwConfig:
    """What discovery reads: the version and the parameters the IP was built with."""

    version: tuple[int, int, int]
    source_rev: int
    managers: int
    s_id_width: int
    data_bytes: int
    addr_width: int
    telemetry: bool
    counter_width: int
    ar_queue_depth: int
    aw_queue_depth: int
    w_fifo_depth: int
    r_buf_depth: int  # 0: cut-through reads
    max_rd_outstanding: int
    max_wr_outstanding: int


@dataclass
class Counters:
    """One manager's counts in one direction over an interval."""

    reqs: int = 0
    bytes: int = 0
    occ_acc: int = 0
    queue_acc: int = 0
    stall_down: int = 0
    stall_limit: int = 0
    stall_budget: int = 0
    stall_arb: int = 0
    stall_wdata: int = 0  # writes only
    head_wait_max: int = 0


@dataclass
class Interval:
    """Every telemetry count of one measured interval, with the metrics
    software derives from them."""

    cycles: int
    w_hol_stall: int
    managers: list[dict[str, Counters]] = field(default_factory=list)

    def counters(self, manager: int, direction: str) -> Counters:
        return self.managers[manager][direction]

    def bandwidth(self, manager: int, direction: str, clock_hz: float) -> float:
        """Committed bytes per second."""
        return (
            self.counters(manager, direction).bytes / self.cycles * clock_hz if self.cycles else 0.0
        )

    def latency(self, manager: int, direction: str) -> float | None:
        """Mean cycles from commit to completion downstream: the latency
        behind MemScheduler. None without requests."""
        c = self.counters(manager, direction)
        return c.occ_acc / c.reqs if c.reqs else None

    def queueing_delay(self, manager: int, direction: str) -> float | None:
        """Mean cycles from upstream acceptance to commit: the delay inside
        MemScheduler. None without requests."""
        c = self.counters(manager, direction)
        return c.queue_acc / c.reqs if c.reqs else None

    def stall_fraction(self, manager: int, direction: str, cause: str) -> float:
        """Fraction of the interval the manager's head request waited for
        `cause`: one of STALL_CAUSES."""
        if cause not in STALL_CAUSES:
            raise ValueError(f"unknown stall cause {cause!r}; one of {STALL_CAUSES}")
        stalled = getattr(self.counters(manager, direction), f"stall_{cause}")
        return stalled / self.cycles if self.cycles else 0.0


class MemScheduler:
    """One MemScheduler behind `bus`. Call `discover` first."""

    def __init__(self, bus: Bus) -> None:
        self.bus = bus
        self._hw: HwConfig | None = None

    # --- Register access by name ----------------------------------------------

    def read(self, name: str, manager: int | None = None) -> int:
        return self.bus.read(_address(name, manager))

    def write(self, name: str, value: int, manager: int | None = None) -> None:
        self.bus.write(_address(name, manager), value)

    def update(self, name: str, manager: int | None = None, **fields: int) -> None:
        """Read-modify-write the named read-write fields of one register."""
        register = regs.GLOBAL[name] if manager is None else regs.MANAGER[name]
        word = self.read(name, manager)
        for field_name, value in fields.items():
            f = register.field(field_name)
            if f.access != "RW":
                raise ValueError(f"{name}.{field_name} is {f.access}, not RW")
            word = (word & ~f.mask) | f.put(value)  # put() refuses a value that does not fit
        self.write(name, word, manager)

    # --- Discover ---------------------------------------------------------------

    def discover(self) -> HwConfig:
        """Read the identification and hardware-configuration registers.
        Raises DriverError unless the ID is MemScheduler's and the major
        version is supported."""
        ident = self.read("id")
        if ident != ID_VALUE:
            raise DriverError(f"ID reads 0x{ident:08X}, not 0x{ID_VALUE:08X}: not a MemScheduler")
        version = _fields("version", self.read("version"))
        if version["major"] != SUPPORTED_MAJOR:
            raise DriverError(f"major version {version['major']} is not supported")
        cfg0 = _fields("hw_cfg0", self.read("hw_cfg0"))
        cfg1 = _fields("hw_cfg1", self.read("hw_cfg1"))
        r_log2 = cfg1["r_buf_depth_log2"]
        self._hw = HwConfig(
            version=(version["major"], version["minor"], version["patch"]),
            source_rev=self.read("source_rev"),
            managers=cfg0["num_managers"],
            s_id_width=cfg0["s_id_width"],
            data_bytes=1 << cfg0["data_bytes_log2"],
            addr_width=cfg0["addr_width"],
            telemetry=bool(cfg0["telemetry"]),
            counter_width=cfg0["counter_width"],
            ar_queue_depth=1 << cfg1["ar_queue_depth_log2"],
            aw_queue_depth=1 << cfg1["aw_queue_depth_log2"],
            w_fifo_depth=1 << cfg1["w_fifo_depth_log2"],
            r_buf_depth=1 << r_log2 if r_log2 else 0,
            max_rd_outstanding=cfg1["max_rd_outstanding"],
            max_wr_outstanding=cfg1["max_wr_outstanding"],
        )
        return self._hw

    @property
    def hw(self) -> HwConfig:
        if self._hw is None:
            raise DriverError("call discover() first")
        return self._hw

    def _manager(self, manager: int) -> int:
        if not 0 <= manager < self.hw.managers:
            raise DriverError(
                f"manager {manager} does not exist (managers 0 to {self.hw.managers - 1})"
            )
        return manager

    # --- Policy -------------------------------------------------------------------

    def set_weights(self, weights: Mapping[int, helpers.Number]) -> dict[int, int]:
        """Weighted shares among the managers named, which should share one
        priority level: writes each `MGR_STRIDE` (helpers.strides) and
        returns the strides written."""
        managers = [self._manager(m) for m in weights]
        strides = dict(zip(managers, helpers.strides(list(weights.values())), strict=True))
        for manager, stride in strides.items():
            self.update("mgr_stride", manager, stride=stride)
        return strides

    def set_priority(self, manager: int, level: int) -> None:
        """`MGR_CTRL.PRIO`: 0 to 3, 3 highest. Cap a manager before raising
        it, so that it is never uncapped at the higher level."""
        if not 0 <= level < LEVELS:
            raise ValueError(f"priority level {level} is not 0 to {LEVELS - 1}")
        self.update("mgr_ctrl", self._manager(manager), prio=level)

    def set_limits(self, manager: int, rd: int | None = None, wr: int | None = None) -> None:
        """Outstanding caps (`MGR_LIMIT`); values above the hardware maximum
        behave as the maximum, 0 stops the manager in that direction."""
        fields = {k: v for k, v in (("rd_limit", rd), ("wr_limit", wr)) if v is not None}
        if fields:
            self.update("mgr_limit", self._manager(manager), **fields)

    def set_caps(
        self,
        caps: Mapping[tuple[int, str], helpers.Number],
        clock_hz: helpers.Number,
        max_burst_bytes: Mapping[tuple[int, str], int] | int,
    ) -> helpers.BucketPlan:
        """Bandwidth caps in bytes per second, keyed by (manager, "rd" or
        "wr"), at clock `clock_hz`. Every bucket shares `REG_PERIOD`, so this
        sets every cap at once: buckets not named are disabled. Each bucket's
        `CAP` is its `RATE` plus the largest burst of its manager in that
        direction (`max_burst_bytes`, one value or one per cap). Returns the
        plan written (helpers.buckets)."""
        keys = list(caps)
        for manager, direction in keys:
            self._manager(manager)
            if direction not in DIRECTIONS:
                raise ValueError(f"direction {direction!r} is not 'rd' or 'wr'")
        bursts = (
            max_burst_bytes
            if isinstance(max_burst_bytes, int)
            else [max_burst_bytes[k] for k in keys]
        )
        plan = helpers.buckets([caps[k] for k in keys], clock_hz, bursts)
        enabled = dict.fromkeys(((m, d) for m in range(self.hw.managers) for d in DIRECTIONS), 0)
        # Stop the old buckets before the period changes under them.
        for manager in range(self.hw.managers):
            self.update("mgr_ctrl", manager, rd_tb_en=0, wr_tb_en=0)
        if keys:
            self.update("reg_period", period=plan.reg_period)
        for (manager, direction), bucket in zip(keys, plan.buckets, strict=True):
            self.update(f"{direction}_tb_rate", manager, rate=bucket.rate)
            self.update(f"{direction}_tb_cap", manager, cap=bucket.cap)
            enabled[manager, direction] = 1
        for manager in range(self.hw.managers):
            on = {f"{d}_tb_en": enabled[manager, d] for d in DIRECTIONS}
            if any(on.values()):
                self.update("mgr_ctrl", manager, **on)
        return plan

    # --- Drain --------------------------------------------------------------------

    def set_enabled(self, manager: int, enabled: bool) -> None:
        """Admission (`MGR_CTRL.ENABLE`): 0 back-pressures new requests while
        accepted work completes; `idle` tells when it has."""
        self.update("mgr_ctrl", self._manager(manager), enable=int(enabled))

    def idle(self, manager: int | None = None) -> bool:
        """Nothing queued, buffered or outstanding, for one manager or all."""
        if manager is None:
            return bool(_fields("status", self.read("status"))["idle"])
        return bool(
            _fields("mgr_status1", self.read("mgr_status1", self._manager(manager)))["idle"]
        )

    # --- Telemetry ------------------------------------------------------------------

    def start_interval(self) -> None:
        """Snapshot and clear: the live counters start again from zero."""
        self.write("cmd", _command())

    def end_interval(self) -> Interval:
        """Snapshot and clear again, and read the snapshot: exactly the counts
        since `start_interval`. No polling is needed: a read that arrives
        while telemetry applies the command waits for it."""
        if not self.hw.telemetry:
            raise DriverError("this MemScheduler was built without telemetry")
        self.write("cmd", _command())
        interval = Interval(cycles=self._pair("cycles"), w_hol_stall=self._pair("w_hol_stall"))
        for manager in range(self.hw.managers):
            per_direction = {}
            for d in DIRECTIONS:
                names = COUNTERS if d == "wr" else COUNTERS[:-1]
                values = {name: self._pair(f"{d}_{name}", manager) for name in names}
                values["head_wait_max"] = self.read(f"{d}_head_wait_max", manager)
                per_direction[d] = Counters(**values)
            interval.managers.append(per_direction)
        return interval

    def _pair(self, name: str, manager: int | None = None) -> int:
        low = self.read(f"{name}_lo", manager)
        return self.read(f"{name}_hi", manager) << 32 | low

    # --- Errors ---------------------------------------------------------------------

    def errors(self) -> dict[str, int]:
        """`ERR_STATUS` by field, and `ERR_INFO` of the first error."""
        status = _fields("err_status", self.read("err_status"))
        info = _fields("err_info", self.read("err_info"))
        return {**status, **{f"info_{k}": v for k, v in info.items()}}

    def clear_errors(self) -> int:
        """Write `ERR_STATUS` back to itself, clearing every error it shows;
        returns the word cleared."""
        word = self.read("err_status")
        if word:
            self.write("err_status", word)
        return word


def _address(name: str, manager: int | None) -> int:
    return regs.global_address(name) if manager is None else regs.manager_address(manager, name)


def _fields(name: str, word: int) -> dict[str, int]:
    register = regs.GLOBAL[name] if name in regs.GLOBAL else regs.MANAGER[name]
    return {f.name: f.get(word) for f in register.fields}


def _command() -> int:
    command = regs.GLOBAL["cmd"]
    return command.field("snapshot").put(1) | command.field("clear").put(1)
