# Copyright (c) 2026 The MemScheduler authors
#
# fanin scoreboard: checks that MemScheduler moves every transaction between
# its N upstream ports and its downstream port intact:
#   1. Every downstream AR and AW is the next waiting request of one manager
#      with identical attributes, except AxQOS where the test has declared an
#      override (FR-24), and every upstream request goes downstream (checked
#      when the test drains).
#   2. The downstream ID is {manager, upstream ID}.
#   3. Each downstream W burst is the next burst of the manager that owns its
#      AW, beat for beat (data and strobes), with WLAST on its last beat. A
#      manager's bursts are cut by its AWLEN, not its WLAST (FR-7); a beat
#      whose WLAST disagrees is counted as a fault, not an error.
#   4. Every R beat and B response reaches the manager its ID names, with the
#      upstream ID, data, response and RLAST unchanged.
#   5. Responses of one (manager, ID) arrive upstream in downstream order.
#   6. Responses for nothing outstanding, or with an invalid prefix, are
#      never delivered (FR-23).
# Memory contents are the tests' concern (they know which accesses overlap).
# Written from the documents, never from the RTL. Pure Python.

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, replace
from typing import NoReturn

from verif.tb.monitors.axi import BResp, Handshake, RBeat, Request, Sink, WBeat


class ScoreboardError(AssertionError):
    """MemScheduler moved a transaction wrongly."""


@dataclass
class Counts:
    """What one manager did, as seen on its port and on the downstream port."""

    reads: int = 0  # AR handshakes upstream
    writes: int = 0  # AW handshakes upstream
    r_bursts: int = 0  # RLAST delivered upstream
    b_responses: int = 0  # B delivered upstream
    wlast_faults: int = 0  # upstream W beats whose WLAST disagreed with AWLEN
    dropped_r: int = 0  # unexpected downstream R beats with this prefix
    dropped_b: int = 0


@dataclass
class _State:
    """Transactions in flight; forgotten at reset."""

    up_req: dict[str, list[deque[Request]]]
    up_w: list[deque[WBeat]]
    outstanding: dict[str, Counter[tuple[int, int]]] = field(
        default_factory=lambda: {"ar": Counter(), "aw": Counter()}
    )
    down_aw: deque[tuple[int, int]] = field(default_factory=deque)  # (owner, AWLEN)
    down_w_bursts: deque[list[WBeat]] = field(default_factory=deque)
    down_w_current: list[WBeat] = field(default_factory=list)
    r_route: defaultdict[tuple[int, int], deque[RBeat]] = field(
        default_factory=lambda: defaultdict(deque)
    )
    b_route: defaultdict[tuple[int, int], deque[BResp]] = field(
        default_factory=lambda: defaultdict(deque)
    )
    # Per channel and manager: [requests, bytes] issued downstream since reset.
    issued: dict[str, defaultdict[int, list[int]]] = field(
        default_factory=lambda: {ch: defaultdict(lambda: [0, 0]) for ch in ("ar", "aw")}
    )


class FanInScoreboard:
    def __init__(self, managers: int, s_id_width: int, w_fifo_depth: int = 256) -> None:
        self.managers = managers
        self.s_id_width = s_id_width
        self.w_fifo_depth = w_fifo_depth
        self.counts = [Counts() for _ in range(managers)]
        # Per manager, the AxQOS its requests leave with when the test has
        # enabled the override (FR-24); None: forwarded unchanged. A test
        # changes it only while the manager has no request waiting.
        self.qos_override: list[int | None] = [None] * managers
        # Cycles from one side's handshake to the other's, per path: AR and AW
        # upstream to downstream, W beat by beat, R and B downstream to upstream.
        # "aw_eligible" counts an AW from when it could first be eligible under
        # write-data gating: its handshake, or the upstream beat that brings
        # min(beats, W_FIFO_DEPTH) of its data into the buffer, if that came
        # later.
        self.latencies: dict[str, list[int]] = {
            ch: [] for ch in ("ar", "aw", "aw_eligible", "w", "r", "b")
        }
        self.reset()

    # ----- Sinks for the port monitors

    def upstream(self, manager: int) -> Sink:
        """The sink for manager `manager`'s port."""
        return lambda channel, item: self._upstream(manager, channel, item)

    def downstream(self, channel: str, item: Handshake) -> None:
        if isinstance(item, Request):
            self._down_request(channel, item)
        elif isinstance(item, WBeat):
            self._down_w(item)
        elif isinstance(item, RBeat):
            self._down_response("ar", item, self._state.r_route, item.last)
        else:
            self._down_response("aw", item, self._state.b_route, 1)

    def reset(self) -> None:
        """Forget everything in flight (the whole bench is in reset)."""
        self._state = _State(
            up_req={ch: [deque() for _ in range(self.managers)] for ch in ("ar", "aw")},
            up_w=[deque() for _ in range(self.managers)],
        )

    # ----- Upstream

    def _upstream(self, m: int, channel: str, item: Handshake) -> None:
        state = self._state
        if isinstance(item, Request):
            state.up_req[channel][m].append(item)
            if channel == "ar":
                self.counts[m].reads += 1
            else:
                self.counts[m].writes += 1
        elif isinstance(item, WBeat):
            state.up_w[m].append(item)
        elif isinstance(item, RBeat):
            sent = self._delivered(m, "R", item, state.r_route)
            if (sent.data, sent.resp, sent.last) != (item.data, item.resp, item.last):
                self._fail(
                    item.cycle,
                    f"manager {m} R ID {item.id:#x}: got {_r(item)}, "
                    f"downstream sent {_r(sent)} (cycle {sent.cycle})",
                )
            self.latencies["r"].append(item.cycle - sent.cycle)
            self.counts[m].r_bursts += item.last
        else:
            assert isinstance(item, BResp)
            sent_b = self._delivered(m, "B", item, state.b_route)
            if sent_b.resp != item.resp:
                self._fail(
                    item.cycle,
                    f"manager {m} B ID {item.id:#x}: BRESP {item.resp}, "
                    f"downstream sent {sent_b.resp} (cycle {sent_b.cycle})",
                )
            self.latencies["b"].append(item.cycle - sent_b.cycle)
            self.counts[m].b_responses += 1

    def _delivered[T: (RBeat, BResp)](
        self, m: int, name: str, item: T, route: defaultdict[tuple[int, int], deque[T]]
    ) -> T:
        """The downstream response that an upstream delivery must be."""
        waiting = route.get((m, item.id))
        if not waiting:
            self._fail(
                item.cycle,
                f"manager {m} got {name} ID {item.id:#x}, but no downstream "
                f"{name} for it is waiting (misrouted, duplicated or unexpected)",
            )
        return waiting.popleft()

    # ----- Downstream

    def _split(self, ident: int) -> tuple[int, int]:
        return ident >> self.s_id_width, ident & ((1 << self.s_id_width) - 1)

    def _down_request(self, channel: str, item: Request) -> None:
        m, upstream_id = self._split(item.id)
        name = channel.upper()
        if m >= self.managers:
            self._fail(item.cycle, f"downstream {name} ID {item.id:#x} names manager {m}")
        waiting = self._state.up_req[channel][m]
        if not waiting:
            self._fail(
                item.cycle,
                f"downstream {name} for manager {m}, which has no request waiting: {item}",
            )
        expected = waiting.popleft()
        override = self.qos_override[m]
        if override is not None:
            expected = replace(expected, qos=override)
        if expected.id != upstream_id or expected.attributes() != item.attributes():
            self._fail(
                item.cycle,
                f"downstream {name} for manager {m} is {item}; that manager's "
                f"next request is {expected}",
            )
        self.latencies[channel].append(item.cycle - expected.cycle)
        if channel == "aw":
            # This manager's earlier AWs still on the downstream port claim the
            # first of its unmatched upstream beats; this burst's follow, and
            # the gate opens with the min(beats, W_FIFO_DEPTH)-th of them.
            claimed = sum(length + 1 for owner, length in self._state.down_aw if owner == m)
            beats = self._state.up_w[m]
            # Without gating, an AW can leave before that beat arrives.
            needed = claimed + min(item.len + 1, self.w_fifo_depth) - 1
            start = (
                max(expected.cycle, beats[needed].cycle) if needed < len(beats) else expected.cycle
            )
            self.latencies["aw_eligible"].append(item.cycle - start)
        self._state.outstanding[channel][(m, upstream_id)] += 1
        issued = self._state.issued[channel][m]
        issued[0] += 1
        issued[1] += (item.len + 1) << item.size
        if channel == "aw":
            self._state.down_aw.append((m, item.len))
            self._match_w()

    def _down_w(self, beat: WBeat) -> None:
        state = self._state
        state.down_w_current.append(beat)
        if beat.last:
            state.down_w_bursts.append(state.down_w_current)
            state.down_w_current = []
            self._match_w()
        elif len(state.down_w_current) > 256:
            self._fail(beat.cycle, "a downstream W burst has more than 256 beats")

    def _match_w(self) -> None:
        """Pair downstream W bursts with downstream AWs, in order (AXI4 has no
        WID), and compare each with its owner's next upstream burst."""
        state = self._state
        while state.down_aw and state.down_w_bursts:
            owner, length = state.down_aw.popleft()
            burst = state.down_w_bursts.popleft()
            cycle = burst[-1].cycle
            if len(burst) != length + 1:
                self._fail(
                    cycle,
                    f"downstream W burst of {len(burst)} beats for an AW of "
                    f"{length + 1} (manager {owner})",
                )
            source = state.up_w[owner]
            if len(source) < len(burst):
                self._fail(
                    cycle,
                    f"downstream W burst for manager {owner} has {len(burst)} beats; "
                    f"that manager has sent only {len(source)}",
                )
            for index, beat in enumerate(burst):
                sent = source.popleft()
                self.latencies["w"].append(beat.cycle - sent.cycle)
                if (sent.data, sent.strb) != (beat.data, beat.strb):
                    self._fail(
                        beat.cycle,
                        f"downstream W beat {index} of a burst for manager "
                        f"{owner} differs from the beat it sent at cycle {sent.cycle}",
                    )
                if sent.last != (index == length):
                    self.counts[owner].wlast_faults += 1

    def _down_response(
        self,
        channel: str,
        item: RBeat | BResp,
        route: defaultdict[tuple[int, int], deque],
        last: int,
    ) -> None:
        m, upstream_id = self._split(item.id)
        key = (m, upstream_id)
        outstanding = self._state.outstanding[channel]
        if m >= self.managers or not outstanding[key]:
            if m < self.managers:
                counts = self.counts[m]
                if channel == "ar":
                    counts.dropped_r += 1
                else:
                    counts.dropped_b += 1
            return  # must be dropped: an upstream delivery of it finds nothing waiting
        route[key].append(replace(item, id=upstream_id))
        if last:
            outstanding[key] -= 1

    # ----- End of test

    def issued(self) -> dict[str, defaultdict[int, list[int]]]:
        """Per channel ("ar", "aw") and manager: [requests, bytes] that left
        on the downstream port since reset (T-TEL-1)."""
        return self._state.issued

    def pending(self) -> list[str]:
        """What is still in flight, described; empty once everything completed."""
        state = self._state
        out = []
        for channel in ("ar", "aw"):
            for m, waiting in enumerate(state.up_req[channel]):
                if waiting:
                    out.append(f"manager {m}: {len(waiting)} {channel.upper()} not issued")
            for (m, ident), count in state.outstanding[channel].items():
                if count:
                    kind = "reads" if channel == "ar" else "writes"
                    out.append(f"manager {m} ID {ident:#x}: {count} {kind} not answered")
        for m, beats in enumerate(state.up_w):
            if beats:
                out.append(f"manager {m}: {len(beats)} W beats not sent downstream")
        if state.down_aw or state.down_w_bursts or state.down_w_current:
            out.append("downstream AW and W bursts not paired")
        for name, route in (("R beats", state.r_route), ("B responses", state.b_route)):
            for (m, ident), waiting in route.items():
                if waiting:
                    out.append(f"manager {m} ID {ident:#x}: {len(waiting)} {name} not delivered")
        return out

    def check_drained(self) -> None:
        left = self.pending()
        if left:
            raise ScoreboardError("transactions still in flight: " + "; ".join(left))

    def _fail(self, cycle: int, message: str) -> NoReturn:
        raise ScoreboardError(f"cycle {cycle}: {message}")


def _r(beat: RBeat) -> str:
    return f"(data {beat.data:#x}, resp {beat.resp}, last {beat.last})"
