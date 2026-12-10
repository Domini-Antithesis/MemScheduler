# Copyright (c) 2026 The MemScheduler authors
#
# runner: builds a Verilator model and runs cocotb tests on it, from pytest.
# One build directory per top-level and parameter set, under build/sim/, so
# configurations never share a model. Builds have assertions enabled
# and random initial values for unreset state. A model is rebuilt
# only when one of its inputs changes: cocotb's Verilator runner would
# otherwise recompile every model on every run. Tests may run in parallel
# (pytest-xdist): a model is built by one process at a time, under a lock,
# and each test runs in its own directory beside the model. With
# MSCH_COVERAGE=1 the models collect Verilator line and toggle coverage, in
# build directories of their own, and each run leaves coverage.dat
# (make coverage). With WAVES=1 they are built with VCD tracing,
# also apart, and each run leaves dump.vcd in its directory (make waves). VCD,
# not FST: Verilator's FST writer needs the system lz4 headers.

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import xml.etree.ElementTree as ElementTree
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from pathlib import Path

from cocotb_tools.runner import get_runner

ROOT = Path(__file__).resolve().parents[2]
FILELIST = ROOT / "rtl" / "filelist.f"
WAIVERS = ROOT / "rtl" / "lint_waivers.vlt"  # Verilator only, so not in the file list
SIM_BUILD = ROOT / "build" / "sim"
BUILD_KEY_FILE = "msch-build-key"
COVERAGE_ENV = "MSCH_COVERAGE"  # 1: build models with line and toggle coverage
WAVES_ENV = "WAVES"  # 1: build models with VCD tracing and dump waves (make waves)
COVERAGE_CFG = ROOT / "verif" / "tb" / "coverage.vlt"  # what coverage leaves out

DEFAULT_SEED = 1
# The HDL parameters of a run, as JSON, for the tests inside the simulator.
PARAMETERS_ENV = "MSCH_PARAMETERS"


def regression_seed() -> int:
    """The regression seed: MSCH_SEED if set, else a fixed default (NFR-11)."""
    value = int(os.environ.get("MSCH_SEED", DEFAULT_SEED))
    if value < 1:
        raise ValueError("MSCH_SEED must be a positive integer")
    return value


def filelist_sources(filelist: Path = FILELIST) -> list[Path]:
    """The source files a Verilator `-F` file list names. Only plain paths
    and `//` comments are supported; anything else is refused, so that the
    build key below can never miss an input."""
    sources = []
    for line in filelist.read_text().splitlines():
        entry = line.strip()
        if not entry or entry.startswith("//"):
            continue
        if entry.startswith(("-", "+")) or " " in entry:
            raise ValueError(f"{filelist}: unsupported entry {entry!r}; extend filelist_sources")
        sources.append(filelist.parent / entry)
    return sources


def build_key(config: Mapping[str, object], sources: Sequence[Path]) -> str:
    """A digest of everything a model build depends on: the configuration,
    the tool versions and the content of every source file."""
    digest = hashlib.sha256()
    verilator = shutil.which("verilator")
    tools = {"verilator": str(Path(verilator).resolve()) if verilator else None}
    tools["cocotb"] = version("cocotb")
    digest.update(json.dumps({**config, **tools}, sort_keys=True).encode())
    for path in sources:
        digest.update(str(path.relative_to(ROOT)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def run(
    *,
    toplevel: str,
    test_module: str,
    sources: Sequence[Path] = (),
    parameters: Mapping[str, int] | None = None,
    assertions: bool = True,
    extra_env: Mapping[str, str] | None = None,
    test_filter: str | None = None,
    seed: int | None = None,
) -> Path:
    """Build `toplevel` from the RTL file list plus `sources`, then run every
    cocotb test in `test_module` (a dotted module name) against it.

    `assertions=False` is only for testbenches that observe violations
    themselves, such as the protocol checker's self-test.
    `extra_env` is passed to the tests, for example to select a test set.
    `test_filter` is a regular expression on cocotb test names; only the
    tests it matches run. `seed` overrides the regression seed (MSCH_SEED).
    Returns the results file, in the directory the tests ran in."""
    params = dict(parameters or {})
    tag = "_".join(f"{name}{value}" for name, value in sorted(params.items())) or "default"
    if not assertions:
        tag += "_noassert"
    coverage = os.environ.get(COVERAGE_ENV) == "1"
    if coverage:
        tag += "_cov"
    # A model with VCD tracing (make waves) is built apart, so that switching
    # between it and the normal model never forces a rebuild of either.
    waves = os.environ.get(WAVES_ENV) == "1"
    if waves:
        tag += "_waves"
    build_dir = SIM_BUILD / toplevel / tag
    run_seed = seed if seed is not None else regression_seed()

    build_args = [
        str(WAIVERS),
        "-F",
        str(FILELIST),
        "--assert",
        "-Wall",
        "--x-assign",
        "unique",
        "--x-initial",
        "unique",
        # Toggle coverage leaves out signals wider than 64 bits: data, not control.
        *(
            [
                "--coverage-line",
                "--coverage-toggle",
                "--coverage-max-width",
                "64",
                str(COVERAGE_CFG),
            ]
            if coverage
            else []
        ),
    ]
    defines = {"MSCH_ASSERTIONS": 1} if assertions else {}
    timescale = ("1ns", "1ps")
    all_sources = [WAIVERS, FILELIST, *filelist_sources(), *sources]
    if coverage:
        all_sources.append(COVERAGE_CFG)
    config = {
        "toplevel": toplevel,
        "build_args": build_args,
        "defines": defines,
        "parameters": params,
        "timescale": timescale,
        "waves": waves,
    }
    key = build_key(config, all_sources)
    key_file = build_dir / BUILD_KEY_FILE

    sim = get_runner("verilator")
    build_dir.parent.mkdir(parents=True, exist_ok=True)
    with open(build_dir.parent / f"{build_dir.name}.lock", "w") as lock:
        # Another process may be building this model: wait for it, then use it.
        fcntl.flock(lock, fcntl.LOCK_EX)
        up_to_date = (
            (build_dir / toplevel).is_file() and key_file.is_file() and key_file.read_text() == key
        )
        if not up_to_date:
            key_file.unlink(missing_ok=True)  # an interrupted build is never trusted
            sim.build(
                sources=[str(path) for path in sources],
                build_args=build_args,
                defines=defines,
                parameters=params,
                hdl_toplevel=toplevel,
                build_dir=build_dir,
                timescale=timescale,
                waves=waves,
            )
            key_file.write_text(key)

    # Each test runs in its own directory, so that tests of one model can run
    # at the same time: results, waves and logs never mix.
    run_key = f"{test_module}|{test_filter}|{run_seed}|{sorted((extra_env or {}).items())}"
    run_name = hashlib.sha256(run_key.encode()).hexdigest()[:12]
    test_dir = build_dir / "runs" / f"{test_module.rsplit('.', 1)[-1]}-{run_name}"
    test_dir.mkdir(parents=True, exist_ok=True)
    results = sim.test(
        hdl_toplevel=toplevel,
        hdl_toplevel_lang="verilog",  # sources come through -F, so the runner cannot infer it
        test_module=test_module,
        build_dir=build_dir,
        test_dir=test_dir,
        seed=run_seed,
        # Unreset state starts random, from the same seed (NFR-11).
        plusargs=[f"+verilator+seed+{run_seed}", "+verilator+rand+reset+2"],
        extra_env={**(extra_env or {}), PARAMETERS_ENV: json.dumps(params)},
        test_filter=test_filter,
        waves=waves,
    )
    # A filter that matches nothing would otherwise pass without testing anything.
    ran = sum(1 for _ in ElementTree.parse(results).getroot().iter("testcase"))
    if ran == 0:
        raise RuntimeError(f"no cocotb test in {test_module} matched {test_filter!r}")
    return Path(results)
