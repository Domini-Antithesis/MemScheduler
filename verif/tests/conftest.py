# Copyright (c) 2026 The MemScheduler authors
#
# The run manifest (NFR-11): every pytest session writes
# build/reports/run-manifest.json with the commit and whether the tree was
# dirty, the arguments, the regression seed, the tool versions and each
# test's outcome. A session whose JUnit results go elsewhere than pytest.xml
# (make coverage, make waves) writes <results name>-manifest.json beside them
# instead, so that it never replaces the record of a make check or make test.
# A test's node ID names its configuration and any seed of
# its own, so the manifest is enough to rerun any test exactly. It records
# nothing about the machine or the user.

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from verif.tb import runner

REPORTS = runner.ROOT / "build" / "reports"
PACKAGES = ("pytest", "pytest-xdist", "cocotb", "cocotbext-axi")

_outcomes: dict[str, str] = {}


def _command(*args: str) -> str | None:
    """The first line a tool prints, or None if it is missing or fails."""
    if not shutil.which(args[0]):
        return None
    try:
        done = subprocess.run(
            args, cwd=runner.ROOT, capture_output=True, text=True, timeout=30, check=True
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (done.stdout or done.stderr).strip()
    return text.splitlines()[0] if text else ""


def _package(name: str) -> str | None:
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def _is_worker(config: Any) -> bool:
    return hasattr(config, "workerinput")  # a pytest-xdist worker, not the controller


def pytest_runtest_logreport(report: Any) -> None:
    if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
        _outcomes[report.nodeid] = report.outcome


def manifest_path(config: Any) -> Path:
    """run-manifest.json, or <results name>-manifest.json for a session whose
    JUnit results are not build/reports/pytest.xml."""
    xmlpath = getattr(config.option, "xmlpath", None)
    if xmlpath and Path(xmlpath).name != "pytest.xml":
        return REPORTS / f"{Path(xmlpath).stem}-manifest.json"
    return REPORTS / "run-manifest.json"


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    if _is_worker(session.config) or session.config.option.collectonly:
        return
    status = _command("git", "status", "--porcelain")
    toolchain = os.environ.get("MSCH_TOOLCHAIN")
    manifest = {
        "finished": datetime.now(UTC).isoformat(timespec="seconds"),
        "arguments": sys.argv[1:],
        "junit": getattr(session.config.option, "xmlpath", None),
        "commit": _command("git", "rev-parse", "HEAD"),
        "dirty": None if status is None else bool(status),
        "regression_seed": runner.regression_seed(),
        "tools": {
            "python": platform.python_version(),
            "verilator": _command("verilator", "--version"),
            "toolchain": Path(toolchain).name if toolchain else None,
            **{name: _package(name) for name in PACKAGES},
        },
        "exit_status": int(exitstatus),
        "counts": {
            s: sum(1 for o in _outcomes.values() if o == s) for s in set(_outcomes.values())
        },
        "tests": dict(sorted(_outcomes.items())),
    }
    path = manifest_path(session.config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
