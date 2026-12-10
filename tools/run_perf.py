#!/usr/bin/env python3
# Copyright (c) 2026 The MemScheduler authors
#
# run_perf: runs the performance workloads. Every workload file
# in perf/workloads/, every variant it names and every seed it lists is one
# run of perf/test_perf.py; runs go in parallel. Each run's results are
# stored as build/perf/<workload>/<variant>/seed<n>.json as it finishes, and
# a run whose results are newer than the RTL, the harness and its workload
# file is not repeated. Each result records the commit it was run from, and
# build/perf/manifest.json records the commit, the
# tools and the workload files' digests (NFR-11). tools/perf_report.py turns
# the results into reports/perf/.
#
#   python3 tools/run_perf.py                 every workload
#   python3 tools/run_perf.py P1 P5           some
#   python3 tools/run_perf.py --seeds 1 P1    the first seed only (a trial)
#   python3 tools/run_perf.py --again         ignore stored results

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sw" / "python"))

from perf.workload import WORKLOADS, Workload, load, managers_of  # noqa: E402

OUT = ROOT / "build" / "perf"
# What a stored result depends on besides its workload file.
HARNESS = [
    ROOT / "perf" / name for name in ("server.py", "workload.py", "measure.py", "test_perf.py")
]
JOBS = int(os.environ.get("JOBS", "6"))


def result_path(workload: str, variant: str, seed: int) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", variant)
    return OUT / workload / safe / f"seed{seed}.json"


def newest_input(workload: Workload) -> float:
    rtl = [p for p in (ROOT / "rtl").rglob("*") if p.is_file()]
    tb = [p for p in (ROOT / "verif" / "tb").rglob("*.py") if p.is_file()]
    return max(p.stat().st_mtime for p in [*rtl, *tb, *HARNESS, workload.path])


def run_one(path: str, variant: str, seed: int, out: str) -> tuple[str, float, str | None]:
    """One run, in a worker process. Returns (out, seconds, error)."""
    from perf.test_perf import OUT_ENV, SEED_ENV, VARIANT_ENV, WORKLOAD_ENV
    from verif.tb import top

    n = managers_of(Path(path))
    workload = load(Path(path), n)
    chosen = next(v for v in workload.variants if v.name == variant)
    parameters = dict(chosen.parameters)
    if chosen.base == "B0":
        parameters.setdefault("R_BUF_DEPTH", 0)
    begin = time.monotonic()
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    try:
        results = top.run(
            "perf.test_perf",
            "perf_run",
            workload.config,
            seed=seed,
            parameters=parameters,
            extra_env={WORKLOAD_ENV: path, VARIANT_ENV: variant, OUT_ENV: out, SEED_ENV: str(seed)},
        )
    except Exception as exc:  # the build or the simulator failed
        return out, time.monotonic() - begin, f"{type(exc).__name__}: {exc}"
    failed = [
        case.get("name")
        for case in ElementTree.parse(results).getroot().iter("testcase")
        if case.find("failure") is not None or case.find("error") is not None
    ]
    error = f"failed; see {results.parent}" if failed or not Path(out).is_file() else None
    return out, time.monotonic() - begin, error


def tool_versions() -> dict[str, str]:
    def first_line(cmd: list[str]) -> str:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, check=False).stdout.split(
                "\n"
            )[0]
        except OSError:
            return "not found"

    import cocotb

    return {
        "verilator": first_line(["verilator", "--version"]),
        "python": platform.python_version(),
        "cocotb": cocotb.__version__,
    }


def git_state() -> dict[str, object]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
        ).stdout.strip()

    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


def main() -> int:
    parser = argparse.ArgumentParser(description="Performance workloads.")
    parser.add_argument("workloads", nargs="*", help="workload IDs (default: all)")
    parser.add_argument("--seeds", type=int, help="run only the first SEEDS seeds")
    parser.add_argument("--again", action="store_true", help="ignore stored results")
    parser.add_argument("--jobs", type=int, default=JOBS)
    args = parser.parse_args()

    workloads = []
    for path in sorted(WORKLOADS.glob("*.toml")):
        n = managers_of(path)
        workloads.append(load(path, n))
    unknown = set(args.workloads) - {w.id for w in workloads}
    if unknown:
        parser.error(f"unknown workload(s): {sorted(unknown)}")
    chosen = [w for w in workloads if not args.workloads or w.id in args.workloads]

    runs = []
    for w in chosen:
        newest = newest_input(w)
        for v in w.variants:
            for seed in w.seeds[: args.seeds] if args.seeds else w.seeds:
                out = result_path(w.id, v.name, seed)
                if not args.again and out.is_file() and out.stat().st_mtime > newest:
                    continue
                runs.append((str(w.path), v.name, seed, str(out)))
    print(f"perf: {len(runs)} run(s) with {args.jobs} worker(s)", flush=True)

    OUT.mkdir(parents=True, exist_ok=True)
    source = git_state()
    manifest = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        **source,
        "tools": tool_versions(),
        "workloads": {
            w.id: {"file": str(w.path.relative_to(ROOT)), "sha256": w.digest} for w in workloads
        },
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    errors = 0
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(run_one, *r) for r in runs]
        for future in as_completed(futures):
            out, seconds, error = future.result()
            name = Path(out).relative_to(OUT)
            if error:
                errors += 1
                print(f"FAIL  {name}  {error}", flush=True)
            else:
                # Each result names the sources it came from, so a report
                # built from results of several runs can say so (NFR-11).
                result = json.loads(Path(out).read_text())
                result["source"] = source
                Path(out).write_text(json.dumps(result, indent=1) + "\n")
                print(f"done  {name}  {seconds:.0f} s", flush=True)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
