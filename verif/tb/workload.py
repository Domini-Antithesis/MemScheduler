# Copyright (c) 2026 The MemScheduler authors
#
# workload: random traffic on the own upstream managers of a TopBench, checked
# end to end. Each manager works inside its own region. While a transaction is
# open, nothing else touches its 4 KiB page, so every read has exactly one
# right answer: what the reference memory holds. Writes answered OKAY update
# the reference; reads answered OKAY are compared with it, lane by lane.
# Managers may be made to send wrong WLAST patterns (T-RND-2): MemScheduler
# cuts bursts by AWLEN (FR-7), so such writes still complete normally.

from __future__ import annotations

import random
from dataclasses import dataclass, field

import cocotb
from cocotb.task import Task
from cocotb.triggers import Event

from verif.tb.models.upstream import Transaction
from verif.tb.top import TopBench
from verif.tb.traffic import ReferenceMemory, make_read, make_write, random_burst

PAGES_PER_MANAGER = 32


@dataclass(frozen=True)
class Mix:
    """The shape of the traffic."""

    reads: float = 0.5  # fraction of reads
    ids: tuple[int, ...] = (0, 1, 2, 3)  # upstream IDs used (those that fit S_ID_WIDTH)
    max_len: int = 15  # longest AxLEN
    open: int = 8  # transactions a manager keeps open at most
    addr_delays: tuple[int, ...] = (0,)  # cycles an address waits once next, chosen per burst
    w_delays: tuple[int, ...] = (0,)  # cycles the first W beat waits once next


@dataclass
class _Manager:
    free: list[int]  # pages with nothing open
    open: int = 0
    space: Event = field(default_factory=Event)


class Workload:
    def __init__(
        self,
        bench: TopBench,
        rng: random.Random,
        mix: Mix,
        first_page: int = 0,
        wlast_faults: dict[int, float] | None = None,
    ) -> None:
        if not bench.managers:
            raise ValueError("a Workload needs a TopBench with own managers")
        self.bench = bench
        self.rng = rng
        self.mix = mix
        self.first_page = first_page  # pages before it are left alone (T-RST-2)
        self._tasks: list[Task[None]] = []
        self.reference = ReferenceMemory(bench.bus_bytes)
        self.completed = [0] * bench.n
        self.reads_checked = 0
        self.errors = 0  # transactions answered SLVERR or DECERR
        # Manager: the chance that one of its writes has a wrong WLAST pattern.
        self.wlast_faults = wlast_faults or {}
        self.wrong_wlast_beats = 0  # beats whose WLAST disagreed with AWLEN

    async def run(self, per_manager: int, managers: list[int] | None = None) -> None:
        """`per_manager` transactions on each of `managers` (all by default),
        returning when all have completed."""
        chosen = range(self.bench.n) if managers is None else managers
        self._tasks = [cocotb.start_soon(self._manager(i, per_manager)) for i in chosen]
        for task in self._tasks:
            await task

    def stop(self) -> None:
        """Stop issuing (the bench is being reset; what is open is abandoned)."""
        for task in self._tasks:
            task.cancel()

    async def _manager(self, index: int, count: int) -> None:
        bench, mix, rng = self.bench, self.mix, self.rng
        model = bench.managers[index]
        base = bench.region(index)
        pages = range(self.first_page, self.first_page + PAGES_PER_MANAGER)
        state = _Manager(free=[base + page * 4096 for page in pages])
        ids = [ident for ident in mix.ids if ident < 1 << bench.s_id_width] or [0]
        for _ in range(count):
            while state.open >= mix.open or not state.free:
                state.space.clear()
                await state.space.wait()
            page = state.free.pop(rng.randrange(len(state.free)))
            address, length, size, burst = random_burst(
                rng, page, 4096, bench.bus_bytes, mix.max_len
            )
            timing = {"addr_delay": rng.choice(mix.addr_delays)}
            ident = rng.choice(ids)
            if rng.random() < mix.reads:
                txn = make_read(ident, address, length, size, burst, **timing)
            else:
                timing["w_delay"] = rng.choice(mix.w_delays)
                txn = make_write(
                    rng, ident, address, length, size, burst, bench.bus_bytes, **timing
                )
                chance = self.wlast_faults.get(index, 0.0)
                if chance and rng.random() < chance:
                    txn.wlast = wrong_wlast(rng, length)
                    right = [int(beat == length) for beat in range(length + 1)]
                    self.wrong_wlast_beats += sum(
                        a != b for a, b in zip(txn.wlast, right, strict=True)
                    )
            txn.on_done = lambda t, page=page: self._done(index, state, page, t)
            state.open += 1
            model.submit(txn)
        while state.open:
            state.space.clear()
            await state.space.wait()

    def _done(self, index: int, state: _Manager, page: int, txn: Transaction) -> None:
        if not txn.ok:
            self.errors += 1
        elif txn.write:
            self.reference.write(txn)
        else:
            wrong = self.reference.mismatches(txn)
            if wrong:
                raise AssertionError(f"manager {index} read ID {txn.id:#x} at {txn.addr:#x}: "
                                     + "; ".join(wrong[:4]))  # fmt: skip
            self.reads_checked += 1
        self.completed[index] += 1
        state.free.append(page)
        state.open -= 1
        state.space.set()


def wrong_wlast(rng: random.Random, length: int) -> tuple[int, ...]:
    """A WLAST pattern for a burst of length + 1 beats with at least one beat
    wrong: WLAST early, missing or repeated."""
    pattern = [int(beat == length) for beat in range(length + 1)]
    for beat in {rng.randrange(length + 1) for _ in range(rng.randint(1, 2))}:
        pattern[beat] ^= 1
    return tuple(pattern)
