# Copyright (c) 2026 The MemScheduler authors
#
# T-SW-1: the software helper library (sw/python/memscheduler/helpers.py) against
# hand-worked cases and, over random inputs, the guarantees it documents:
# each stride is within 1/2 of 255 × w_min / w (or saturated at 1); the
# refill period is the smallest that gives the smallest cap 50 bytes per
# period; every cap is within 1 % of what was asked (NFR-6's precision);
# every value fits its register.
# Requirements: FR-10, FR-15

from __future__ import annotations

import random
from fractions import Fraction

import pytest

from memscheduler import helpers, regs
from verif.tb import runner


def field_max(register: regs.Register, field: str) -> int:
    return (1 << register.field(field).width) - 1


def test_limits_match_the_register_map() -> None:
    assert field_max(regs.MANAGER["mgr_stride"], "stride") == helpers.STRIDE_MAX
    for direction in ("rd", "wr"):
        assert field_max(regs.MANAGER[f"{direction}_tb_rate"], "rate") == helpers.RATE_MAX
        assert field_max(regs.MANAGER[f"{direction}_tb_cap"], "cap") == helpers.CAP_MAX
    assert field_max(regs.GLOBAL["reg_period"], "period") == helpers.PERIOD_MAX


@pytest.mark.req("FR-15")
def test_strides_hand_worked() -> None:
    assert helpers.strides([1, 1, 1]) == [255, 255, 255]
    assert helpers.strides([1, 2]) == [255, 128]  # 127.5 rounds up
    assert helpers.strides([3, 1]) == [85, 255]
    assert helpers.strides([0.5, 2.0]) == [255, 64]  # 63.75
    assert helpers.strides([1, 255, 1000]) == [255, 1, 1]  # saturates at 1
    for bad in ([], [0, 1], [-1], [float("inf")], [float("nan")]):
        with pytest.raises(ValueError):
            helpers.strides(bad)


@pytest.mark.req("FR-15")
def test_strides_random() -> None:
    rng = random.Random(runner.regression_seed())
    for _ in range(2000):
        weights = [
            rng.choice([rng.randint(1, 1000), rng.uniform(0.01, 100)])
            for _ in range(rng.randint(1, 16))
        ]
        result = helpers.strides(weights)
        lightest = Fraction(min(weights))
        for w, stride in zip(weights, result, strict=True):
            ideal = 255 * lightest / Fraction(w)
            assert 1 <= stride <= 255
            assert abs(stride - ideal) <= Fraction(1, 2) or (stride == 1 and ideal < 1)


@pytest.mark.req("FR-10")
def test_buckets_hand_worked() -> None:
    # 100 MB/s at 200 MHz: 0.5 B/cycle, period 100, RATE 50.
    plan = helpers.buckets([100e6, 400e6], 200e6, 4096)
    assert plan.reg_period == 100
    assert plan.buckets == [helpers.Bucket(50, 50 + 4096), helpers.Bucket(200, 200 + 4096)]
    assert plan.bandwidth(1, 200e6) == 400_000_000
    # A cap above one byte per cycle needs period 1.
    plan = helpers.buckets([1600e6], 100e6, [256])
    assert plan.reg_period == 4 and plan.buckets == [helpers.Bucket(64, 320)]


@pytest.mark.req("FR-10")
def test_buckets_refused() -> None:
    with pytest.raises(ValueError, match="too far apart"):
        helpers.buckets([1e5, 1e9], 100e6, 64)  # period 50 000; RATE 500 000
    with pytest.raises(ValueError, match="REG_PERIOD"):
        helpers.buckets([10.0], 100e6, 64)  # 10 B/s needs a period of 5 × 10^8
    with pytest.raises(ValueError, match="CAP"):
        helpers.buckets([1e6], 100e6, 1 << 24)
    with pytest.raises(ValueError):
        helpers.buckets([1e6, 2e6], 100e6, [64])
    with pytest.raises(ValueError):
        helpers.buckets([0], 100e6, 64)


@pytest.mark.req("FR-10")
def test_buckets_random() -> None:
    rng = random.Random(runner.regression_seed() + 1)
    done = 0
    while done < 2000:
        clock = rng.choice([50e6, 100e6, 125e6, 333.333e6, rng.uniform(10e6, 1e9)])
        caps = [clock * rng.uniform(0.002, 4.0) for _ in range(rng.randint(1, 16))]
        try:
            plan = helpers.buckets(caps, clock, 4096)
        except ValueError:
            continue
        done += 1
        per_cycle = [Fraction(c) / Fraction(clock) for c in caps]
        assert 1 <= plan.reg_period <= helpers.PERIOD_MAX
        assert min(per_cycle) * plan.reg_period >= helpers.RATE_MIN
        assert plan.reg_period == 1 or min(per_cycle) * (plan.reg_period - 1) < helpers.RATE_MIN
        for i, (want, bucket) in enumerate(zip(caps, plan.buckets, strict=True)):
            assert helpers.RATE_MIN <= bucket.rate <= helpers.RATE_MAX
            assert bucket.cap == bucket.rate + 4096 <= helpers.CAP_MAX
            error = abs(plan.bandwidth(i, clock) - Fraction(want)) / Fraction(want)
            assert error <= Fraction(1, 100), (caps, plan, i)
