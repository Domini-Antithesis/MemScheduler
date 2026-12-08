# Copyright (c) 2026 The MemScheduler authors
#
# T-SB-1: self-test of the fan-in scoreboard and the port monitor
# (testbench infrastructure). A legal exchange between two managers and the
# downstream port passes and drains. Each scoreboard check is then broken
# by one change to that exchange, and the scoreboard must report it.
# Without a simulator.
# Requirements: NFR-10

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from verif.tb.monitors.axi import BResp, Handshake, PortMonitor, RBeat, Request, WBeat
from verif.tb.scoreboard.fanin import FanInScoreboard, ScoreboardError

S_ID = 2  # upstream ID width; the downstream ID is {manager, ID}
DOWN = -1  # "port" of the downstream side in an exchange

Event = tuple[int, str, Handshake]  # (port, channel, handshake)


def req(ident: int, addr: int, length: int = 0, cycle: int = 0) -> Request:
    return Request(ident, addr, length, 2, 1, 0, 3, 0, 0, cycle)


def down_id(manager: int, ident: int) -> int:
    return manager << S_ID | ident


def legal() -> list[Event]:
    """Manager 0 reads (ID 1) and writes two beats (ID 2); manager 1 reads
    with the same ID 1 and writes one beat with ID 2. The downstream answers
    the reads out of order and interleaves nothing."""
    r0 = req(1, 0x1000, 1)
    w0 = req(2, 0x2000, 1)
    r1 = req(1, 0x8000, 0)
    w1 = req(2, 0x9000, 0)
    return [
        (0, "ar", r0), (1, "ar", r1), (0, "aw", w0), (1, "aw", w1),
        (0, "w", WBeat(0xA0, 0xF, 0, 1)), (0, "w", WBeat(0xA1, 0xF, 1, 2)),
        (1, "w", WBeat(0xB0, 0xF, 1, 2)),
        (DOWN, "ar", replace(r1, id=down_id(1, 1), cycle=3)),
        (DOWN, "ar", replace(r0, id=down_id(0, 1), cycle=4)),
        (DOWN, "aw", replace(w0, id=down_id(0, 2), cycle=4)),
        (DOWN, "w", WBeat(0xA0, 0xF, 0, 5)), (DOWN, "w", WBeat(0xA1, 0xF, 1, 6)),
        (DOWN, "aw", replace(w1, id=down_id(1, 2), cycle=6)),
        (DOWN, "w", WBeat(0xB0, 0xF, 1, 7)),
        (DOWN, "r", RBeat(down_id(0, 1), 0x10, 0, 0, 8)),
        (DOWN, "r", RBeat(down_id(0, 1), 0x11, 0, 1, 9)),
        (DOWN, "r", RBeat(down_id(1, 1), 0x20, 0, 1, 10)),
        (DOWN, "b", BResp(down_id(1, 2), 0, 10)),
        (DOWN, "b", BResp(down_id(0, 2), 2, 11)),
        (0, "r", RBeat(1, 0x10, 0, 0, 10)), (0, "r", RBeat(1, 0x11, 0, 1, 11)),
        (1, "r", RBeat(1, 0x20, 0, 1, 11)),
        (1, "b", BResp(2, 0, 12)), (0, "b", BResp(2, 2, 13)),
    ]  # fmt: skip


def play(events: list[Event], managers: int = 2) -> FanInScoreboard:
    board = FanInScoreboard(managers, S_ID)
    sinks = [board.upstream(m) for m in range(managers)]
    for port, channel, item in events:
        (board.downstream if port == DOWN else sinks[port])(channel, item)
    return board


def test_legal_exchange_drains() -> None:
    board = play(legal())
    board.check_drained()
    assert [(c.reads, c.writes, c.r_bursts, c.b_responses) for c in board.counts] == [
        (1, 1, 1, 1),
        (1, 1, 1, 1),
    ]
    assert all(c.wlast_faults == 0 for c in board.counts)


def edit(index: int, change: Callable[[Handshake], Handshake]) -> Callable[[list[Event]], None]:
    def apply(events: list[Event]) -> None:
        port, channel, item = events[index]
        events[index] = (port, channel, change(item))

    return apply


def drop(index: int) -> Callable[[list[Event]], None]:
    return lambda events: events.pop(index) and None


def swap(a: int, b: int) -> Callable[[list[Event]], None]:
    def apply(events: list[Event]) -> None:
        events[a], events[b] = events[b], events[a]

    return apply


def retarget(index: int, port: int) -> Callable[[list[Event]], None]:
    def apply(events: list[Event]) -> None:
        _, channel, item = events[index]
        events[index] = (port, channel, item)

    return apply


# (name, change to legal(), the words the report must contain)
BROKEN = [
    # 1. Mapping and attributes
    ("downstream AR address changed", edit(7, lambda r: replace(r, addr=0x8004)), "next request"),
    ("downstream AR length changed", edit(8, lambda r: replace(r, len=0)), "next request"),
    ("downstream AW QoS changed", edit(9, lambda r: replace(r, qos=5)), "next request"),
    ("AR issued twice", lambda e: e.insert(8, e[7]), "no request waiting"),
    ("upstream AR never issued", lambda e: e.append((0, "ar", req(3, 0x3000))), "not issued"),
    # 2. ID prefix
    ("downstream ID with the wrong manager", edit(9, lambda r: replace(r, id=down_id(1, 2))),
     "next request"),
    ("downstream ID with the wrong upstream ID", edit(7, lambda r: replace(r, id=down_id(1, 0))),
     "next request"),
    ("downstream ID naming no manager", edit(7, lambda r: replace(r, id=down_id(2, 1))),
     "names manager 2"),
    # 3. W bursts
    ("W data changed", edit(11, lambda w: replace(w, data=0xEE)), "differs"),
    ("W strobe changed", edit(10, lambda w: replace(w, strb=0x7)), "differs"),
    ("W burst of the other manager", swap(4, 6), "differs"),
    ("W burst one beat short", drop(10), "beats for an AW"),
    ("W beat that was never sent upstream", drop(5), "has sent only"),
    # 4. Response routing and contents
    ("R to the wrong manager", retarget(21, 0), "no downstream"),
    ("R data changed", edit(19, lambda r: replace(r, data=0x99)), "downstream sent"),
    ("R response code changed", edit(21, lambda r: replace(r, resp=2)), "downstream sent"),
    ("RLAST moved", edit(19, lambda r: replace(r, last=1)), "downstream sent"),
    ("R with the wrong upstream ID", edit(21, lambda r: replace(r, id=2)), "no downstream"),
    ("B to the wrong manager", retarget(22, 0), "BRESP"),
    ("B response code changed", edit(23, lambda b: replace(b, resp=0)), "BRESP"),
    ("R beat lost", drop(20), "not delivered"),
    ("B lost", drop(23), "not delivered"),
    # 5. Order within one (manager, ID)
    ("R beats of one ID swapped", swap(19, 20), "downstream sent"),
]  # fmt: skip


@pytest.mark.parametrize(("name", "change", "words"), BROKEN, ids=[b[0] for b in BROKEN])
def test_broken_exchange_is_reported(
    name: str, change: Callable[[list[Event]], None], words: str
) -> None:
    events = legal()
    change(events)
    with pytest.raises(ScoreboardError, match=words):
        play(events).check_drained()


def test_unexpected_responses_must_be_dropped() -> None:
    """6. A response for nothing outstanding, or naming no manager, is
    counted as dropped; delivering it is an error."""
    unexpected = [
        (DOWN, "r", RBeat(down_id(1, 3), 0x1, 0, 1, 1)),
        (DOWN, "b", BResp(down_id(0, 0), 0, 1)),
    ]
    board = play(unexpected)
    board.check_drained()
    assert (board.counts[1].dropped_r, board.counts[0].dropped_b) == (1, 1)
    with pytest.raises(ScoreboardError, match="no downstream"):
        play([*unexpected, (1, "r", RBeat(3, 0x1, 0, 1, 2))])
    # A 3-manager system: prefix 3 names no manager and is dropped.
    play([(DOWN, "r", RBeat(down_id(3, 0), 0x1, 0, 1, 1))], managers=3).check_drained()


def test_wlast_fault_is_counted_not_an_error() -> None:
    """FR-7: bursts are cut by AWLEN. A manager's wrong WLAST is a fault of
    that manager, counted for the test to compare with the error flag."""
    events = legal()
    events[4] = (0, "w", WBeat(0xA0, 0xF, 1, 1))  # WLAST on the first of two beats
    events[5] = (0, "w", WBeat(0xA1, 0xF, 0, 2))  # and missing on the last
    board = play(events)
    board.check_drained()
    assert board.counts[0].wlast_faults == 2


def test_reset_forgets_transactions_in_flight() -> None:
    board = play(legal()[:12])
    assert board.pending()
    board.reset()
    board.check_drained()


def test_monitor_reports_handshakes_only() -> None:
    seen: list[tuple[str, Handshake]] = []
    monitor = PortMonitor(lambda channel, item: seen.append((channel, item)))
    port = {
        "arvalid": 1, "arready": 1, "arid": 3, "araddr": 0x40, "arlen": 1, "arsize": 2,
        "arburst": 1, "arlock": 0, "arcache": 3, "arprot": 0, "arqos": 4,
        "awvalid": 1, "awready": 0,  # waiting: no handshake
        "wvalid": 1, "wready": 1, "wdata": 0x55, "wstrb": 0xF, "wlast": 1,
        "rvalid": 0, "rready": 1,
        "bvalid": 1, "bready": 1, "bid": 2, "bresp": 0,
    }  # fmt: skip
    monitor.sample(7, lambda name: port.get(name, 0))
    assert seen == [
        ("ar", Request(3, 0x40, 1, 2, 1, 0, 3, 0, 4, 7)),
        ("w", WBeat(0x55, 0xF, 1, 7)),
        ("b", BResp(2, 0, 7)),
    ]
