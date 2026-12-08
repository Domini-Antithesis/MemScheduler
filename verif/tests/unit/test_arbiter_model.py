# Copyright (c) 2026 The MemScheduler authors
#
# T-POL-1: property tests of the arbitration policy on the reference model,
# without a simulator, and the model's directed cases.
#
# NFR-5: for managers i and j at the same level, continuously
# eligible over an interval, |S_i × stride_i − S_j × stride_j| ≤ M_i + M_j,
# where M_x is the largest increment x incurs in the interval, counting its
# last commit before the interval (whose pass it still carries). Two facts,
# checked at every decision, give the bound for every interval at once:
#   - refined window: 0 ≤ off_x ≤ the increment of x's last commit, for every
#     manager x (0 if it has not committed since joining its level);
#   - while i and j are eligible at the same level, their normalised service
#     difference changes exactly as P_i − P_j = off_i − off_j does.
# Then the difference over any interval is a change of off_i − off_j, which
# lies in [−M_j, M_i] at both ends. The bound itself is also checked, from
# the start of each joint eligible spell.
# The Quick tier runs DECISIONS per cost unit; the Full tier at least 10^6.
# Requirements: FR-14, FR-15, NFR-5

from __future__ import annotations

import random

import pytest

from verif.tb import runner
from verif.tb.models.arbiter import (
    COST_BEAT,
    COST_BYTE,
    COST_NAMES,
    COST_REQUEST,
    LEVELS,
    Arbiter,
    pass_inc,
    pass_width,
)

DECISIONS = 100_000
DECISIONS_FULL = 1_000_000
UNITS = [COST_REQUEST, COST_BEAT, COST_BYTE]


class Spell:
    """A joint eligible spell of managers 0 and 1 at the same level."""

    def __init__(self, model: Arbiter, bound: list[int]) -> None:
        self.x0 = model.offset(0) - model.offset(1)
        self.d = 0  # normalised service of 0 minus that of 1, since the start
        self.m = list(bound[:2])  # M_0, M_1 so far


def check_properties(unit: int, decisions: int, seed: int) -> dict[str, int]:
    rng = random.Random(seed)
    data_bytes = rng.choice([4, 16, 64])
    n = rng.randint(3, 6)  # a third manager comes and goes, so clamps happen
    model = Arbiter(n, pass_width(data_bytes))
    stride = [rng.choice([0, 1, 2, 16, 255, rng.randrange(256)]) for _ in range(n)]
    level = [0] * n
    on = [True] * n
    bound = [0] * n  # increment of each manager's last commit (refined window)
    spell: Spell | None = None
    stats = {"spells": 0, "largest lag": 0, "clamps": 0}

    def head_inc(i: int) -> int:
        length = rng.choice([0, 3, 15, 63, 255, rng.randrange(256)])
        return pass_inc(unit, stride[i], length, rng.randrange(8), data_bytes)

    inc = [head_inc(i) for i in range(n)]
    made = 0
    step = 0
    while made < decisions:
        step += 1
        # Managers 0 and 1 share a level and are eligible together in long
        # spells; the others come and go, and levels change now and then.
        if step % 500 == 0:
            joint = rng.random() < 0.8
            on[0] = on[1] = joint
            if rng.random() < 0.3:
                new = rng.randrange(LEVELS)
                level[0] = level[1] = new
        for i in range(2, n):
            if rng.random() < 0.05:
                on[i] = not on[i]
            if rng.random() < 0.001:
                level[i] = rng.randrange(LEVELS)
        if rng.random() < 0.001:
            stride[rng.randrange(n)] = rng.randrange(256)

        same = model.level[0] == model.level[1] and level[:2] == model.level[:2]
        if on[0] and on[1] and same:
            if spell is None:
                spell = Spell(model, bound)
                stats["spells"] += 1
        else:
            spell = None

        can_commit = rng.random() < 0.9
        old_level = list(model.level)
        old_p = list(model.p)
        winner = model.step(on, level, inc, can_commit)
        if winner is not None:
            made += 1

        # Refined window, and its bound for the next step.
        for x in range(n):
            if level[x] != old_level[x]:
                bound[x] = 0
            elif x == winner:
                bound[x] = inc[x]
            elif model.p[x] != old_p[x]:
                stats["clamps"] += 1
            off = model.offset(x)
            assert 0 <= off <= bound[x], (
                f"{COST_NAMES[unit]} step {step}: manager {x} offset {off} outside [0, {bound[x]}]"
            )

        if spell is not None:
            if winner == 0:
                spell.d += inc[0]
                spell.m[0] = max(spell.m[0], inc[0])
            elif winner == 1:
                spell.d -= inc[1]
                spell.m[1] = max(spell.m[1], inc[1])
            x = model.offset(0) - model.offset(1)
            assert spell.d == x - spell.x0, (
                f"{COST_NAMES[unit]} step {step}: service difference {spell.d} is not the "
                f"pass difference change {x - spell.x0}"
            )
            assert abs(spell.d) <= spell.m[0] + spell.m[1], (
                f"{COST_NAMES[unit]} step {step}: lag {spell.d} exceeds "
                f"{spell.m[0]} + {spell.m[1]} (NFR-5)"
            )
            stats["largest lag"] = max(stats["largest lag"], abs(spell.d))

        if winner is not None:
            inc[winner] = head_inc(winner)

    return stats


@pytest.mark.req("FR-15", "NFR-5")
@pytest.mark.parametrize("unit", UNITS, ids=[COST_NAMES[u] for u in UNITS])
def test_nfr_5_fairness_bound(unit: int) -> None:
    stats = check_properties(unit, DECISIONS, runner.regression_seed() * 4 + unit)
    assert stats["spells"] > 50 and stats["clamps"] > 0, stats


@pytest.mark.full
@pytest.mark.req("FR-15", "NFR-5")
@pytest.mark.parametrize("unit", UNITS, ids=[COST_NAMES[u] for u in UNITS])
def test_nfr_5_fairness_bound_million(unit: int) -> None:
    stats = check_properties(unit, DECISIONS_FULL, runner.regression_seed() * 4 + unit)
    assert stats["spells"] > 500 and stats["clamps"] > 0, stats


# --- Directed cases -------------------------------------------------------------


def serve(
    model: Arbiter, inc: list[int], decisions: int, eligible: list[bool] | None = None
) -> list[int]:
    n = model.n
    eligible = eligible or [True] * n
    order = []
    for _ in range(decisions):
        winner = model.step(eligible, model.level, inc, True)
        assert winner is not None
        order.append(winner)
    return order


@pytest.mark.req("FR-15")
def test_round_robin_with_request_cost() -> None:
    """Request cost and equal strides: exactly cyclic service in index order."""
    model = Arbiter(5, pass_width(16))
    inc = [pass_inc(COST_REQUEST, 16, 255, 4, 16)] * 5
    assert serve(model, inc, 20) == [0, 1, 2, 3, 4] * 4
    # While manager 1 is away the others keep the cycle, and it is clamped
    # to the level's virtual time: on return it is served next, once, with
    # no credit banked and no penalty, and the cycle continues from it.
    order = serve(model, inc, 8, [True, False, True, True, True])
    assert order == [0, 2, 3, 4] * 2
    assert serve(model, inc, 10) == [1, 2, 3, 4, 0] * 2


@pytest.mark.req("FR-15")
def test_proportional_share() -> None:
    """Strides 1 : 3 give service 3 : 1, within the NFR-5 bound."""
    model = Arbiter(2, pass_width(16))
    inc = [pass_inc(COST_BEAT, 1, 3, 4, 16), pass_inc(COST_BEAT, 3, 3, 4, 16)]
    order = serve(model, inc, 4000)
    assert abs(order.count(0) - 3 * order.count(1)) <= 4


@pytest.mark.req("FR-15")
def test_fine_interleaving() -> None:
    """Beat cost, equal strides: 4-beat requests get about 16 grants per
    64-beat grant, not one."""
    model = Arbiter(2, pass_width(16))
    inc = [pass_inc(COST_BEAT, 16, 3, 4, 16), pass_inc(COST_BEAT, 16, 63, 4, 16)]
    order = serve(model, inc, 1700)
    small, large = order.count(0), order.count(1)
    # NFR-5: |64 × small − 1024 × large| ≤ 64 + 1024.
    assert abs(64 * small - 1024 * large) <= 64 + 1024 and 99 <= large <= 101


@pytest.mark.req("FR-14")
def test_strict_priority_and_clamp() -> None:
    """A higher level is always served first; a manager idle at a level does
    not bank credit: on return it shares from the level's virtual time."""
    model = Arbiter(3, pass_width(16))
    model.step([False] * 3, [0, 0, 1], [0] * 3, True)  # manager 2 to level 1
    inc = [pass_inc(COST_REQUEST, 1, 0, 0, 16)] * 3
    assert set(serve(model, inc, 50)) == {2}
    # Manager 1 idles while 0 is served 100 times, then both share equally.
    serve(model, inc, 100, [True, False, False])
    order = serve(model, inc, 100, [True, True, False])
    assert abs(order.count(0) - order.count(1)) <= 2  # NFR-5: 1 + 1
