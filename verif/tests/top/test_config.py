# Copyright (c) 2026 The MemScheduler authors
#
# T-CFG-1: every named configuration elaborates cleanly (Verilator -Wall),
# and every illegal parameter value stops elaboration with the message that
# names it (NFR-12). Without simulation.
# Requirements: NFR-12

from __future__ import annotations

import shutil
import subprocess

import pytest

from verif.tb import top
from verif.tb.runner import FILELIST, ROOT, WAIVERS

CONFIGURATIONS = top.CONFIGS

# (parameter, illegal value, the end of the message that must name it)
ILLEGAL = [
    ("NUM_MANAGERS", 1, "is outside 2 to 16"),
    ("NUM_MANAGERS", 17, "is outside 2 to 16"),
    ("ADDR_WIDTH", 31, "is outside 32 to 64"),
    ("ADDR_WIDTH", 65, "is outside 32 to 64"),
    ("DATA_WIDTH", 96, "is not 32, 64, 128, 256 or 512"),
    ("DATA_WIDTH", 1024, "is not 32, 64, 128, 256 or 512"),
    ("S_ID_WIDTH", 9, "is outside 1 to 8"),
    ("AR_QUEUE_DEPTH", 3, "is not 2, 4, 8 or 16"),
    ("AW_QUEUE_DEPTH", 32, "is not 2, 4, 8 or 16"),
    ("W_FIFO_DEPTH", 1, "is not a power of two from 2 to 256"),
    ("W_FIFO_DEPTH", 12, "is not a power of two from 2 to 256"),
    ("W_FIFO_DEPTH", 512, "is not a power of two from 2 to 256"),
    ("R_BUF_DEPTH", 1, "is neither 0 nor a power of two from 2 to 256"),
    ("R_BUF_DEPTH", 48, "is neither 0 nor a power of two from 2 to 256"),
    ("MAX_RD_OUTSTANDING", 0, "is outside 1 to 255"),
    ("MAX_RD_OUTSTANDING", 256, "is outside 1 to 255"),
    ("MAX_WR_OUTSTANDING", 0, "is outside 1 to 255"),
    ("COUNTER_WIDTH", 31, "is outside 32 to 64"),
    ("COUNTER_WIDTH", 65, "is outside 32 to 64"),
]


def elaborate(parameters: dict[str, int]) -> subprocess.CompletedProcess[str]:
    verilator = shutil.which("verilator")
    assert verilator, "verilator is not on PATH (source tools/env.sh)"
    overrides = [f"-G{name}={value}" for name, value in parameters.items()]
    command = [
        verilator,
        "--lint-only",
        "-Wall",
        str(WAIVERS),
        "-F",
        str(FILELIST),
        "--top-module",
        "memscheduler",
    ]
    command += overrides
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)


@pytest.mark.req("NFR-12")
@pytest.mark.parametrize("name", list(CONFIGURATIONS))
def test_t_cfg_1_configuration_elaborates(name: str) -> None:
    result = elaborate(CONFIGURATIONS[name])
    assert result.returncode == 0, f"{name} does not elaborate cleanly:\n{result.stderr}"


@pytest.mark.req("NFR-12")
@pytest.mark.parametrize(("parameter", "value", "message"), ILLEGAL)
def test_t_cfg_1_illegal_parameter_stops(parameter: str, value: int, message: str) -> None:
    result = elaborate({parameter: value})
    assert result.returncode != 0, f"{parameter} = {value} elaborated"
    expected = f"memscheduler: {parameter} = {value} {message}"
    assert expected in result.stderr, f"no {expected!r} in:\n{result.stderr}"
