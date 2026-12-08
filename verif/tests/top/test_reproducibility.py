# Copyright (c) 2026 The MemScheduler authors
#
# T-REP-1: the same seed gives the same simulation result (NFR-11). A shorter
# T-RND-1 run (random downstream, traffic and READY patterns, random initial
# state) is run twice with one seed; the two runs must end at the same
# simulated time with the same outcome and the same count in every coverage
# bin, which counts every handshake of every kind on every port. A seed that
# T-RND-1 itself does not use keeps the run directories apart.
# Requirements: NFR-11

from __future__ import annotations

import json
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any

import pytest

from verif.tb import coverage, top

RANDOM = "verif.tests.top.test_random"
SEED = 1001
TRANSACTIONS = 2_000


def outcome(results: Path) -> dict[str, Any]:
    """What a run produced: its test results and its coverage counts."""
    cases = []
    for case in ElementTree.parse(results).getroot().iter("testcase"):
        failed = case.find("failure") is not None or case.find("error") is not None
        props = {p.get("name"): p.get("value") for p in case.iter("property")}
        cases.append((case.get("name"), props.get("sim_time_stop"), failed))
    bins_file = results.parent / coverage.FILE
    bins = json.loads(bins_file.read_text(encoding="utf-8"))["bins"]
    # The second run uses the same directory: it must write both files anew.
    results.unlink()
    bins_file.unlink()
    return {"cases": cases, "bins": bins}


@pytest.mark.req("NFR-11")
def test_t_rep_1_same_seed_same_result() -> None:
    env = {"MSCH_RND_TRANSACTIONS": str(TRANSACTIONS)}
    first = outcome(top.run(RANDOM, "rnd_1_random_traffic", "CFG-DEF", seed=SEED, extra_env=env))
    second = outcome(top.run(RANDOM, "rnd_1_random_traffic", "CFG-DEF", seed=SEED, extra_env=env))
    assert first["cases"] and first["cases"][0][1], "the run recorded no simulated time"
    assert first == second
