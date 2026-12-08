# Copyright (c) 2026 The MemScheduler authors
#
# Synthesis for the PPA report. For each configuration:
#   - the structural review of NFR-10 (syn/checks/handshake_paths.ys);
#   - Yosys generic synthesis, for comparing logic size across configurations;
#   - Yosys ECP5 synthesis, then nextpnr-ecp5 place and route on the
#     LFE5U-85F, speed grade 8, out of context (the IP's ports are not device
#     pins), with several placement seeds. Fmax is the median over the seeds.
# Each configuration gets build/syn/<name>/; the summary goes to
# build/syn/summary.md and build/syn/summary.json.
#
#   python3 tools/synth.py                 every configuration
#   python3 tools/synth.py CFG-DEF CFG-MIN  only these
#
# Requirements: NFR-7, NFR-8, NFR-9, NFR-10

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from verif.configs import CONFIGS, DEFAULTS  # noqa: E402

OUT = ROOT / "build" / "syn"
FILELIST = ROOT / "rtl" / "filelist.f"
TOP = "memscheduler"

# The target device and the Fmax method.
DEVICE = ["--85k", "--speed", "8", "--package", "CABGA381"]
TARGET_MHZ = 125  # NFR-7
SEEDS = (1, 2, 3, 4, 5)
# nextpnr messages that mean the design needs more of a resource than the
# device has: a result to report, not a failure of the flow.
NO_FIT = ("Unable to place cell", "no BELs remaining")
TIME_LIMIT_S = 3600  # per tool run; a configuration that needs longer is reported as such

# The configurations of verif/configs.py plus these variants.
VARIANTS = {"CFG-DEF R_BUF_DEPTH=0": {"R_BUF_DEPTH": 0}}

# Resources reported, by nextpnr's name for them.
RESOURCES = {
    "TRELLIS_COMB": "LUT4",
    "TRELLIS_FF": "FF",
    "TRELLIS_RAMW": "LUTRAM",
    "DP16KD": "BRAM",
    "MULT18X18D": "DSP",
}


def run(cmd: list[str], cwd: Path, log: Path) -> tuple[bool, str]:
    """Run `cmd` in `cwd` with its output in `log`; (succeeded, last error line)."""
    with log.open("w") as out:
        try:
            done = subprocess.run(
                cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, timeout=TIME_LIMIT_S
            )
        except subprocess.TimeoutExpired:
            return False, f"timed out after {TIME_LIMIT_S} s"
    if done.returncode == 0:
        return True, ""
    errors = [line for line in log.read_text().splitlines() if "ERROR" in line]
    return False, errors[-1].strip() if errors else f"exit code {done.returncode}"


def yosys(work: Path, params: dict[str, int], script: Path, log: str) -> tuple[bool, str]:
    overrides = " ".join(f"-G {name}={value}" for name, value in sorted(params.items()))
    commands = f"plugin -i slang; read_slang -F {FILELIST} {overrides} --top {TOP}; script {script}"
    return run(["yosys", "-q", "-l", log, "-p", commands], work, work / f"{log}.out")


def warnings(work: Path, log: str) -> list[str]:
    """The warnings Yosys wrote to `log` (NFR-9)."""
    return [line for line in (work / log).read_text().splitlines() if line.startswith("Warning:")]


def memory_bits(netlist: Path) -> int:
    """Total bits of the memory cells in a Yosys JSON netlist."""

    def number(value: str | int) -> int:
        return value if isinstance(value, int) else int(value, 2)  # Yosys writes binary

    total = 0
    for module in json.loads(netlist.read_text())["modules"].values():
        for cell in module["cells"].values():
            if cell["type"].startswith("$mem"):
                total += number(cell["parameters"]["WIDTH"]) * number(cell["parameters"]["SIZE"])
    return total


def short_cell(name: str) -> str:
    """The register or memory a placed cell implements, without the suffixes
    technology mapping appends."""
    *scope, last = name.split(".")
    last = re.split(r"_TRELLIS|_LUT4|_CCU2C|_PFUMX|_L6MUX|\$|_DO\b", last)[0]
    return ".".join([*scope, last])


def place_and_route(work: Path, seed: int) -> dict[str, object]:
    report = work / f"pnr_seed{seed}.json"
    ok, error = run(
        ["nextpnr-ecp5", *DEVICE, "--out-of-context", "--json", "memscheduler.json",
         "--freq", str(TARGET_MHZ), "--timing-allow-fail", "--seed", str(seed),
         "--report", report.name, "--log", f"pnr_seed{seed}.log"],
        work, work / f"pnr_seed{seed}.out",
    )  # fmt: skip
    if not ok:
        return {"seed": seed, "error": error}
    data = json.loads(report.read_text())
    path = data["critical_paths"][0]["path"] if data["critical_paths"] else []
    return {
        "seed": seed,
        "fmax": data["fmax"]["aclk"]["achieved"],
        "used": {name: item["used"] for name, item in data["utilization"].items()},
        "available": {name: item["available"] for name, item in data["utilization"].items()},
        "path": [short_cell(path[0]["from"]["cell"]), short_cell(path[-1]["to"]["cell"])]
        if path
        else [],
    }


def synthesise(name: str, params: dict[str, int]) -> dict[str, object]:
    work = OUT / re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
    work.mkdir(parents=True, exist_ok=True)
    result: dict[str, object] = {"name": name, "parameters": {**DEFAULTS, **params}}
    start = time.monotonic()

    ok, error = yosys(work, params, ROOT / "syn" / "checks" / "handshake_paths.ys", "handshake.log")
    if not ok:
        result["handshake_error"] = error

    ok, error = yosys(work, params, ROOT / "syn" / "generic" / "synth.ys", "generic.log")
    if ok:
        stat = json.loads((work / "generic_stat.json").read_text())
        design = stat["design"]
        memories = sum(
            count for kind, count in design["num_cells_by_type"].items() if kind.startswith("$mem")
        )
        result["generic_cells"] = design["num_cells"] - memories
        result["memory_bits"] = memory_bits(work / "generic_netlist.json")
    else:
        result["generic_error"] = error

    ok, error = yosys(work, params, ROOT / "syn" / "ecp5" / "synth.ys", "ecp5.log")
    result["warnings"] = warnings(work, "ecp5.log") + (
        warnings(work, "generic.log") if "generic_error" not in result else []
    )
    if not ok:
        result["error"] = f"ECP5 synthesis: {error}"
        return result
    with ThreadPoolExecutor(max_workers=min(len(SEEDS), os.cpu_count() or 1)) as pool:
        runs = list(pool.map(lambda seed: place_and_route(work, seed), SEEDS))
    placed = [r for r in runs if "fmax" in r]
    if not placed:
        reason = str(runs[0]["error"])
        if any(text in reason for text in NO_FIT):
            result["no_fit"] = f"does not fit the device: {reason}"
        else:
            result["error"] = f"place and route: {reason}"
        return result
    fmax = sorted(float(r["fmax"]) for r in placed)
    median = statistics.median_low(fmax)
    chosen = next(r for r in placed if r["fmax"] == median)
    result.update(
        fmax_median=median, fmax_min=fmax[0], fmax_max=fmax[-1], seeds=len(placed),
        used=chosen["used"], available=chosen["available"], critical_path=chosen["path"],
        failed_seeds=[r["seed"] for r in runs if "fmax" not in r],
        seconds=round(time.monotonic() - start),
    )  # fmt: skip
    return result


def table(results: list[dict[str, object]]) -> str:
    header = ["Configuration", "NFR-10 paths", "Yosys warnings", "Generic cells", "Memory bits",
              *RESOURCES.values(), "Fmax MHz (min–max)", "Critical path"]  # fmt: skip
    rows = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    for r in results:
        warned = r.get("warnings")
        size = [
            "found" if "handshake_error" in r else "none",
            str(len(warned)) if isinstance(warned, list) else "—",
            str(r.get("generic_cells", "—")),
            str(r.get("memory_bits", "—")),
        ]
        if "error" in r or "no_fit" in r:
            note = str(r.get("error") or r["no_fit"])
            cells = [str(r["name"]), *size, *["—"] * len(RESOURCES), "—", note]
        else:
            used, available = r["used"], r["available"]
            assert isinstance(used, dict) and isinstance(available, dict)
            counts = [
                f"{used.get(key, 0)} ({100 * used.get(key, 0) / available[key]:.0f} %)"
                if key in available else "0"
                for key in RESOURCES
            ]  # fmt: skip
            path = r["critical_path"]
            assert isinstance(path, list)
            cells = [str(r["name"]), *size, *counts,
                     f"{r['fmax_median']:.1f} ({r['fmax_min']:.1f}–{r['fmax_max']:.1f})",
                     f"`{path[0]}` → `{path[1]}`" if path else "—"]  # fmt: skip
        rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


def main() -> int:
    if not os.environ.get("MSCH_TOOLCHAIN"):
        print("synth: run 'source tools/env.sh' first", file=sys.stderr)
        return 2
    every = {**CONFIGS, **{name: CONFIGS["CFG-DEF"] | extra for name, extra in VARIANTS.items()}}
    parser = argparse.ArgumentParser(description="Synthesis for the PPA report.")
    parser.add_argument("configs", nargs="*", help=f"some of: {', '.join(every)} (default: all)")
    names = parser.parse_args().configs or list(every)
    unknown = [name for name in names if name not in every]
    if unknown:
        parser.error(f"unknown configuration(s): {', '.join(unknown)}")

    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    for name in names:
        result = synthesise(name, every[name])
        results.append(result)
        status = result.get("error") or result.get("no_fit") or f"{result['fmax_median']:.1f} MHz"
        for key, what in (("generic_error", "generic synthesis"), ("handshake_error", "NFR-10")):
            if key in result:
                status += f"; {what}: {result[key]}"
        print(f"{name}: {status}", flush=True)
    (OUT / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    summary = (
        f"# Synthesis summary\n\nLFE5U-85F-8 (CABGA381), out of context, {len(SEEDS)} placement "
        f"seeds, target {TARGET_MHZ} MHz. Percentages are of the device.\n\n{table(results)}\n"
    )
    (OUT / "summary.md").write_text(summary)
    print(summary)
    failures = ("error", "generic_error", "handshake_error")
    return 1 if any(key in r for r in results for key in failures) else 0


if __name__ == "__main__":
    sys.exit(main())
