# Copyright (c) 2026 The MemScheduler authors
#
# Synthesis for the PPA report. For each configuration:
#   - the structural review of NFR-10 (syn/checks/handshake_paths.ys);
#   - Yosys generic synthesis, for comparing logic size across configurations;
#   - Yosys ECP5 synthesis, then nextpnr-ecp5 place and route on the
#     LFE5U-85F, speed grade 8, out of context (the IP's ports are not device
#     pins), with several placement seeds. Fmax is the median over the seeds.
# Each configuration gets build/syn/<name>/, emptied first so that no output
# of an earlier run can be read as this one's, and leaves its result there in
# result.json as soon as it is done. A configuration whose mapped logic
# already exceeds the device is reported as not fitting without place and
# route, which on such a design only fails after using a great deal of
# memory. The summary, build/syn/summary.md and summary.json, covers every
# configuration with a current result (newer than the RTL and the scripts);
# any other is listed as not run.
#
#   python3 tools/synth.py                 every configuration
#   python3 tools/synth.py CFG-DEF CFG-MIN  only these
#   python3 tools/synth.py --missing        those without a current result
#   python3 tools/synth.py --jobs 2         two configurations at once (each
#                                           places up to PNR_WORKERS seeds at once)
#
# Requirements: NFR-7, NFR-8, NFR-9, NFR-10

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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
# Placement seeds run at once. Each nextpnr process routes alone for up to an
# hour; three leave cores for a test run beside synthesis.
PNR_WORKERS = 3
# The device's capacity, by nextpnr's names: the mapped netlist is checked
# against it before place and route. A LUT4 takes one TRELLIS_COMB and a
# carry cell (CCU2C) two, so their sum is a lower bound on what placement
# needs.
CAPACITY = {"TRELLIS_COMB": 83640, "TRELLIS_FF": 83640, "DP16KD": 208}
# What a stored result depends on, besides the RTL. This file's own settings
# (device, seeds, limits) are not tracked: after changing one, run every
# configuration again.
SCRIPTS = [ROOT / "syn" / d / "synth.ys" for d in ("ecp5", "generic")] + [
    ROOT / "syn" / "checks" / "handshake_paths.ys",
]

# The named configurations plus two variants: the default without
# telemetry and with cut-through reads.
VARIANTS = {
    "CFG-DEF TELEMETRY_EN=0": {"TELEMETRY_EN": 0},
    "CFG-DEF R_BUF_DEPTH=0": {"R_BUF_DEPTH": 0},
}

# The form of result.json. A stored result of another form is not current:
# 2 counts the slang frontend's warnings.
RESULT_FORMAT = 2

# Yosys warnings: its own, or the slang frontend's "<file>:<line>: Warning:";
# and the closing count of every Yosys log.
WARNING = re.compile(r"^(?:\S+:\d+: )?Warning: ")
WARNING_COUNT = re.compile(r"^Warnings: \d+ unique messages?, (\d+) total")
# Waived warnings (rtl/lint_waivers.md): a file and the diagnostic, both in
# the warning's text. W-8: the register block generated with
# retime_read_fanin delays a write after a read with a one-bit shift
# register, which it shifts right by one.
WAIVED_WARNINGS = (("rtl/csr/generated/msch_regs.sv", "[-Wshift-count-overflow]"),)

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


def warnings(work: Path, log: str) -> tuple[list[str], list[str]]:
    """The warnings Yosys wrote to `log` (NFR-9), and of those the waived ones.

    Yosys's own warnings start with "Warning:"; the slang frontend's name the
    source file and line first. ABC's messages are not Yosys warnings. If
    Yosys's closing count is higher than the warnings found, the difference is
    reported too, so that no form this function does not know goes unseen."""
    lines = (work / log).read_text().splitlines()
    found = [line for line in lines if WARNING.match(line)]
    totals = [int(m.group(1)) for line in lines if (m := WARNING_COUNT.match(line))]
    if totals and totals[-1] > len(found):
        found.append(f"{log}: Yosys counts {totals[-1]} warnings, {len(found)} of them found")
    waived = [line for line in found if any(f in line and d in line for f, d in WAIVED_WARNINGS)]
    return [line for line in found if line not in waived], waived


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


def work_dir(name: str) -> Path:
    return OUT / re.sub(r"[^A-Za-z0-9_.-]+", "_", name)


def over_capacity(work: Path) -> str | None:
    """Why the mapped netlist cannot fit the device, or None."""
    cells = json.loads((work / "ecp5_stat.json").read_text())["design"]["num_cells_by_type"]
    needed = {
        "TRELLIS_COMB": cells.get("LUT4", 0) + 2 * cells.get("CCU2C", 0),
        "TRELLIS_FF": cells.get("TRELLIS_FF", 0),
        "DP16KD": cells.get("DP16KD", 0),
    }
    over = [
        f"{RESOURCES[k]} {needed[k]} of {CAPACITY[k]}" for k in CAPACITY if needed[k] > CAPACITY[k]
    ]
    return "does not fit the device: needs " + ", ".join(over) if over else None


def synthesise(name: str, params: dict[str, int]) -> dict[str, object]:
    """Synthesise one configuration and store its result in result.json."""
    work = work_dir(name)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    result = _synthesise(work, name, params)
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def _synthesise(work: Path, name: str, params: dict[str, int]) -> dict[str, object]:
    result: dict[str, object] = {
        "format": RESULT_FORMAT,
        "name": name,
        "parameters": {**DEFAULTS, **params},
    }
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
    logs = ["handshake.log", "ecp5.log"] + ([] if "generic_error" in result else ["generic.log"])
    found = [warnings(work, log) for log in logs]
    result["warnings"] = [line for kept, _ in found for line in kept]
    result["waived_warnings"] = [line for _, waived in found for line in waived]
    if not ok:
        result["error"] = f"ECP5 synthesis: {error}"
        return result
    too_big = over_capacity(work)
    if too_big:
        result["no_fit"] = too_big
        result["seconds"] = round(time.monotonic() - start)
        return result
    with ThreadPoolExecutor(max_workers=min(PNR_WORKERS, os.cpu_count() or 1)) as pool:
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
              *RESOURCES.values(), "Fmax MHz (min–max)", "Seeds routed",
              "Critical path"]  # fmt: skip
    rows = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    for r in results:
        warned, waived = r.get("warnings"), r.get("waived_warnings")
        size = [
            "found" if "handshake_error" in r else "none",
            (str(len(warned)) if isinstance(warned, list) else "—")
            + (f" ({len(waived)} waived)" if isinstance(waived, list) and waived else ""),
            str(r.get("generic_cells", "—")),
            str(r.get("memory_bits", "—")),
        ]
        if "error" in r or "no_fit" in r:
            note = str(r.get("error") or r["no_fit"])
            cells = [str(r["name"]), *size, *["—"] * len(RESOURCES), "—", "—", note]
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
                     f"{r['seeds']} of {len(SEEDS)}",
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
    parser.add_argument(
        "--missing", action="store_true", help="only configurations without a current result"
    )
    parser.add_argument(
        "--scratch",
        type=int,
        metavar="SEEDS",
        help="a trial run with the first SEEDS placement seeds, in build/syn-scratch/; "
        "it neither reads nor replaces the stored results",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        metavar="J",
        help="configurations synthesised at once (default 1); each also places up to "
        f"{PNR_WORKERS} seeds at once, so J × {PNR_WORKERS} place-and-route runs share the machine",
    )
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if args.scratch:
        global OUT, SEEDS
        OUT = ROOT / "build" / "syn-scratch"
        SEEDS = SEEDS[: args.scratch]
    names = args.configs or list(every)
    unknown = [name for name in names if name not in every]
    if unknown:
        parser.error(f"unknown configuration(s): {', '.join(unknown)}")
    if args.missing:
        names = [name for name in names if current(name) is None]

    OUT.mkdir(parents=True, exist_ok=True)
    # Each configuration has its own directory, so they can run side by side.
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(synthesise, name, every[name]): name for name in names}
        for future in as_completed(futures):
            name, result = futures[future], future.result()
            status = (
                result.get("error") or result.get("no_fit") or f"{result['fmax_median']:.1f} MHz"
            )
            for key, what in (
                ("generic_error", "generic synthesis"),
                ("handshake_error", "NFR-10"),
            ):
                if key in result:
                    status += f"; {what}: {result[key]}"
            print(f"{name}: {status}", flush=True)

    # The summary covers every configuration, from the results stored on disk.
    results = []
    for name, params in every.items():
        stored = current(name)
        results.append(
            stored or {"name": name, "parameters": {**DEFAULTS, **params}, "error": "not run"}
        )
    (OUT / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    summary = (
        f"# Synthesis summary\n\nLFE5U-85F-8 (CABGA381), out of context, {len(SEEDS)} placement "
        f"seeds, target {TARGET_MHZ} MHz. A seed that does not finish routing within "
        f"{TIME_LIMIT_S // 60} minutes counts as not routed; Fmax is the median of the seeds "
        f"that routed. Percentages are of the device.\n\n{table(results)}\n"
    )
    (OUT / "summary.md").write_text(summary)
    print(summary)
    failures = ("error", "generic_error", "handshake_error")
    # NFR-9: a warning that is not waived fails the run, as an error does.
    failed = [r for r in results if r.get("warnings") or any(key in r for key in failures)]
    return 1 if failed else 0


def current(name: str) -> dict[str, object] | None:
    """The stored result of `name`, if it is newer than the RTL and the
    synthesis scripts; otherwise None."""
    stored = work_dir(name) / "result.json"
    if not stored.is_file():
        return None
    inputs = [p for p in (ROOT / "rtl").rglob("*") if p.is_file()] + SCRIPTS
    if stored.stat().st_mtime < max(p.stat().st_mtime for p in inputs):
        return None
    result = json.loads(stored.read_text())
    return result if result.get("format") == RESULT_FORMAT else None


if __name__ == "__main__":
    sys.exit(main())
