# Copyright (c) 2026 The MemScheduler authors
#
# coverage: the functional coverage. Bins seen on the ports are
# counted here from the handshakes the port monitors report; bins that need
# internal state come from tb_coverage in the wrapper, read at the end of the
# test. Each test writes coverage.json in its run directory; tools/coverage.py
# merges them per configuration against `expected_bins`.

from __future__ import annotations

import json
from collections import Counter, deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from verif.tb.monitors.axi import BResp, Handshake, RBeat, Request, Sink, WBeat

FILE = "coverage.json"
DIRS = {"ar": "rd", "aw": "wr"}
BURSTS = ("fixed", "incr", "wrap")
RESPONSES = ("okay", "exokay", "slverr", "decerr")
STALLS = {1: "down", 2: "limit", 3: "budget", 4: "wdata", 5: "arb"}  # stall_e values
ERRORS = ("r_id_invalid", "r_unexpected", "b_id_invalid", "b_unexpected", "wlast_mismatch")


def length_class(length: int) -> str:
    beats = length + 1
    if beats in (1, 2, 16, 256):
        return f"len{beats}"
    return "len3_15" if beats < 16 else "len17_255"


LENGTHS = ("len1", "len2", "len3_15", "len16", "len17_255", "len256")


def expected_bins(params: dict[str, int]) -> list[str]:
    """Every bin a configuration can reach."""
    n = params["NUM_MANAGERS"]
    bins = []
    for d in ("rd", "wr"):
        bins += [f"manager.{m}.{d}" for m in range(n)]
        bins += [f"burst.{d}.{b}" for b in BURSTS]
        bins += [f"length.{d}.{c}" for c in LENGTHS]
        bins += [f"size.{d}.{s}" for s in ("narrow", "full")]
        bins += [f"exclusive.{d}"]
        bins += [f"outstanding.{d}.{o}" for o in ("zero", "mid", "cap")]
        bins += [f"stall.{d}.{s}" for s in STALLS.values() if d == "wr" or s != "wdata"]
        bins += [f"cost_mix.{d}.unit{u}.{mix}" for u in range(3) for mix in ("one", "many")]
        bins += [f"level_change.{d}"]
        bins += [f"bucket.{d}.{b}" for b in ("empty", "mid", "full")]
        bins += [f"response.{d}.{r}" for r in RESPONSES]
    bins += [f"queue.ar.level{lvl}" for lvl in range(params["AR_QUEUE_DEPTH"] + 1)]
    bins += [f"queue.aw.level{lvl}" for lvl in range(params["AW_QUEUE_DEPTH"] + 1)]
    bins += ["queue.w.full"]
    bins += ["write_data.before_aw", "write_data.with_aw", "write_data.after_aw"]
    # A read is oversized when it is longer than the read buffer: possible
    # only with a buffer, and one shorter than the longest burst (256 beats).
    if 0 < params["R_BUF_DEPTH"] < 256:
        bins += ["oversized_read"]
    # A response ID with a manager prefix of N or more exists only when N is
    # not a power of two: otherwise every prefix names a manager.
    id_errors_possible = n & (n - 1) != 0
    bins += [f"error.{e}" for e in ERRORS if id_errors_possible or "id_invalid" not in e]
    # Interleaving across IDs is within one manager: it needs two reads open.
    bins += ["r_interleave.managers"]
    if params["MAX_RD_OUTSTANDING"] > 1:
        bins += ["r_interleave.ids"]
    if params["TELEMETRY_EN"]:
        bins += [
            "telemetry.snapshot_and_clear",
            "telemetry.command_held",
            "telemetry.read_held",
        ]
    bins += ["drain_during_traffic", "reset_during_traffic"]
    return bins


class Coverage:
    """Counts the port bins of one test and writes them, with the internal
    bins, to coverage.json."""

    def __init__(self, n: int, bus_bytes: int, s_id_width: int) -> None:
        self.n = n
        self.full_size = bus_bytes.bit_length() - 1
        self.s_id_width = s_id_width
        self.hits: Counter[str] = Counter()
        self._aw_cycles: list[deque[int]] = [deque() for _ in range(n)]
        self._w_first: list[deque[int]] = [deque() for _ in range(n)]
        self._in_burst = [False] * n
        self._open_r: set[tuple[int, int]] = set()  # downstream (manager, ID) bursts begun

    # ----- Sinks, beside the scoreboard's

    def upstream(self, m: int) -> Sink:
        return lambda channel, item: self._upstream(m, channel, item)

    def _upstream(self, m: int, channel: str, item: Handshake) -> None:
        if isinstance(item, Request):
            d = DIRS[channel]
            self.hits[f"manager.{m}.{d}"] += 1
            self.hits[f"burst.{d}.{BURSTS[item.burst] if item.burst < 3 else 'reserved'}"] += 1
            self.hits[f"length.{d}.{length_class(item.len)}"] += 1
            size = "full" if item.size == self.full_size else "narrow"
            self.hits[f"size.{d}.{size}"] += 1
            if item.lock:
                self.hits[f"exclusive.{d}"] += 1
            if channel == "aw":
                self._aw_cycles[m].append(item.cycle)
                self._pair_writes(m)
        elif isinstance(item, WBeat):
            if not self._in_burst[m]:
                self._w_first[m].append(item.cycle)
                self._pair_writes(m)
            self._in_burst[m] = not item.last
        elif isinstance(item, RBeat):
            if item.last:
                self.hits[f"response.rd.{RESPONSES[item.resp]}"] += 1
        elif isinstance(item, BResp):
            self.hits[f"response.wr.{RESPONSES[item.resp]}"] += 1

    def _pair_writes(self, m: int) -> None:
        while self._aw_cycles[m] and self._w_first[m]:
            aw, w = self._aw_cycles[m].popleft(), self._w_first[m].popleft()
            order = "before_aw" if w < aw else "with_aw" if w == aw else "after_aw"
            self.hits[f"write_data.{order}"] += 1

    def downstream(self, channel: str, item: Handshake) -> None:
        if not isinstance(item, RBeat):
            return
        owner = (item.id >> self.s_id_width, item.id & ((1 << self.s_id_width) - 1))
        for other in self._open_r - {owner}:
            kind = "managers" if other[0] != owner[0] else "ids"
            self.hits[f"r_interleave.{kind}"] += 1
        if item.last:
            self._open_r.discard(owner)
        else:
            self._open_r.add(owner)

    def reset(self) -> None:
        """The bench is in reset: transactions in flight are forgotten."""
        self._aw_cycles = [deque() for _ in range(self.n)]
        self._w_first = [deque() for _ in range(self.n)]
        self._in_burst = [False] * self.n
        self._open_r = set()

    # ----- Internal bins and the file

    def internal(self, dut: Any, params: dict[str, int]) -> Counter[str]:
        """The sticky bits of tb_coverage, as bins."""
        cov = dut.u_cov
        hits: Counter[str] = Counter()

        def bit(value: int, index: int) -> bool:
            return bool(value >> index & 1)

        for ch in ("ar", "aw"):
            levels = int(getattr(cov, f"{ch}_level_seen").value)
            for lvl in range(params[f"{ch.upper()}_QUEUE_DEPTH"] + 1):
                if bit(levels, lvl):
                    hits[f"queue.{ch}.level{lvl}"] += 1
        if int(cov.w_fifo_full.value):
            hits["queue.w.full"] += 1
        for index, d in enumerate(("rd", "wr")):
            out = int(cov.outstanding_seen.value) >> (3 * index)
            for k, name in enumerate(("zero", "mid", "cap")):
                if bit(out, k):
                    hits[f"outstanding.{d}.{name}"] += 1
            stalls = int(cov.stall_seen.value) >> (8 * index)
            for code, name in STALLS.items():
                if bit(stalls, code) and (d == "wr" or name != "wdata"):
                    hits[f"stall.{d}.{name}"] += 1
            mix = int(cov.cost_mix_seen.value) >> (8 * index)
            for unit in range(3):
                for k, name in enumerate(("one", "many")):
                    if bit(mix, 2 * unit + k):
                        hits[f"cost_mix.{d}.unit{unit}.{name}"] += 1
            if bit(int(cov.level_change_seen.value), index):
                hits[f"level_change.{d}"] += 1
            bucket = int(cov.bucket_seen.value) >> (3 * index)
            for k, name in enumerate(("empty", "mid", "full")):
                if bit(bucket, k):
                    hits[f"bucket.{d}.{name}"] += 1
        if int(cov.oversized_seen.value):
            hits["oversized_read"] += 1
        errors = int(cov.error_seen.value)
        for k, name in enumerate(ERRORS):
            if bit(errors, k):
                hits[f"error.{name}"] += 1
        # The control port takes a snapshot-and-clear command in every
        # configuration, but it reaches counters only where telemetry exists.
        if params["TELEMETRY_EN"] and int(cov.snapshot_and_clear_seen.value):
            hits["telemetry.snapshot_and_clear"] += 1
        if params["TELEMETRY_EN"]:
            for signal, name in (
                ("command_held_seen", "telemetry.command_held"),
                ("read_held_seen", "telemetry.read_held"),
            ):
                if int(getattr(cov, signal).value):
                    hits[name] += 1
        for signal, name in (
            ("drain_busy_seen", "drain_during_traffic"),
            ("reset_busy_seen", "reset_during_traffic"),
        ):
            if int(getattr(cov, signal).value):
                hits[name] += 1
        return hits

    def write(self, dut: Any, params: dict[str, int], test: str) -> None:
        """Write this test's bins to coverage.json in the run directory."""
        bins = self.hits + self.internal(dut, params)
        record = {"test": test, "parameters": params, "bins": dict(sorted(bins.items()))}
        Path(FILE).write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")


def tee(*sinks: Sink) -> Callable[[str, Handshake], None]:
    """One sink that passes each handshake to every one of `sinks`."""

    def both(channel: str, item: Handshake) -> None:
        for sink in sinks:
            sink(channel, item)

    return both
