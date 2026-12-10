#!/usr/bin/env python3
# Copyright (c) 2026 The MemScheduler authors
#
# perf_report: the measured half of the performance report. From
# the results tools/run_perf.py stored in build/perf/ it writes
# reports/perf/results.md and its plots (reports/perf/*.svg):
#   - where the results come from: commits, tools, and any result missing or
#     older than its inputs;
#   - per workload: its setup, throughput and latency per manager and
#     variant, fairness, downstream utilisation, and the metric its question
#     needs (shares against weights, caps against the NFR-6 bound,
#     W_HOL_STALL, service after re-entry);
#   - P9: telemetry against the bench's own measurement, for every run.
# Values are the mean over seeds with the range in brackets. It states facts
# only. It writes the report in any
# case, and fails if a result is missing or out of date, so that an
# incomplete report is never taken for a complete one.
#
#   python3 tools/perf_report.py      (make perf-report)

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from run_perf import OUT, newest_input, result_path  # noqa: E402

from perf.workload import WORKLOADS, Workload, load, managers_of  # noqa: E402

REPORT = ROOT / "reports" / "perf"
DIRS = ("rd", "wr")
DIR_NAME = {"rd": "read", "wr": "write"}

# Chart styling (the reference palette of the dataviz method, light mode):
# categorical slots in fixed order, text in text inks, recessive grid.
SERIES = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647")
TEXT, TEXT_2, GRID, SURFACE = "#191919", "#666666", "#e6e6e6", "#ffffff"


# ----------------------------------------------------------------------
# Numbers


def stats(values: Iterable[float | None]) -> tuple[float, float, float] | None:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    return sum(vals) / len(vals), min(vals), max(vals)


def fmt(s: tuple[float, float, float] | None, digits: int = 2, pct: bool = False) -> str:
    if s is None:
        return "–"
    scale, unit = (100.0, " %") if pct else (1.0, "")
    mean, lo, hi = (x * scale for x in s)
    if round(lo, digits) == round(hi, digits):
        return f"{mean:.{digits}f}{unit}"
    return f"{mean:.{digits}f}{unit} ({lo:.{digits}f}–{hi:.{digits}f})"


def throughput(m: dict[str, Any]) -> float:
    return sum(m[d]["throughput"] for d in DIRS)


def jain(values: list[float], weights: list[float]) -> float | None:
    x = [v / w for v, w in zip(values, weights, strict=True)]
    total = sum(x)
    square = sum(v * v for v in x)
    return total * total / (len(x) * square) if square else None


def weights_of(workload: Workload, variant: str) -> list[float]:
    v = next(v for v in workload.variants if v.name == variant)
    if v.base == "B2" and v.weights:
        return list(v.weights)
    return [1.0] * len(workload.managers)


def saturating(workload: Workload) -> list[int]:
    return [i for i, t in enumerate(workload.managers) if t.active and t.arrival == "saturate"]


# ----------------------------------------------------------------------
# Results


class Results:
    """Every stored result of one workload, by variant, and what is missing."""

    def __init__(self, workload: Workload) -> None:
        self.workload = workload
        self.runs: dict[str, list[dict[str, Any]]] = {}
        self.missing: list[str] = []
        self.stale: list[str] = []
        newest = newest_input(workload)
        for v in workload.variants:
            runs = []
            for seed in workload.seeds:
                path = result_path(workload.id, v.name, seed)
                name = f"{workload.id} / {v.name} / seed {seed}"
                if not path.is_file():
                    self.missing.append(name)
                    continue
                result = json.loads(path.read_text())
                if path.stat().st_mtime < newest or result["workload_digest"] != workload.digest:
                    self.stale.append(name)
                runs.append(result)
            self.runs[v.name] = runs

    def variants(self) -> list[str]:
        return [name for name, runs in self.runs.items() if runs]

    def over_seeds(self, variant: str, get: Callable[[dict[str, Any]], float | None]) -> Any:
        return stats(get(r) for r in self.runs[variant])


# ----------------------------------------------------------------------
# Plots


def setup_matplotlib() -> Any:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update(
        {
            "svg.fonttype": "none",  # text stays text
            "svg.hashsalt": "memscheduler",  # stable element IDs
            "font.size": 9,
            "text.color": TEXT,
            "axes.labelcolor": TEXT_2,
            "axes.edgecolor": TEXT_2,
            "xtick.color": TEXT_2,
            "ytick.color": TEXT_2,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.grid": True,
            "axes.grid.axis": "y",
            "grid.color": GRID,
            "grid.linewidth": 0.8,
            "axes.axisbelow": True,
            "figure.facecolor": SURFACE,
            "axes.facecolor": SURFACE,
            "legend.frameon": False,
        }
    )
    return plt


def grouped_bars(
    plt: Any,
    path: Path,
    groups: list[str],
    series: dict[str, list[tuple[float, float, float] | None]],
    ylabel: str,
) -> None:
    """Bars per group, one series per variant in fixed palette order; the
    whisker is the range over seeds."""
    n = len(series)
    fig, ax = plt.subplots(figsize=(6.4, 3.2))
    width = 0.8 / n
    for k, (name, values) in enumerate(series.items()):
        xs, heights, lo, hi = [], [], [], []
        for g, s in enumerate(values):
            if s is None:
                continue
            xs.append(g - 0.4 + width * (k + 0.5))
            heights.append(s[0])
            lo.append(s[0] - s[1])
            hi.append(s[2] - s[0])
        ax.bar(xs, heights, width, color=SERIES[k], edgecolor=SURFACE, linewidth=1.5, label=name)
        ax.errorbar(xs, heights, yerr=[lo, hi], fmt="none", ecolor=TEXT_2, elinewidth=0.8)
    ax.set_xticks(range(len(groups)), groups)
    ax.set_ylabel(ylabel)
    ax.set_ylim(bottom=0)
    ax.tick_params(axis="x", length=0)
    if n > 1:
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.12), ncol=min(n, 4))
    fig.tight_layout()
    fig.savefig(path, metadata={"Date": None})
    plt.close(fig)


def agreement(
    plt: Any, path: Path, panels: list[tuple[str, list[tuple[float, float]]]], unit: list[str]
) -> None:
    """Small multiples: telemetry against the bench, one point per run,
    manager and direction; the diagonal is exact agreement."""
    fig, axes = plt.subplots(1, len(panels), figsize=(9.6, 3.2))
    for ax, (title, points), u in zip(axes, panels, unit, strict=True):
        if points:
            top = max(max(p) for p in points) * 1.05
            ax.plot([0, top], [0, top], color=TEXT_2, linewidth=0.8, linestyle="--")
            ax.scatter(
                [p[0] for p in points], [p[1] for p in points], s=12, color=SERIES[0], linewidth=0
            )
            ax.set_xlim(0, top)
            ax.set_ylim(0, top)
        ax.set_title(title, fontsize=9, color=TEXT)
        ax.set_xlabel(f"bench ({u})")
        ax.set_ylabel(f"telemetry ({u})")
        ax.grid(axis="both")
    fig.tight_layout()
    fig.savefig(path, metadata={"Date": None})
    plt.close(fig)


# ----------------------------------------------------------------------
# Sections


CAUSES = ("down", "limit", "budget", "arb", "wdata")


def table(header: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    out += ["| " + " | ".join(row) + " |" for row in rows]
    return out + [""]


def section(plt: Any, res: Results) -> list[str]:
    w = res.workload
    variants = res.variants()
    n = len(w.managers)
    rel = w.path.relative_to(ROOT).as_posix()
    lines = [
        f"## {w.id} · {w.title}",
        "",
        f"*{w.question}* Main metric: {w.metric}.",
        "",
        f"Setup: [{w.path.name}](../../{rel}), configuration {w.config}, behavioural "
        f"downstream *{w.downstream.name}* (service rate {w.downstream.service_rate} beat/cycle, "
        f"queue depth {w.downstream.queue_depth}), "
        f"window {w.window:,} cycles after {w.warmup:,} of warm-up, "
        f"seeds {', '.join(map(str, w.seeds))}.",
        "",
    ]
    if not variants:
        return lines + ["No results.", ""]

    # Throughput per manager.
    managers = [f"M{i}" for i in range(n)]
    series = {
        v: [res.over_seeds(v, lambda r, i=i: throughput(r["managers"][i])) for i in range(n)]
        for v in variants
    }
    plot = f"{w.id}-throughput.svg"
    grouped_bars(plt, REPORT / plot, managers, series, "bytes per cycle")
    lines += [
        "**Throughput** per manager, read and write, in bytes per cycle:",
        "",
        f"![{w.id} throughput per manager and variant]({plot})",
        "",
    ]
    rows = [[m] + [fmt(series[v][i]) for v in variants] for i, m in enumerate(managers)]
    rows.append(
        ["all"]
        + [fmt(res.over_seeds(v, lambda r: sum(map(throughput, r["managers"])))) for v in variants]
    )
    lines += table(["Manager", *variants], rows)

    # Latency.
    rows = []
    for i in range(n):
        for d in DIRS:
            got = [
                res.over_seeds(
                    v, lambda r, i=i, d=d, q=q: (r["managers"][i][d]["latency"] or {}).get(q)
                )
                for v in variants
                for q in ("p50", "p99")
            ]
            if any(got):
                rows.append([f"M{i} {DIR_NAME[d]}"] + [fmt(g, 0) for g in got])
    header = ["Latency (cycles)"] + [f"{v} {q}" for v in variants for q in ("p50", "p99")]
    lines += ["**Latency**, address handshake to completion:", "", *table(header, rows)]

    # Fairness and the downstream.
    sat = saturating(w)
    rows = []
    for v in variants:
        weights = weights_of(w, v)

        def fairness(r: dict[str, Any], weights: list[float] = weights) -> float | None:
            if len(sat) < 2:
                return None
            return jain([throughput(r["managers"][i]) for i in sat], [weights[i] for i in sat])

        rows.append(
            [
                v,
                fmt(res.over_seeds(v, fairness), 3),
                fmt(res.over_seeds(v, lambda r: r["server"]["utilisation"]), 1, pct=True),
                fmt(res.over_seeds(v, lambda r: r["server"]["turnarounds"]), 0),
            ]
        )
    lines += [
        f"**Fairness and the downstream.** Weighted Jain index over the saturating "
        f"managers ({', '.join(f'M{i}' for i in sat) or 'none'}), weights as the variant "
        "sets them; utilisation of the downstream's service rate; direction turnarounds.",
        "",
        *table(["Variant", "Jain index", "Utilisation", "Turnarounds"], rows),
    ]
    lines += stalls(res, variants)
    lines += extra(res, variants)
    return lines


def stalls(res: Results, variants: list[str]) -> list[str]:
    """Where the heads waited: each stall cause as a fraction of the window's
    cycles, from the telemetry counters, averaged over the managers that
    issued in that direction. Arbitration decides shares only in cycles
    counted as STALL_ARB, or when a decision falls in a STALL_DOWN spell."""
    n = len(res.workload.managers)
    rows = []
    for v in variants:
        for d in DIRS:

            def mean(r: dict[str, Any], d: str = d, cause: str = "") -> float | None:
                values = [
                    m[d]["telemetry"]["stall"].get(cause)
                    for m in r["managers"][:n]
                    if m[d]["transactions"]
                ]
                values = [x for x in values if x is not None]
                return sum(values) / len(values) if values else None

            got = [res.over_seeds(v, lambda r, c=c: mean(r, cause=f"stall_{c}")) for c in CAUSES]
            if any(got):
                rows.append([f"{v} {DIR_NAME[d]}"] + [fmt(g, 1, pct=True) for g in got])
    if not rows:
        return []
    return [
        "**Where heads waited**, each stall cause as a fraction of the window's cycles, "
        "the mean over the managers that issued (from telemetry). "
        "The arbiter decides only among heads that are eligible together: `ARB`, and the "
        "decisions at the end of a `DOWN` spell.",
        "",
        *table(["Variant", *(f"`{c.upper()}`" for c in CAUSES)], rows),
    ]


def extra(res: Results, variants: list[str]) -> list[str]:
    """The metric a workload's question needs, where the common tables lack it."""
    w = res.workload
    lines: list[str] = []
    weighted = [v for v in w.variants if v.weights and v.name in variants]
    if weighted:
        weights = list(weighted[0].weights)
        total = sum(weights)
        rows = []
        for i, wt in enumerate(weights):
            row = [f"M{i}", f"{wt / total:.1%}".replace("%", " %")]
            for v in variants:
                share = res.over_seeds(
                    v,
                    lambda r, i=i: (
                        throughput(r["managers"][i]) / sum(map(throughput, r["managers"]))
                    ),
                )
                row.append(fmt(share, 1, pct=True))
            rows.append(row)
        lines += [
            "**Shares** of the throughput against the share each weight asks for:",
            "",
            *table(["Manager", "Configured", *variants], rows),
        ]
    caps = [
        (v, r["caps"]) for v in variants for r in res.runs[v][:1] if r["caps"]
    ]  # the buckets are the same for every seed
    if caps:
        rows = []
        for v, buckets in caps:
            for k, b in enumerate(buckets):
                worst = {}
                for wi, win in enumerate(b["windows"]):
                    ratio = res.over_seeds(
                        v,
                        lambda r, k=k, wi=wi: (
                            r["caps"][k]["windows"][wi]["worst"]
                            / r["caps"][k]["windows"][wi]["bound"]
                        ),
                    )
                    worst[win["cycles"]] = ratio
                rows.append(
                    [
                        v,
                        f"M{b['manager']} {DIR_NAME[b['direction']]}",
                        f"{b['configured']:.3f}",
                        fmt(res.over_seeds(v, lambda r, k=k: r["caps"][k]["achieved"]), 3),
                        fmt(res.over_seeds(v, lambda r, k=k: r["caps"][k]["error"]), 2, pct=True),
                        *[fmt(worst[c], 3) for c in sorted(worst)],
                    ]
                )
        cycles = sorted(w["cycles"] for w in caps[0][1][0]["windows"])
        lines += [
            "**Caps.** Committed bytes per cycle against `RATE / REG_PERIOD`, and the most "
            "bytes committed in any window of T cycles as a fraction of the NFR-6 bound "
            "(at most 1):",
            "",
            *table(
                [
                    "Variant",
                    "Bucket",
                    "Configured",
                    "Achieved",
                    "Error",
                    *[f"T = {c:,}" for c in cycles],
                ],
                rows,
            ),
        ]
    if any(r["w_hol_stall"] for v in variants for r in res.runs[v]) or w.id == "P7":
        rows = [
            [v, fmt(res.over_seeds(v, lambda r: r["w_hol_stall"]), 2, pct=True)] for v in variants
        ]
        lines += [
            "**W head-of-line stall**, `W_HOL_STALL` as a fraction of the window's cycles:",
            "",
            *table(["Variant", "W_HOL_STALL"], rows),
        ]
    if any(r["reentry"] for v in variants for r in res.runs[v]):
        rows = []
        for k, t in enumerate(e for e in res.runs[variants[0]][0]["reentry"]):
            traffic = w.managers[t["manager"]]
            for v in variants:
                rows.append(
                    [
                        f"M{t['manager']} (idle {traffic.off_cycles:,})",
                        v,
                        fmt(res.over_seeds(v, lambda r, k=k: r["reentry"][k]["first"])),
                        fmt(res.over_seeds(v, lambda r, k=k: r["reentry"][k]["rest"])),
                    ]
                )
        lines += [
            "**Re-entry.** Committed bytes per cycle in the first 500 cycles of each active "
            "period against the rest of it:",
            "",
            *table(["Manager", "Variant", "First 500 cycles", "Rest"], rows),
        ]
    return lines


def p9(plt: Any, everything: list[Results]) -> list[str]:
    metrics = (
        ("queueing_delay", "Queueing delay", "cycles", "queueing_delay"),
        ("downstream_latency", "Downstream latency", "cycles", "downstream_latency"),
        ("committed_bytes_per_cycle", "Bandwidth", "B/cycle", "bytes_per_cycle"),
    )
    points: dict[str, list[tuple[float, float]]] = {m[0]: [] for m in metrics}
    rows = []
    for res in everything:
        worst = {m[0]: 0.0 for m in metrics}
        count = 0
        for runs in res.runs.values():
            for r in runs:
                for m in r["managers"]:
                    for d in DIRS:
                        bench, tel = m[d]["bench"], m[d]["telemetry"]
                        if not bench["commits"]:
                            continue
                        count += 1
                        for key, _, _, tkey in metrics:
                            b, t = bench[key], tel[tkey]
                            if b is None or t is None:
                                continue
                            points[key].append((b, t))
                            if b:
                                worst[key] = max(worst[key], abs(t / b - 1))
        if count:
            rows.append(
                [res.workload.id, str(count)]
                + [f"{worst[m[0]]:.2%}".replace("%", " %") for m in metrics]
            )
    plot = "P9-telemetry.svg"
    agreement(plt, REPORT / plot, [(m[1], points[m[0]]) for m in metrics], [m[2] for m in metrics])
    return [
        "## P9 · Does telemetry tell the truth?",
        "",
        "For every run, manager and direction with commits in the window: the mean queueing "
        "delay, mean downstream latency and committed bandwidth as software derives them from "
        "the counters (ΔQUEUE_ACC / ΔREQS, ΔOCC_ACC / ΔREQS, ΔBYTES / ΔCYCLES), against the "
        "bench's own measurement at the DUT's ports.",
        "",
        f"![Telemetry against the bench]({plot})",
        "",
        *table(["Workload", "Points", *[f"Worst error, {m[1].lower()}" for m in metrics]], rows),
    ]


# ----------------------------------------------------------------------


def main() -> int:
    plt = setup_matplotlib()
    REPORT.mkdir(parents=True, exist_ok=True)
    for old in REPORT.glob("*.svg"):
        old.unlink()
    manifest_path = OUT / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
    everything = [Results(load(p, managers_of(p))) for p in sorted(WORKLOADS.glob("*.toml"))]

    sources = sorted(
        {
            (r["source"]["commit"][:12], r["source"]["dirty"])
            for res in everything
            for runs in res.runs.values()
            for r in runs
            if "source" in r
        }
    )
    missing = [m for res in everything for m in res.missing]
    stale = [s for res in everything for s in res.stale]
    tools = manifest.get("tools", {})
    lines = [
        "# Performance results",
        "",
        "Generated by `make perf-report` (`tools/perf_report.py`) from the results `make perf` "
        "stored in `build/perf/`; do not edit. "
        "**Every result comes from a behavioural downstream model, not real DRAM**, "
        "and compares MemScheduler only with its own baselines.",
        "",
        "Values are the mean over seeds, with the range over seeds in brackets.",
        "",
        "| Source | |",
        "| --- | --- |",
        "| Commits | "
        + (", ".join(f"`{c}`{' (uncommitted changes)' if d else ''}" for c, d in sources) or "–")
        + " |",
        f"| Tools | {', '.join(f'{k} {v}' for k, v in tools.items()) or '–'} |",
        f"| Results | {sum(len(r) for res in everything for r in res.runs.values())} runs; "
        f"{len(missing)} missing, {len(stale)} older than their inputs |",
        "",
    ]
    for res in everything:
        lines += section(plt, res)
    lines += p9(plt, everything)
    if missing or stale:
        lines += ["## Not current", ""]
        lines += [f"- missing: {m}" for m in missing] + [f"- out of date: {s}" for s in stale]
        lines.append("")
    (REPORT / "results.md").write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    print(f"perf-report: wrote {(REPORT / 'results.md').relative_to(ROOT)}")
    if missing or stale:
        print(f"perf-report: {len(missing)} result(s) missing, {len(stale)} out of date")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
