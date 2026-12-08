# Copyright (c) 2026 The MemScheduler authors
#
# top: the standard environment around tb_memscheduler. On every upstream
# port either a cocotbext-axi AxiMaster (normal traffic) or the own Upstream
# manager model (exact timing and deliberate faults); the downstream model on
# the downstream port; a monitor on every port feeding the fan-in scoreboard;
# the control port driven by name (verif/tb/csr.py); and the protocol checkers
# already bound in the wrapper (they stop the simulation on any violation).

from __future__ import annotations

import os
import random
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotbext.axi import AxiBus, AxiMaster

from verif.configs import CONFIGS, DEFAULTS
from verif.tb import coverage, runner, sim, telemetry
from verif.tb.agents.downstream import DownstreamAgent
from verif.tb.agents.upstream import UpstreamAgent
from verif.tb.csr import Csr
from verif.tb.models.downstream import IDEAL, Downstream, Profile
from verif.tb.models.upstream import Upstream
from verif.tb.monitors.axi import PortMonitor
from verif.tb.monitors.sampler import Sampler
from verif.tb.scoreboard.fanin import FanInScoreboard, ScoreboardError

UPSTREAM_CONTROLS = ("awvalid", "wvalid", "bready", "arvalid", "rready")
DOWNSTREAM_CONTROLS = ("awready", "wready", "bvalid", "arready", "rvalid")

DRAIN_CYCLES = 20_000  # the most a test waits for traffic in flight to finish


SEED_SUFFIX = "/seed"  # in a configuration name: run under another seed


def config() -> dict[str, int]:
    """The parameters of the model under test."""
    return {**DEFAULTS, **sim.parameters()}


class TopBench:
    """Managers on every upstream port, the downstream model, monitors and
    the scoreboard, before reset. `own_managers` selects the Upstream model
    (in `self.managers`, with agents in `self.agents`) instead of AxiMaster
    (in `self.masters`)."""

    def __init__(
        self,
        dut: Any,
        rng: random.Random,
        profile: Profile = IDEAL,
        own_managers: bool = False,
    ) -> None:
        self.dut = dut
        self.cfg = config()
        self.n = self.cfg["NUM_MANAGERS"]
        self.data_width = self.cfg["DATA_WIDTH"]
        self.bus_bytes = self.data_width // 8
        self.s_id_width = self.cfg["S_ID_WIDTH"]
        for i in range(self.n):
            for name in UPSTREAM_CONTROLS:
                getattr(dut.gen_mgr[i], f"s_axi_{name}").value = 0
        for name in DOWNSTREAM_CONTROLS:
            getattr(dut, f"m_axi_{name}").value = 0
        self.csr = Csr(dut)

        self.downstream = Downstream(profile, self.data_width, seed=rng.getrandbits(32))
        self.downstream_agent = DownstreamAgent(dut, "m_axi", self.downstream)

        self.scoreboard = FanInScoreboard(self.n, self.s_id_width, self.cfg["W_FIFO_DEPTH"])
        self.coverage = coverage.Coverage(self.n, self.bus_bytes, self.s_id_width)
        self.sampler = Sampler(dut)
        for i in range(self.n):
            sink = coverage.tee(self.scoreboard.upstream(i), self.coverage.upstream(i))
            self.sampler.add(dut.gen_mgr[i], "s_axi", PortMonitor(sink))
        sink = coverage.tee(self.scoreboard.downstream, self.coverage.downstream)
        self.sampler.add(dut, "m_axi", PortMonitor(sink))
        self.sampler.on_reset(self.scoreboard.reset)
        self.sampler.on_reset(self.coverage.reset)

        self.masters: list[AxiMaster] = []
        self.managers: list[Upstream] = []
        self.agents: list[UpstreamAgent] = []
        if own_managers:
            for i in range(self.n):
                model = Upstream(self.data_width, seed=rng.getrandbits(32))
                self.managers.append(model)
                self.agents.append(
                    UpstreamAgent(dut.gen_mgr[i], "s_axi", model, dut.aclk, dut.aresetn)
                )
        else:
            self.masters = [
                AxiMaster(
                    AxiBus.from_prefix(dut.gen_mgr[i], "s_axi"),
                    dut.aclk,
                    dut.aresetn,
                    reset_active_level=False,
                )
                for i in range(self.n)
            ]

    async def start(self) -> None:
        """Start every component and apply reset."""
        self.downstream_agent.start()
        self.sampler.start()
        for agent in self.agents:
            agent.start()
        await sim.start(self.dut)

    async def reset(self, cycles: int = sim.RESET_CYCLES) -> None:
        """Reset the whole bench while the clock runs (T-RST-2)."""
        await FallingEdge(self.dut.aclk)
        self.dut.aresetn.value = 0
        await ClockCycles(self.dut.aclk, cycles)
        await FallingEdge(self.dut.aclk)
        self.dut.aresetn.value = 1
        await RisingEdge(self.dut.aclk)

    async def drain(self, *, check_telemetry: bool = True) -> None:
        """Wait until every transaction has completed and check that the
        scoreboard holds nothing in flight; then T-TEL-1, unless the test
        checks telemetry itself; then write the test's coverage."""
        for _ in range(DRAIN_CYCLES):
            if all(model.idle for model in self.managers) and not self.scoreboard.pending():
                break
            await RisingEdge(self.dut.aclk)
        await ClockCycles(self.dut.aclk, 4)  # anything late shows up here
        self.scoreboard.check_drained()
        busy = [i for i, model in enumerate(self.managers) if not model.idle]
        if busy:
            raise ScoreboardError(f"managers {busy} still have transactions open")
        if check_telemetry:
            await telemetry.check(self)
        self.coverage.write(self.dut, self.cfg, current_test())

    def region(self, manager: int) -> int:
        """Base address of the region manager `manager` owns in tests (1 MiB each)."""
        return manager << 20


def current_test() -> str:
    """The module and name of the cocotb test running, from what `run` passed."""
    found = re.search(r"\w+", os.environ.get("COCOTB_TEST_FILTER", ""))
    module = os.environ.get("COCOTB_TEST_MODULES", "")
    return f"{module}.{found.group(0) if found else ''}"


def run(
    test_module: str,
    test: str,
    config: str,
    *,
    seed: int | None = None,
    parameters: dict[str, int] | None = None,
    extra_env: dict[str, str] | None = None,
) -> Path:
    """From pytest: run cocotb test `test` of `test_module` on tb_memscheduler
    in configuration `config` (a name in CONFIGS, optionally with a seed
    suffix, "CFG-DEF/seed2": the regression seed plus 1), with extra
    `parameters`. Returns the results file, in the run's directory."""
    config, _, run = config.partition(SEED_SUFFIX)
    if run and seed is None:
        seed = runner.regression_seed() + int(run) - 1
    root = runner.ROOT / "verif"
    return runner.run(
        toplevel="tb_memscheduler",
        test_module=test_module,
        sources=[
            root / "assertions" / "msch_axi_checker.sv",
            root / "tb" / "hdl" / "tb_telemetry_ref.sv",
            root / "tb" / "hdl" / "tb_coverage.sv",
            root / "tb" / "hdl" / "tb_memscheduler.sv",
        ],
        parameters={**CONFIGS[config], **(parameters or {})},
        test_filter=rf"\.{test}(/|$)",
        seed=seed,
        extra_env=extra_env,
    )


def configs(names: Sequence[str] = tuple(CONFIGS), *, second_seed: bool = True) -> list[Any]:
    """pytest parameters for the configurations a top-level test runs on, of
    `names`: CFG-DEF in every tier; the others in the Full tier, and with
    `second_seed` CFG-DEF again under the next seed ("CFG-DEF/seed2").
    A run in a cut-through configuration (R_BUF_DEPTH = 0) also counts for
    FR-20, which asks that the regression pass there."""
    params: list[Any] = []
    for name in names:
        marks = [] if name == "CFG-DEF" else [pytest.mark.full]
        if {**DEFAULTS, **CONFIGS[name]}["R_BUF_DEPTH"] == 0:
            marks.append(pytest.mark.req("FR-20"))
        params.append(pytest.param(name, marks=marks) if marks else name)
        if name == "CFG-DEF" and second_seed:
            params.append(pytest.param(f"{name}{SEED_SUFFIX}2", marks=pytest.mark.full))
    return params
