# Copyright (c) 2026 The MemScheduler authors
#
"""Programming helpers: register values from the quantities software thinks
in, following the documented programming sequences.

- `strides`: weighted shares to `MGR_STRIDE.STRIDE` values.
- `buckets`: bandwidth caps to `REG_PERIOD` and each bucket's `RATE` and `CAP`.

Arithmetic is exact (fractions) and rounds halves up, so results do not
depend on floating-point rounding.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

STRIDE_MAX = 255  # MGR_STRIDE.STRIDE, 8 bits; 0 behaves as 1
RATE_MAX = 0xFFFF  # *_TB_RATE.RATE, 16 bits
CAP_MAX = 0xFF_FFFF  # *_TB_CAP.CAP, 24 bits
PERIOD_MAX = 0xFFFF  # REG_PERIOD.PERIOD, 16 bits; 0 behaves as 1
RATE_MIN = 50  # the smallest RATE keeps rounding error within 1 % (NFR-6)

Number = int | float | Fraction


def _exact(value: Number, name: str) -> Fraction:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite, not {value}")
    exact = Fraction(value)
    if exact <= 0:
        raise ValueError(f"{name} must be positive, not {value}")
    return exact


def _round(value: Fraction) -> int:
    """Nearest integer, halves up."""
    return math.floor(value + Fraction(1, 2))


def strides(weights: Sequence[Number]) -> list[int]:
    """`MGR_STRIDE.STRIDE` for each weight: STRIDE = max(1, round(255 × w_min / w)).

    Shares are proportional to the weights (within a level, over managers
    that stay eligible). The lightest manager gets stride 255, which gives the
    finest resolution; weight ratios above 255:1 saturate at stride 1.
    """
    if not weights:
        raise ValueError("no weights")
    exact = [_exact(w, f"weight {i}") for i, w in enumerate(weights)]
    lightest = min(exact)
    return [max(1, _round(STRIDE_MAX * lightest / w)) for w in exact]


@dataclass(frozen=True)
class Bucket:
    """One token bucket's registers: `RATE` bytes per refill period, `CAP` bytes."""

    rate: int
    cap: int


@dataclass(frozen=True)
class BucketPlan:
    """`REG_PERIOD`, shared by every bucket, and each bucket's registers."""

    reg_period: int
    buckets: list[Bucket]

    def bandwidth(self, index: int, clock_hz: Number) -> Fraction:
        """The long-run bandwidth bucket `index` allows, in bytes per second."""
        return Fraction(self.buckets[index].rate, self.reg_period) * Fraction(clock_hz)


def buckets(
    bandwidths: Sequence[Number], clock_hz: Number, max_burst_bytes: Sequence[int] | int
) -> BucketPlan:
    """Bucket settings for bandwidth caps of `bandwidths` bytes per second at
    `clock_hz` ("Bandwidth cap").

    `REG_PERIOD` is the smallest period in which the smallest cap earns at
    least 50 bytes, so that rounding `RATE` moves no cap by more than 1 %. `CAP` is
    `RATE` plus the largest burst the manager sends (`max_burst_bytes`, one
    value or one per cap): the least that lets a full burst through after a
    refill. Larger caps allow longer bursts above the rate; raise them after.

    Raises ValueError if the caps are too far apart for one shared period
    (a `RATE` would not fit 16 bits) or a value does not fit its register.
    """
    if not bandwidths:
        raise ValueError("no bandwidths")
    clock = _exact(clock_hz, "clock_hz")
    per_cycle = [_exact(b, f"bandwidth {i}") / clock for i, b in enumerate(bandwidths)]
    bursts = (
        [max_burst_bytes] * len(per_cycle)
        if isinstance(max_burst_bytes, int)
        else list(max_burst_bytes)
    )
    if len(bursts) != len(per_cycle):
        raise ValueError("one max_burst_bytes per bandwidth, or one for all")
    if any(b <= 0 for b in bursts):
        raise ValueError("max_burst_bytes must be positive")

    # The smallest period with r_min × period ≥ RATE_MIN, so that rounding
    # (at most 1/2) moves every cap by at most 1 % of what was asked.
    smallest = min(per_cycle)
    period = max(1, math.ceil(RATE_MIN / smallest))
    if period > PERIOD_MAX:
        cap = float(smallest * clock)
        raise ValueError(f"a cap of {cap:.6g} B/s needs REG_PERIOD {period}, above {PERIOD_MAX}")

    plan = []
    for i, (r, burst) in enumerate(zip(per_cycle, bursts, strict=True)):
        rate = _round(r * period)
        if rate > RATE_MAX:
            raise ValueError(
                f"cap {i} needs RATE {rate} with REG_PERIOD {period}, above {RATE_MAX}: "
                "the caps are too far apart for one shared period"
            )
        cap = rate + burst
        if cap > CAP_MAX:
            raise ValueError(f"cap {i} needs CAP {cap}, above {CAP_MAX}")
        plan.append(Bucket(rate, cap))
    return BucketPlan(period, plan)
