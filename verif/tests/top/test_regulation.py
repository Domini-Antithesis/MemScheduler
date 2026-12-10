# Copyright (c) 2026 The MemScheduler authors
#
# Regulation, isolation and control, on the own manager models.
#   T-REG-1  Each outstanding cap 0 … MAX (and 255, which acts as MAX) under
#            saturation against a slow memory: on the downstream port a
#            manager never has more reads or writes open than its cap, reaches
#            it and stays there; cap 0 lets nothing through until raised. The
#            memory's latency grows with N × MAX, so that every manager can
#            hold its cap at once within the port's one commit per cycle.
#   T-REG-2  Token bucket, reads on manager 0 and writes on manager 1. Floods
#            after idle gaps, then sustained demand. Over every window of the
#            downstream requests, bytes ≤ CAP + RATE × ⌈cycles / PERIOD⌉ +
#            max_request_bytes − 1, and a flood after a gap does
#            reach CAP − 2 × RATE above the refill. The sustained rate is within
#            1 % of RATE / PERIOD. The bucket level reads CAP after a gap.
#   T-W-7    Manager 0 withholds the data of its first write while the others
#            write, for twice the beats the others send (at least 400
#            cycles), so that their writes fit in the window. Gating on: the
#            W mux never waits for data, the others finish before manager 0
#            sends a beat, and no downstream W burst has an idle cycle inside
#            it. Gating off: the stall is measured, and the others wait behind
#            manager 0. The stall is counted from the W mux's signal in the
#            hierarchy, and with telemetry the W_HOL_STALL counter over each
#            phase must equal that count.
#   T-ISO-2  Manager 0 holds RREADY low for 6 000 cycles; every burst fits in
#            R_BUF_DEPTH. Downstream RVALID never waits for RREADY, and the
#            other managers finish all their traffic meanwhile: about 360
#            transactions of up to 32 beats in all, on every configuration.
#   T-ISO-3  Manager 0 reads bursts longer than R_BUF_DEPTH and accepts R
#            beats one cycle in five. Nothing is lost, the flow control
#            engages (downstream RREADY falls), and an oversized burst has no
#            other read of its manager open beside it.
#   T-CTL-2  Drain one manager under load, then quiesce all: AxREADY falls,
#            accepted work completes, data ahead of an AW that is not accepted
#            waits upstream, the idle bits set, and traffic resumes.
#   T-CTL-4  QoS override on two managers: their requests leave with the
#            programmed AxQOS, the others' pass unchanged, and clearing the
#            enable restores pass-through.
# Requirements: FR-9, FR-10, FR-11, FR-12, FR-19, FR-24, NFR-6

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import cocotb
import pytest
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from verif.tb import telemetry, top
from verif.tb.models.downstream import INCR, INTERLEAVE, Profile
from verif.tb.models.upstream import Transaction, held_low, random_ready
from verif.tb.monitors.axi import BResp, Handshake, PortMonitor, RBeat, Request, WBeat
from verif.tb.top import TopBench
from verif.tb.traffic import make_read, make_write
from verif.tb.workload import Mix, Workload

MODULE = "verif.tests.top.test_regulation"
FAST = Profile("fast", max_reads=256, max_writes=256)  # never the bottleneck
SLOW_MEMORY = Profile(
    "slow_memory", read_latency=40, write_latency=40, max_reads=256, max_writes=256
)
POLL_CYCLES = 5_000


class Observer(PortMonitor):
    """The downstream port per manager (the ID prefix): every request with
    the number its manager had open there before it (address handshake to
    RLAST or B), the cycles spent at each open count, and the cycles an R beat
    waited for RREADY."""

    def __init__(self, bench: TopBench) -> None:
        super().__init__(self._handshake)
        self.n = bench.n
        self.s_id_width = bench.s_id_width
        self.open = {ch: [0] * self.n for ch in ("ar", "aw")}
        self.clear()
        bench.sampler.add(bench.dut, "m_axi", self)

    def clear(self) -> None:
        """Forget what was seen; the open counts stay."""
        self.requests: dict[str, list[list[tuple[Request, int]]]] = {
            ch: [[] for _ in range(self.n)] for ch in ("ar", "aw")
        }
        self.time_at: dict[str, list[Counter[int]]] = {
            ch: [Counter() for _ in range(self.n)] for ch in ("ar", "aw")
        }
        self.r_stalls = 0

    def sample(self, cycle: int, get: Callable[[str], int]) -> None:
        if get("rvalid") and not get("rready"):
            self.r_stalls += 1
        super().sample(cycle, get)
        for ch in ("ar", "aw"):
            for m in range(self.n):
                self.time_at[ch][m][self.open[ch][m]] += 1

    def peak(self, channel: str, m: int) -> int:
        """The most requests manager `m` had open at once. Within a cycle a new
        request counts before a completion, so this never underestimates."""
        return max((before + 1 for _, before in self.requests[channel][m]), default=0)

    def _handshake(self, channel: str, item: Handshake) -> None:
        if isinstance(item, Request):
            m = item.id >> self.s_id_width
            self.requests[channel][m].append((item, self.open[channel][m]))
            self.open[channel][m] += 1
        elif isinstance(item, RBeat) and item.last:
            self.open["ar"][item.id >> self.s_id_width] -= 1
        elif isinstance(item, BResp):
            self.open["aw"][item.id >> self.s_id_width] -= 1


def full_size(bench: TopBench) -> int:
    return bench.bus_bytes.bit_length() - 1


def request_bytes(request: Request) -> int:
    return (request.len + 1) << request.size


def submit(
    bench: TopBench,
    rng: random.Random,
    m: int,
    write: bool,
    length: int,
    size: int,
    k: int,
    **timing: int,
) -> Transaction:
    """A transaction for manager `m` at the start of page `k % 64` of its region."""
    address = bench.region(m) + (k % 64) * 0x1000
    ident = rng.randrange(1 << bench.s_id_width)
    if write:
        txn = make_write(rng, ident, address, length, size, INCR, bench.bus_bytes, **timing)
    else:
        txn = make_read(ident, address, length, size, INCR, **timing)
    bench.managers[m].submit(txn)
    return txn


async def poll(bench: TopBench, condition: Callable[[], Awaitable[bool]], what: str) -> int:
    """Wait until `condition` holds, checking every 10 cycles; returns the cycle."""
    for _ in range(POLL_CYCLES // 10):
        if await condition():
            return bench.sampler.cycle
        await ClockCycles(bench.dut.aclk, 10)
    raise AssertionError(f"{what} within {POLL_CYCLES} cycles")


# --- T-REG-1 -------------------------------------------------------------------

WINDOW = 400  # cycles each round of caps is observed, at least


def cap_scenario(cfg: dict[str, int]) -> tuple[Profile, int, int]:
    """The memory, observation window and requests per manager and direction
    with which every manager can hold its cap at once. Holding cap c against
    latency L takes c / L commits per cycle, and the downstream port commits
    at most one per cycle and direction: with L = 2 × N × the largest cap, all
    managers together need at most half of that."""
    largest = max(cfg["MAX_RD_OUTSTANDING"], cfg["MAX_WR_OUTSTANDING"])
    open_at_once = cfg["NUM_MANAGERS"] * largest
    latency = max(40, 2 * open_at_once)
    window = max(WINDOW, 4 * latency)
    memory = replace(
        SLOW_MEMORY,
        read_latency=latency,
        write_latency=latency,
        max_reads=max(256, open_at_once),
        max_writes=max(256, open_at_once),
    )
    return memory, window, largest * (window // latency + 2) + 4  # enough to stay at the cap


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def reg_1_outstanding_cap(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    memory, window, per_direction = cap_scenario(top.config())
    bench = TopBench(dut, rng, profile=memory, own_managers=True)
    observer = Observer(bench)
    await bench.start()
    n, size = bench.n, full_size(bench)
    maximum = {"ar": bench.cfg["MAX_RD_OUTSTANDING"], "aw": bench.cfg["MAX_WR_OUTSTANDING"]}
    values = [*range(max(maximum.values()) + 1), 255]

    for r in range(-(-len(values) // n)):  # every value at least once per direction
        caps = {
            ch: [values[(r * n + i + shift) % len(values)] for i in range(n)]
            for ch, shift in (("ar", 0), ("aw", 1))
        }
        for i in range(n):
            await bench.csr.update("mgr_limit", i, rd_limit=caps["ar"][i], wr_limit=caps["aw"][i])
        observer.clear()
        # Single beats: R credits and W data never hold a commit back.
        for i in range(n):
            for k in range(per_direction):
                submit(bench, rng, i, False, 0, size, k)
                submit(bench, rng, i, True, 0, size, k)

        await ClockCycles(dut.aclk, window // 2)
        for i in range(n):  # the live status never shows more than the cap
            status = await bench.csr.read("mgr_status1", i)
            for ch, name in (("ar", "rd_outstanding"), ("aw", "wr_outstanding")):
                shown = bench.csr.register("mgr_status1", i).field(name).get(status)
                assert shown <= min(caps[ch][i], maximum[ch]), (
                    f"manager {i}: MGR_STATUS1.{name.upper()} = {shown}, cap {caps[ch][i]}"
                )
        await ClockCycles(dut.aclk, window // 2)

        report = []
        for ch in ("ar", "aw"):
            for i in range(n):
                cap = min(caps[ch][i], maximum[ch])
                peak = observer.peak(ch, i)
                held = observer.time_at[ch][i][cap]
                report.append(f"{ch}[{i}] cap {caps[ch][i]}: peak {peak}, {held} cycles at cap")
                if cap == 0:
                    assert not observer.requests[ch][i], f"{ch}[{i}]: a request passed cap 0"
                    continue
                assert peak <= cap, f"{ch}[{i}]: {peak} open with cap {caps[ch][i]}"
                assert peak == cap, f"{ch}[{i}]: cap {caps[ch][i]} never reached (peak {peak})"
                assert held >= window // 4, f"{ch}[{i}]: only {held} cycles at cap {cap}"
        cocotb.log.info("round %d: %s", r, "; ".join(report))

        for i in range(n):  # back to the reset value: cap-0 traffic now drains
            await bench.csr.update("mgr_limit", i, rd_limit=255, wr_limit=255)
        await bench.drain()


# --- T-REG-2 -------------------------------------------------------------------

PERIOD = 13
FLOODS = 5
GAP = 600  # cycles: refills either bucket from its deepest debt to CAP
SUSTAIN = 12_000  # cycles of sustained demand


def window_excess(events: list[tuple[int, int]], rate: int, period: int) -> int:
    """The most bytes any window of requests carries above the refill bound
    RATE × ⌈cycles / PERIOD⌉; events are (cycle, bytes) in order."""
    best = -(1 << 62)
    for i, (start, _) in enumerate(events):
        total = 0
        for cycle, nbytes in events[i:]:
            total += nbytes
            best = max(best, total - rate * -(-(cycle - start + 1) // period))
    return best


def sustained_rate(events: list[tuple[int, int]]) -> float:
    """Bytes per cycle over the middle 80 % of `events` (cycle, bytes)."""
    cut = len(events) // 10
    middle = events[cut : len(events) - cut]
    return sum(nbytes for _, nbytes in middle[:-1]) / (middle[-1][0] - middle[0][0])


@cocotb.test(timeout_time=60, timeout_unit="ms")
async def reg_2_token_bucket(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=FAST, own_managers=True)
    observer = Observer(bench)
    await bench.start()
    b, size = bench.bus_bytes, full_size(bench)
    # (manager, RATE, CAP, flood AxLENs, sustained AxLENs). CAP is many RATEs,
    # and every flood request carries at least RATE bytes, so a flood after a
    # gap empties the bucket and shows CAP. Each configuration's commit rate is
    # well above RATE / PERIOD, so the bucket is the bottleneck.
    buckets = {
        "ar": (0, b, 24 * b, range(8), (0, 1, 3)),
        "aw": (1, b // 2, 8 * b, range(4), (0, 1, 3)),
    }
    csr = bench.csr
    await csr.update("reg_period", period=PERIOD)
    for ch, (m, rate, cap, _, _) in buckets.items():
        d = "rd" if ch == "ar" else "wr"
        await csr.update(f"{d}_tb_rate", m, rate=rate)
        await csr.update(f"{d}_tb_cap", m, cap=cap)
        await csr.update("mgr_ctrl", m, **{f"{d}_tb_en": 1})  # starts full

    k = 0
    for _ in range(FLOODS):
        await ClockCycles(dut.aclk, GAP)
        for ch, (m, _, cap, lengths, _) in buckets.items():
            d = "rd" if ch == "ar" else "wr"
            level = await csr.read(f"{d}_tb_level", m)
            assert level == cap, f"{d.upper()}_TB_LEVEL[{m}] = {level} after a gap, CAP {cap}"
            flood = 0
            while flood < 4 * cap:  # many CAPs: the bucket empties
                length = rng.choice(lengths)
                submit(bench, rng, m, ch == "aw", length, size, k)
                flood += (length + 1) << size
                k += 1
        await bench.drain()

    first_sustained: dict[str, int] = {}
    for ch, (m, rate, _, _, lengths) in buckets.items():
        first_sustained[ch] = len(observer.requests[ch][m])
        demand = 0
        while demand < 1.2 * SUSTAIN * rate / PERIOD:  # more than the bucket allows
            length = rng.choice(lengths)
            txn = submit(bench, rng, m, ch == "aw", length, rng.choice((size, size - 1)), k)
            demand += (txn.len + 1) << txn.size
            k += 1
    await bench.drain()

    for ch, (m, rate, cap, _, _) in buckets.items():
        events = [(req.cycle, request_bytes(req)) for req, _ in observer.requests[ch][m]]
        largest = max(nbytes for _, nbytes in events)
        excess = window_excess(events, rate, PERIOD)
        measured = sustained_rate(events[first_sustained[ch] :])
        target = rate / PERIOD
        cocotb.log.info(
            "%s bucket of manager %d (RATE %d, CAP %d, PERIOD %d): %d requests; most "
            "bytes above the refill in a window %d, bound %d; sustained %.4f B/cycle, "
            "target %.4f",
            ch.upper(), m, rate, cap, PERIOD, len(events), excess, cap + largest - 1,
            measured, target,
        )  # fmt: skip
        assert excess <= cap + largest - 1, f"NFR-6: {ch.upper()} window bound exceeded"
        assert excess >= cap - 2 * rate, f"{ch.upper()}: a flood never reached CAP"
        assert abs(measured / target - 1) <= 0.01, (
            f"NFR-6: {ch.upper()} sustained rate {measured:.4f}, target {target:.4f}"
        )


# --- T-W-7 ---------------------------------------------------------------------

WITHHOLD = 400  # cycles manager 0 holds its data back, at least


def gaps_inside_bursts(beats: list[WBeat]) -> int:
    return sum(
        beat.cycle - previous.cycle - 1
        for previous, beat in zip(beats, beats[1:], strict=False)
        if not previous.last
    )


@cocotb.test(timeout_time=10, timeout_unit="ms")
async def w_7_withheld_data(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=FAST, own_managers=True)
    beats: list[WBeat] = []

    def w_beats(channel: str, item: Handshake) -> None:
        if isinstance(item, WBeat):
            beats.append(item)

    bench.sampler.add(dut, "m_axi", PortMonitor(w_beats))
    await bench.start()
    hol_signal = dut.u_dut.u_core.w_hol_stall
    hol = [0]

    async def count_hol() -> None:
        while True:
            await FallingEdge(dut.aclk)
            await ReadOnly()
            hol[0] += int(hol_signal.value)

    cocotb.start_soon(count_hol())
    size = full_size(bench)
    max_len = min(bench.cfg["W_FIFO_DEPTH"], 8) - 1  # whole bursts fit the W FIFO

    for gating in (True, False):
        if not gating:
            for i in range(bench.n):
                await bench.csr.update("mgr_ctrl", i, wgate_en=0)
        hol[0] = 0
        beats.clear()
        if bench.cfg["TELEMETRY_EN"]:
            await telemetry.take(dut, bench.csr, clear=True)  # this phase's interval
        lengths = [(i, k, rng.randint(0, max_len)) for i in range(1, bench.n) for k in range(6)]
        # Every beat of the others crosses the one downstream W channel, at
        # most one per cycle, before manager 0 sends its own: hold its data
        # back for twice their beats, which leaves room for address and
        # response latency even with 16 managers.
        withhold = max(WITHHOLD, 2 * sum(length + 1 for _, _, length in lengths))
        withheld = submit(bench, rng, 0, True, max_len, size, 0, w_delay=withhold)
        await ClockCycles(dut.aclk, 20)  # manager 0's AW is first
        others = [submit(bench, rng, i, True, length, size, k) for i, k, length in lengths]
        await bench.drain()
        last_other = max(txn.finished or 0 for txn in others)
        assert withheld.w_first is not None
        if bench.cfg["TELEMETRY_EN"]:
            # drain() took the snapshot that closes the phase's interval.
            counted = (await telemetry.read_snapshot(bench.csr, bench.n)).w_hol_stall
            assert counted == hol[0], f"W_HOL_STALL reads {counted}; the W mux waited {hol[0]}"
        cocotb.log.info(
            "gating %s: W mux waited %d cycles for data; others finished at %d, "
            "manager 0 sent its first beat at %d",
            "on" if gating else "off", hol[0], last_other, withheld.w_first,
        )  # fmt: skip
        if gating:
            assert hol[0] == 0, f"FR-12: the W mux waited {hol[0]} cycles with gating on"
            assert last_other < withheld.w_first, "others waited for manager 0's data"
            assert gaps_inside_bursts(beats) == 0, "idle cycles inside downstream W bursts"
        else:
            assert hol[0] >= withhold // 2, f"only {hol[0]} cycles of W stall with gating off"
            assert last_other > withheld.w_first, "the others did not wait behind manager 0"


# --- T-ISO-2 and T-ISO-3 ------------------------------------------------------------

HOLD = 6_000


@cocotb.test(timeout_time=10, timeout_unit="ms")
async def iso_2_rready_held_low(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=INTERLEAVE, own_managers=True)
    bench.managers[0].rready = held_low(1, HOLD)
    observer = Observer(bench)
    await bench.start()
    depth = bench.cfg["R_BUF_DEPTH"]
    count = 3 * bench.cfg["MAX_RD_OUTSTANDING"] + 4

    held = Workload(bench, rng, Mix(reads=1.0, max_len=depth - 1))
    held_task = cocotb.start_soon(held.run(per_manager=count, managers=[0]))
    # The others' traffic is the same on every configuration, about 360
    # transactions of up to 32 beats, so that it fits in the hold however many
    # managers share the downstream port. Only manager 0's bursts must fill
    # its buffer.
    others = Workload(bench, rng, Mix(reads=0.7, max_len=min(depth, 32) - 1))
    await others.run(per_manager=-(-360 // (bench.n - 1)), managers=list(range(1, bench.n)))
    finished = bench.sampler.cycle
    assert finished < HOLD, f"the other managers needed {finished} cycles"
    assert bench.scoreboard.counts[0].r_bursts == 0, "manager 0 took R while holding RREADY"
    assert observer.requests["ar"][0], "manager 0 committed no read while held"
    await held_task
    await bench.drain()
    assert held.completed[0] == count
    assert observer.r_stalls == 0, f"FR-19: downstream R waited {observer.r_stalls} cycles"


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def iso_3_oversized_slow_manager(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=INTERLEAVE, own_managers=True)
    bench.managers[0].rready = random_ready(0.2, rng.getrandbits(32))
    observer = Observer(bench)
    await bench.start()
    depth, size = bench.cfg["R_BUF_DEPTH"], full_size(bench)
    longest = min(255, 0x1000 // bench.bus_bytes - 1)  # INCR stays in 4 KiB
    lengths = [depth, longest, depth - 1, 2 * depth, 0, longest, depth + 1, 1]

    reads = [submit(bench, rng, 0, False, length, size, k) for k, length in enumerate(lengths)]
    others = Workload(bench, rng, Mix(reads=0.6, max_len=15))
    await others.run(per_manager=60, managers=list(range(1, bench.n)))
    await bench.drain()
    assert all(len(txn.rdata) == txn.len + 1 for txn in reads)

    # An oversized burst commits with no other read of its manager
    # open, and the next read waits until it has been delivered.
    previous_oversized = False
    for request, before in observer.requests["ar"][0]:
        oversized = request.len + 1 > depth
        if oversized or previous_oversized:
            assert before == 0, f"read {request} beside an oversized burst"
        previous_oversized = oversized
    assert observer.r_stalls > 0, "the slow manager never flow-controlled the R channel"
    cocotb.log.info("downstream R waited %d cycles (FR-19 limitation)", observer.r_stalls)


# --- T-CTL-2 ---------------------------------------------------------------------

SLOWER_MEMORY = Profile(
    "slower_memory", read_latency=60, write_latency=60, max_reads=256, max_writes=256
)


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def ctl_2_drain_and_quiesce(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=SLOWER_MEMORY, own_managers=True)
    observer = Observer(bench)
    upstream: list[list[tuple[str, Handshake]]] = [[] for _ in range(bench.n)]
    for i in range(bench.n):
        sink = lambda ch, item, i=i: upstream[i].append((ch, item))  # noqa: E731
        bench.sampler.add(dut.gen_mgr[i], "s_axi", PortMonitor(sink))
    await bench.start()
    n, csr, size = bench.n, bench.csr, full_size(bench)
    k = 0

    def backlog(per_manager: int) -> None:
        nonlocal k
        for i in range(n):
            for _ in range(per_manager):
                # Addresses wait a little now and then, so data runs ahead of them.
                delay = rng.choice((0, 0, 6))
                submit(bench, rng, i, rng.random() < 0.5, rng.randint(0, 3), size, k,
                       addr_delay=delay)  # fmt: skip
                k += 1

    async def mgr_idle(i: int) -> bool:
        return bool(await csr.field("mgr_status1", "idle", i))

    def late_requests(i: int, cycle: int) -> list[Handshake]:
        """Requests manager `i` handed over after `cycle` that admission
        should have held back: any AR, and any AW none of whose data was
        already taken. Within a cycle the monitor reports AW
        before W, as the decision sees it."""
        late: list[Handshake] = []
        owed = 0  # beats of the AWs so far, less the W beats so far
        for ch, h in upstream[i]:
            if ch == "w":
                owed -= 1
            elif ch == "ar" and h.cycle > cycle:
                late.append(h)
            elif ch == "aw" and isinstance(h, Request):
                if h.cycle > cycle and owed >= 0:
                    late.append(h)
                owed += h.len + 1
        return late

    def check_drained(i: int) -> None:
        """Everything manager `i` handed over is done, and it holds no data
        ahead of an address."""
        accepted = [h for ch, h in upstream[i] if ch in ("ar", "aw")]
        down = observer.requests["ar"][i] + observer.requests["aw"][i]
        assert len(down) == len(accepted), f"manager {i}: accepted work not all issued"
        assert observer.open["ar"][i] == observer.open["aw"][i] == 0
        owed = sum(h.len + 1 for ch, h in upstream[i] if ch == "aw" and isinstance(h, Request))
        taken = sum(1 for ch, _ in upstream[i] if ch == "w")
        assert taken == owed, f"manager {i}: {taken} W beats taken for {owed} owed"
        assert not bench.managers[i].idle, f"manager {i} had no backlog left to hold back"

    # Drain one manager while every manager is busy.
    target = n - 1
    backlog(80)
    await ClockCycles(dut.aclk, 100)
    assert not await mgr_idle(target), "MGR_STATUS1.IDLE set while the manager was busy"
    await csr.update("mgr_ctrl", target, enable=0)
    off = bench.sampler.cycle
    idle_at = await poll(bench, lambda: mgr_idle(target), "MGR_STATUS1.IDLE did not set")
    late = late_requests(target, off + 2)
    assert not late, f"manager {target} handed over {late[0]} after admission was cleared"
    check_drained(target)
    assert not await csr.field("status", "idle"), "STATUS.IDLE set while others were busy"
    assert any(
        req.cycle > off for ch in ("ar", "aw") for i in range(n - 1)
        for req, _ in observer.requests[ch][i]
    ), "the other managers stopped while one drained"  # fmt: skip
    cocotb.log.info("manager %d drained in %d cycles", target, idle_at - off)
    await csr.update("mgr_ctrl", target, enable=1)
    await bench.drain()

    # Quiesce everything.
    backlog(80)
    await ClockCycles(dut.aclk, 100)
    await csr.update("ctrl", enable=0)
    off = bench.sampler.cycle

    async def all_idle() -> bool:
        return bool(await csr.field("status", "idle"))

    idle_at = await poll(bench, all_idle, "STATUS.IDLE did not set")
    for i in range(n):
        assert await mgr_idle(i), f"MGR_STATUS1.IDLE[{i}] clear while STATUS.IDLE is set"
        assert not late_requests(i, off + 2), f"manager {i} handed over work after quiesce"
        check_drained(i)
    cocotb.log.info("quiesced in %d cycles", idle_at - off)
    await csr.update("ctrl", enable=1)
    await bench.drain()


# --- T-CTL-4 ---------------------------------------------------------------------


@cocotb.test(timeout_time=10, timeout_unit="ms")
async def ctl_4_qos_override(dut: Any) -> None:
    rng = random.Random(cocotb.RANDOM_SEED)
    bench = TopBench(dut, rng, profile=FAST, own_managers=True)
    observer = Observer(bench)
    await bench.start()
    n, csr, size = bench.n, bench.csr, full_size(bench)
    overrides = {0: 0xA, n - 1: 0x3}

    for phase in ("off", "on", "cleared"):
        for m, value in overrides.items():
            # Changed only while idle: the scoreboard then knows which requests
            # carry the override.
            on = phase == "on"
            await csr.update("mgr_ctrl", m, qos_ovr_en=int(on), qos_ovr_value=value)
            bench.scoreboard.qos_override[m] = value if on else None
        observer.clear()
        sent: list[set[int]] = [set() for _ in range(n)]
        for i in range(n):
            for k in range(24):
                txn = submit(bench, rng, i, k % 2 == 1, rng.randint(0, 3), size, k)
                txn.qos = rng.randrange(16)
                sent[i].add(txn.qos)
        await bench.drain()  # the scoreboard compares every AxQOS
        for m, value in overrides.items():
            out = {req.qos for ch in ("ar", "aw") for req, _ in observer.requests[ch][m]}
            if phase == "on":
                assert out == {value}, f"manager {m} sent AxQOS {sorted(out)} under override"
            else:
                assert out == sent[m], f"manager {m}: AxQOS {sorted(out)}, sent {sorted(sent[m])}"


# --- pytest -----------------------------------------------------------------------


def buffered_configs() -> list[Any]:
    """Configurations with R_BUF_DEPTH > 0."""
    return top.configs(("CFG-DEF", "CFG-NPOT", "CFG-MAX"))


@pytest.mark.req("FR-9")
@pytest.mark.parametrize("config", top.configs())
def test_t_reg_1_outstanding_cap(config: str) -> None:
    top.run(MODULE, "reg_1_outstanding_cap", config)


@pytest.mark.req("FR-10", "NFR-6")
@pytest.mark.parametrize("config", top.configs())
def test_t_reg_2_token_bucket(config: str) -> None:
    top.run(MODULE, "reg_2_token_bucket", config)


@pytest.mark.req("FR-12", "FR-25")
@pytest.mark.parametrize("config", top.configs())
def test_t_w_7_withheld_data(config: str) -> None:
    top.run(MODULE, "w_7_withheld_data", config)


@pytest.mark.req("FR-19")
@pytest.mark.parametrize("config", buffered_configs())
def test_t_iso_2_rready_held_low(config: str) -> None:
    top.run(MODULE, "iso_2_rready_held_low", config)


@pytest.mark.req("FR-19")
# Not on CFG-MAX: its 256-beat read buffer holds the longest AXI burst, so no
# read can be oversized there.
@pytest.mark.parametrize("config", top.configs(("CFG-DEF", "CFG-NPOT")))
def test_t_iso_3_oversized_slow_manager(config: str) -> None:
    top.run(MODULE, "iso_3_oversized_slow_manager", config)


@pytest.mark.req("FR-11")
@pytest.mark.parametrize("config", top.configs())
def test_t_ctl_2_drain_and_quiesce(config: str) -> None:
    top.run(MODULE, "ctl_2_drain_and_quiesce", config)


@pytest.mark.req("FR-24")
@pytest.mark.parametrize("config", top.configs())
def test_t_ctl_4_qos_override(config: str) -> None:
    top.run(MODULE, "ctl_4_qos_override", config)
