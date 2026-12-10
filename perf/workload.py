# Copyright (c) 2026 The MemScheduler authors
#
# workload: reads and checks a performance workload file (perf/workloads/
# *.toml). A file fully specifies a run: the configuration, the
# downstream service profile, every manager's traffic, the variants compared
# and what each sets, the warm-up and window lengths and the seeds. The
# harness reads nothing else. Unknown keys are errors, so a typing
# mistake cannot silently fall back to a default.
#
# The variants start from these baselines:
#   B0  request cost, equal strides, one level, no caps, gating off,
#       R_BUF_DEPTH = 0: a plain round-robin interconnect;
#   B1  the defaults out of reset: beat cost, equal strides, gating on,
#       buffered R;
#   B2  B1 with the workload's weights;
#   B3  B1 with the workload's priority levels and bandwidth caps.
# A variant may add overrides of its own (gating per manager, parameters).

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from perf.server import ServerProfile

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = ROOT / "perf" / "workloads"
BASES = ("B0", "B1", "B2", "B3")
COST = {"request": 0, "beat": 1, "byte": 2}


class WorkloadError(ValueError):
    """A workload file is malformed."""


@dataclass(frozen=True)
class Traffic:
    """One manager's traffic."""

    reads: float = 0.5  # fraction of reads
    lengths: tuple[int, ...] = (15,)  # AxLEN choices
    length_weights: tuple[float, ...] = ()  # relative frequency of each; empty: equal
    open: int = 8  # transactions kept open at most
    arrival: str = "saturate"  # saturate, rate or on_off
    rate: float = 0.0  # rate: new transactions per cycle (Bernoulli)
    on_cycles: int = 0  # on_off: cycles saturating, then
    off_cycles: int = 0  # cycles idle
    ids: tuple[int, ...] = (0, 1, 2, 3)
    rready: float = 1.0  # probability RREADY is high in a cycle
    bready: float = 1.0
    w_delay: int = 0  # cycles each write's data waits after its address is next
    active: bool = True  # an inactive manager sends nothing

    def check(self, where: str) -> None:
        if not 0 <= self.reads <= 1:
            raise WorkloadError(f"{where}: reads must be in [0, 1]")
        if not self.lengths or any(not 0 <= n <= 255 for n in self.lengths):
            raise WorkloadError(f"{where}: lengths must be AxLEN values 0..255")
        if self.length_weights and len(self.length_weights) != len(self.lengths):
            raise WorkloadError(f"{where}: one length weight per length")
        if self.open < 1:
            raise WorkloadError(f"{where}: open must be at least 1")
        if self.arrival not in ("saturate", "rate", "on_off"):
            raise WorkloadError(f"{where}: arrival must be saturate, rate or on_off")
        if self.arrival == "rate" and not 0 < self.rate <= 1:
            raise WorkloadError(f"{where}: rate must be in (0, 1]")
        if self.arrival == "on_off" and min(self.on_cycles, self.off_cycles) < 1:
            raise WorkloadError(f"{where}: on_off needs on_cycles and off_cycles")
        if not 0 < self.rready <= 1 or not 0 < self.bready <= 1:
            raise WorkloadError(f"{where}: rready and bready must be in (0, 1]")


@dataclass(frozen=True)
class Variant:
    """One configuration compared: a baseline and what the workload adds."""

    name: str
    base: str
    weights: tuple[float, ...] = ()  # B2: relative weights, to strides by the helper library
    prio: tuple[int, ...] = ()  # B3: MGR_CTRL.PRIO per manager
    # B3: a cap per manager as a fraction of downstream capacity (bytes per
    # cycle at the service rate); 0 or absent: no cap.
    caps: tuple[float, ...] = ()
    wgate: tuple[bool, ...] = ()  # MGR_CTRL.WGATE_EN per manager; empty: the base's
    parameters: dict[str, int] = field(default_factory=dict)  # build parameters


@dataclass(frozen=True)
class Workload:
    id: str
    title: str
    question: str
    metric: str
    config: str
    warmup: int
    window: int
    seeds: tuple[int, ...]
    downstream: ServerProfile
    managers: tuple[Traffic, ...]
    variants: tuple[Variant, ...]
    path: Path
    digest: str  # SHA-256 of the file, for the manifest


def _tuple(value: Any) -> Any:
    return tuple(value) if isinstance(value, list) else value


def _build(cls: type, data: dict[str, Any], where: str, **extra: Any) -> Any:
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise WorkloadError(f"{where}: unknown key(s) {sorted(unknown)}")
    return cls(**{k: _tuple(v) for k, v in data.items()}, **extra)


def load(path: Path, managers: int) -> Workload:
    """The workload in `path`, for a configuration with `managers` managers."""
    raw = path.read_bytes()
    data = tomllib.loads(raw.decode("utf-8"))
    where = path.name
    required = ("id", "title", "question", "metric", "config", "warmup", "window", "seeds")
    missing = [k for k in required if k not in data]
    if missing:
        raise WorkloadError(f"{where}: missing {missing}")
    allowed = set(required) | {"downstream", "defaults", "manager", "variant"}
    unknown = set(data) - allowed
    if unknown:
        raise WorkloadError(f"{where}: unknown key(s) {sorted(unknown)}")

    downstream = _build(ServerProfile, data.get("downstream", {"name": "default"}), where)
    defaults = data.get("defaults", {})
    overrides = data.get("manager", [])
    if len(overrides) > managers:
        raise WorkloadError(f"{where}: {len(overrides)} [[manager]] tables for {managers}")
    traffic = []
    for i in range(managers):
        merged = {**defaults, **(overrides[i] if i < len(overrides) else {})}
        t = _build(Traffic, merged, f"{where} manager {i}")
        t.check(f"{where} manager {i}")
        traffic.append(t)

    variants = []
    for v in data.get("variant", []):
        variant = _build(Variant, v, f"{where} variant")
        if variant.base not in BASES:
            raise WorkloadError(f"{where} {variant.name}: base must be one of {BASES}")
        for name in ("weights", "prio", "caps", "wgate"):
            value = getattr(variant, name)
            if value and len(value) != managers:
                raise WorkloadError(f"{where} {variant.name}: {name} needs {managers} values")
        if any(not 0 <= p <= 3 for p in variant.prio):
            raise WorkloadError(f"{where} {variant.name}: prio values are 0..3")
        variants.append(variant)
    if not variants:
        raise WorkloadError(f"{where}: no [[variant]]")
    names = [v.name for v in variants]
    if len(set(names)) != len(names):
        raise WorkloadError(f"{where}: variant names must be unique")
    if data["warmup"] < 0 or data["window"] < 1 or not data["seeds"]:
        raise WorkloadError(f"{where}: warmup, window and seeds")
    return Workload(
        id=data["id"],
        title=data["title"],
        question=data["question"],
        metric=data["metric"],
        config=data["config"],
        warmup=data["warmup"],
        window=data["window"],
        seeds=tuple(data["seeds"]),
        downstream=downstream,
        managers=tuple(traffic),
        variants=tuple(variants),
        path=path,
        digest=hashlib.sha256(raw).hexdigest(),
    )


def managers_of(path: Path) -> int:
    """NUM_MANAGERS of the configuration a workload file names."""
    from verif.configs import CONFIGS, DEFAULTS

    name = tomllib.loads(path.read_text(encoding="utf-8"))["config"]
    if name not in CONFIGS:
        raise WorkloadError(f"{path.name}: unknown configuration {name}")
    return {**DEFAULTS, **CONFIGS[name]}["NUM_MANAGERS"]


def every(managers: int) -> list[Workload]:
    """Every workload file, in name order."""
    return [load(p, managers) for p in sorted(WORKLOADS.glob("*.toml"))]
