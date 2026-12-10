# Copyright (c) 2026 The MemScheduler authors
#
# measure: the metrics for one performance run, from what
# test_perf recorded.
#   - Throughput: bytes of the transactions that completed upstream inside
#     the window (RLAST or B accepted), per cycle.
#   - Latency: upstream address handshake to completion, for those
#     transactions; mean, p50, p95, p99 (nearest rank) and maximum.
#   - Queueing delay (bench): address handshake to commit. A manager's queue
#     is first in, first out per direction, so the k-th commit is the k-th
#     handshake.
#   - Downstream latency (bench): commit to downstream completion, the mean
#     over the commits in the window. The downstream may complete one
#     manager's requests out of order, so the mean is taken as (sum of
#     completion cycles − sum of commit cycles) over the same count of each,
#     which is exact except for reordering across the window's edges.
#   - Telemetry: the same three means as software derives them:
#     ΔQUEUE_ACC / ΔREQS, ΔOCC_ACC / ΔREQS and ΔBYTES / ΔCYCLES; and the
#     global W_HOL_STALL fraction.
#   - Caps (P5): per capped manager and direction, the committed rate against
#     RATE / REG_PERIOD, and the most bytes committed in any window of T
#     cycles against the NFR-6 bound CAP + max_request_bytes + RATE × ⌈T /
#     PERIOD⌉.
#   - Re-entry (P8): for a manager that comes and goes, its committed bytes
#     per cycle in the first REENTRY cycles of each active period against the
#     rest of the period.

from __future__ import annotations

import math
from typing import Any

from perf.server import Server

DIRECTIONS = ("rd", "wr")
WINDOWS = (64, 1000, 10000)  # window lengths T checked against the NFR-6 bound
REENTRY = 500  # cycles counted as "just after re-entry"


def server_counts(server: Server) -> dict[str, int]:
    s = server.stats
    return {
        "r_beats": s.r_beats,
        "w_beats": s.w_beats,
        "turnarounds": s.turnarounds,
        "blackout_cycles": s.blackout_cycles,
        "full_cycles": s.full_cycles,
    }


def percentile(values: list[int], p: float) -> int:
    """Nearest-rank percentile of `values` (not empty)."""
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def latency_summary(values: list[int]) -> dict[str, float] | None:
    if not values:
        return None
    return {
        "count": len(values),
        "mean": sum(values) / len(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
        "max": max(values),
    }


def worst_window(times: list[int], sizes: list[int], length: int) -> int:
    """The most bytes in any `length` consecutive cycles, for commits at
    `times` (ascending) of `sizes` bytes."""
    best = total = left = 0
    for right, t in enumerate(times):
        total += sizes[right]
        while times[left] <= t - length:
            total -= sizes[left]
            left += 1
        best = max(best, total)
    return best


def commits_in(gen: Any, probe: Any, i: int, d: str, start: int, end: int) -> tuple[list, list]:
    """Cycles and sizes in bytes of manager i's commits in direction d in [start, end)."""
    issued = gen.issued[d]
    times, sizes = [], []
    for k, c in enumerate(probe.events[(d, "commit")][i]):
        if start <= c < end:
            times.append(c)
            sizes.append((issued[k].len + 1) * (1 << issued[k].size))
    return times, sizes


def cap_results(
    buckets: list[dict[str, Any]], generators: list[Any], probe: Any, window: tuple[int, int]
) -> list[dict[str, Any]]:
    start, end = window
    out = []
    for b in buckets:
        i, d = b["manager"], b["direction"]
        times, sizes = commits_in(generators[i], probe, i, d, start, end)
        configured = b["rate"] / b["period"]
        achieved = sum(sizes) / (end - start)
        windows = []
        for length in (*WINDOWS, end - start):
            bound = b["cap"] + b["max_request"] + b["rate"] * math.ceil(length / b["period"])
            windows.append(
                {"cycles": length, "worst": worst_window(times, sizes, length), "bound": bound}
            )
        out.append(
            {
                **b,
                "configured": configured,
                "achieved": achieved,
                "error": achieved / configured - 1,
                "windows": windows,
            }
        )
    return out


def reentry_results(generators: list[Any], probe: Any, window: tuple[int, int]) -> list[dict]:
    start, end = window
    out = []
    for i, gen in enumerate(generators):
        t = gen.traffic
        if t.arrival != "on_off":
            continue
        period = t.on_cycles + t.off_cycles
        times, sizes = [], []
        for d in DIRECTIONS:
            dt, ds = commits_in(gen, probe, i, d, start, end)
            times += dt
            sizes += ds
        first = rest = 0
        first_cycles = rest_cycles = 0
        for s0 in range(start - start % period + period, end - period + 1, period):
            first += sum(b for c, b in zip(times, sizes, strict=True) if s0 <= c < s0 + REENTRY)
            rest += sum(
                b for c, b in zip(times, sizes, strict=True) if s0 + REENTRY <= c < s0 + t.on_cycles
            )
            first_cycles += REENTRY
            rest_cycles += t.on_cycles - REENTRY
        out.append(
            {
                "manager": i,
                "first": first / first_cycles if first_cycles else None,
                "rest": rest / rest_cycles if rest_cycles else None,
            }
        )
    return out


def summarise(
    *,
    workload: Any,
    variant: Any,
    seed: int,
    parameters: dict[str, int],
    bus_bytes: int,
    window: tuple[int, int],
    generators: list[Any],
    probe: Any,
    server: tuple[dict[str, int], dict[str, int]],
    snapshot: Any,
    buckets: list[dict[str, Any]],
) -> dict[str, Any]:
    start, end = window
    cycles = end - start
    managers = []
    for i, gen in enumerate(generators):
        per_dir: dict[str, Any] = {}
        for d in DIRECTIONS:
            write = d == "wr"
            done = [t for t in gen.done if t.write == write and start <= t.finished < end]
            nbytes = sum((t.len + 1) * (1 << t.size) for t in done)
            issued = gen.issued[d]
            commits = probe.events[(d, "commit")][i]
            dones = probe.events[(d, "done")][i]
            first = next((k for k, c in enumerate(commits) if c >= start), len(commits))
            last = next((k for k, c in enumerate(commits) if c >= end), len(commits))
            in_window = range(first, last)
            queueing = [commits[k] - issued[k].accepted for k in in_window]
            complete = [k for k in in_window if k < len(dones)]
            downstream = (
                (sum(dones[k] for k in complete) - sum(commits[k] for k in complete))
                / len(complete)
                if complete
                else None
            )
            committed_bytes = sum((issued[k].len + 1) * (1 << issued[k].size) for k in in_window)
            tel = snapshot.managers[i][d]
            reqs = tel["reqs"]
            per_dir[d] = {
                "transactions": len(done),
                "bytes": nbytes,
                "throughput": nbytes / cycles,
                "latency": latency_summary([t.finished - t.accepted for t in done]),
                "bench": {
                    # Events since reset: a commit and a downstream completion
                    # for each request, so the two counts differ only by the
                    # requests still open.
                    "commits_total": len(commits),
                    "dones_total": len(dones),
                    "commits": len(in_window),
                    "committed_bytes_per_cycle": committed_bytes / cycles,
                    "queueing_delay": sum(queueing) / len(queueing) if queueing else None,
                    "downstream_latency": downstream,
                },
                "telemetry": {
                    "reqs": reqs,
                    "bytes_per_cycle": tel["bytes"] / snapshot.cycles if snapshot.cycles else None,
                    "queueing_delay": tel["queue_acc"] / reqs if reqs else None,
                    "downstream_latency": tel["occ_acc"] / reqs if reqs else None,
                    "stall": {
                        name: tel[name] / snapshot.cycles
                        for name in tel
                        if name.startswith("stall_") and snapshot.cycles
                    },
                },
            }
        managers.append(per_dir)
    before, after = server
    delta = {k: after[k] - before[k] for k in before}
    profile = workload.downstream
    return {
        "workload": workload.id,
        "workload_digest": workload.digest,
        "variant": variant.name,
        "base": variant.base,
        "seed": seed,
        "config": workload.config,
        "parameters": parameters,
        "downstream": profile.name,
        "window": {"start": start, "end": end, "cycles": cycles},
        "telemetry_cycles": snapshot.cycles,
        "w_hol_stall": snapshot.w_hol_stall / snapshot.cycles if snapshot.cycles else None,
        "caps": cap_results(buckets, generators, probe, window),
        "reentry": reentry_results(generators, probe, window),
        "managers": managers,
        "server": {
            **delta,
            "utilisation": (delta["r_beats"] + delta["w_beats"]) / (cycles * profile.service_rate),
        },
        "bus_bytes": bus_bytes,
    }


def one_line(result: dict[str, Any]) -> str:
    shares = [sum(m[d]["throughput"] for d in DIRECTIONS) for m in result["managers"]]
    return (
        f"throughput per manager {[round(s, 2) for s in shares]} B/cycle, "
        f"utilisation {result['server']['utilisation']:.3f}"
    )
