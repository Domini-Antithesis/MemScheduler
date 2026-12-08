# Copyright (c) 2026 The MemScheduler authors
#
# regulator: reference model of one msch_regulator, written from the
# equations of the specification, not from the RTL. `outputs` gives the
# combinational outputs for one cycle's inputs; `step` applies the clock edge.

from __future__ import annotations

from dataclasses import dataclass

STALL_NONE, STALL_DOWN, STALL_LIMIT, STALL_BUDGET, STALL_WDATA, STALL_ARB = range(6)
STALL_NAMES = ("NONE", "DOWN", "LIMIT", "BUDGET", "WDATA", "ARB")


@dataclass
class Config:
    limit: int = 255
    tb_en: bool = False
    tb_rate: int = 0
    tb_cap: int = 0


@dataclass
class Inputs:
    tick: bool = False
    head_valid: bool = False
    head_beats: int = 1
    head_bytes: int = 0
    gate_ok: bool = True
    can_commit: bool = True
    commit: bool = False
    done: bool = False
    deliver: bool = False
    deliver_beat: bool = False


@dataclass
class Outputs:
    eligible: bool
    stall: int
    outstanding: int
    tb_level: int


class Regulator:
    """One regulator. `write` selects B slots; otherwise `r_buf_depth` > 0
    selects R credits and 0 cut-through (no response-space check)."""

    def __init__(self, write: bool, max_outstanding: int, r_buf_depth: int) -> None:
        self.write = write
        self.max = max_outstanding
        self.depth = r_buf_depth
        self.o = 0  # outstanding
        self.k = max_outstanding  # B slots
        self.c = r_buf_depth  # R credits
        self.x = False  # oversized burst in progress
        self.t = 0  # token bucket

    def ok_out(self, cfg: Config) -> bool:
        return self.o < min(cfg.limit, self.max)

    def normal(self, beats: int) -> bool:
        return beats <= self.depth

    def ok_slot(self, beats: int) -> bool:
        if self.write:
            return self.k > 0
        if self.depth == 0:
            return True
        if self.normal(beats):
            return not self.x and self.c >= beats
        return not self.x and self.c == self.depth

    def ok_tb(self, cfg: Config) -> bool:
        return not cfg.tb_en or self.t > 0

    def outputs(self, cfg: Config, i: Inputs) -> Outputs:
        ok_out = self.ok_out(cfg)
        ok_slot = self.ok_slot(i.head_beats)
        ok_tb = self.ok_tb(cfg)
        ok_gate = not self.write or i.gate_ok
        eligible = i.head_valid and ok_out and ok_slot and ok_tb and ok_gate
        # One cause, external before self-inflicted.
        if not i.head_valid or i.commit:
            stall = STALL_NONE
        elif not i.can_commit:
            stall = STALL_DOWN
        elif not (ok_out and ok_slot):
            stall = STALL_LIMIT
        elif not ok_tb:
            stall = STALL_BUDGET
        elif not ok_gate:
            stall = STALL_WDATA
        else:
            stall = STALL_ARB
        return Outputs(eligible, stall, self.o, self.t)

    def step(self, cfg: Config, i: Inputs) -> None:
        """The clock edge."""
        self.o += int(i.commit) - int(i.done)
        if self.write:
            self.k += int(i.deliver) - int(i.commit)
        elif self.depth:
            if i.commit and not self.normal(i.head_beats):
                self.c, self.x = 0, True
            elif self.x:
                if i.deliver:
                    self.c, self.x = self.depth, False
            else:
                self.c += int(i.deliver_beat) - (i.head_beats if i.commit else 0)
        if cfg.tb_en:
            refilled = self.t + (cfg.tb_rate if i.tick else 0)
            self.t = min(refilled, cfg.tb_cap) - (i.head_bytes if i.commit else 0)
        else:
            self.t = cfg.tb_cap
