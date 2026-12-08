# Copyright (c) 2026 The MemScheduler authors
#
# arbiter: reference model of one msch_arbiter and of the pass increment,
# written from the specification, not from the RTL: selection as the
# policy defines it (highest level, then smallest offset, then round-robin
# distance), not as the hardware's ranking matrix. `select` gives the grant
# for one cycle's inputs; `step` applies the clock edge.

from __future__ import annotations

from collections.abc import Sequence

COST_REQUEST, COST_BEAT, COST_BYTE = 0, 1, 2
COST_NAMES = {COST_REQUEST: "request", COST_BEAT: "beat", COST_BYTE: "byte"}
LEVELS = 4


def pass_width(data_bytes: int) -> int:
    """PASS_W: one guard bit above INC_MAX = 256 × DB × 255."""
    return (256 * data_bytes * 255).bit_length() + 1


def cost(unit: int, length: int, size: int, data_bytes: int) -> int:
    """Cost of a request with AxLEN `length` and AxSIZE `size`. AxSIZE
    is clamped to the bus width; unit 3 behaves as beat."""
    beats = length + 1
    if unit == COST_REQUEST:
        return 1
    if unit == COST_BYTE:
        return beats << min(size, data_bytes.bit_length() - 1)
    return beats


def pass_inc(unit: int, stride: int, length: int, size: int, data_bytes: int) -> int:
    """inc = cost × stride, a stride of 0 behaving as 1."""
    return cost(unit, length, size, data_bytes) * max(stride, 1)


class Arbiter:
    """One arbiter with `n` managers and `pass_w`-bit passes."""

    def __init__(self, n: int, pass_w: int) -> None:
        self.n = n
        self.pass_w = pass_w
        self.modulus = 1 << pass_w
        self.p = [0] * n  # pass of each manager
        self.v = [0] * LEVELS  # virtual time of each level
        self.level = [0] * n  # level used for selection
        self.rr = 0  # one past the last granted manager

    def offset(self, i: int) -> int:
        return (self.p[i] - self.v[self.level[i]]) % self.modulus

    def select(self, eligible: Sequence[bool], can_commit: bool) -> int | None:
        """The granted manager, or None."""
        candidates = [i for i in range(self.n) if eligible[i]]
        if not candidates or not can_commit:
            return None
        top = max(self.level[i] for i in candidates)
        candidates = [i for i in candidates if self.level[i] == top]
        return min(candidates, key=lambda i: (self.offset(i), (i - self.rr) % self.n))

    def step(
        self,
        eligible: Sequence[bool],
        level: Sequence[int],
        inc: Sequence[int],
        can_commit: bool,
    ) -> int | None:
        """One clock edge; returns the manager granted in the cycle.
        `level` is the level input: where it differs from the level in use,
        the manager joins that level at its virtual time after the edge."""
        winner = self.select(eligible, can_commit)
        p = list(self.p)
        v = list(self.v)
        if winner is not None:
            assert 0 <= inc[winner] < self.modulus >> 1, "increment wider than PASS_W − 1"
            lw = self.level[winner]
            off_w = self.offset(winner)
            for j in range(self.n):
                if j != winner and self.level[j] == lw and self.offset(j) < off_w:
                    p[j] = self.p[winner]  # catch-up clamp
            v[lw] = self.p[winner]
            p[winner] = (self.p[winner] + inc[winner]) % self.modulus
            self.rr = (winner + 1) % self.n
        for j in range(self.n):
            if level[j] != self.level[j]:
                p[j] = v[level[j]]
        self.p, self.v, self.level = p, v, list(level)
        return winner
