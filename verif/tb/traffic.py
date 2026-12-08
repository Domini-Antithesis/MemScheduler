# Copyright (c) 2026 The MemScheduler authors
#
# traffic: legal AXI4 bursts for tests, and the reference memory that checks
# them end to end. A write's strobes cover exactly the byte lanes each beat
# addresses (AXI A3.4.3), so a reference memory written the same way predicts
# every byte a later read returns. Pure Python.

from __future__ import annotations

import random

from verif.tb.models.downstream import FIXED, INCR, PAGE_BYTES, WRAP, SparseMemory, beat_addresses
from verif.tb.models.upstream import Transaction

BURSTS = (FIXED, INCR, WRAP)
WRAP_LENGTHS = (1, 3, 7, 15)  # AxLEN of 2, 4, 8 and 16 beats


def lanes(address: int, size: int, bus_bytes: int) -> int:
    """The byte lanes, as a WSTRB mask, that a beat at `address` of
    2**size bytes uses on a bus of `bus_bytes` bytes."""
    nbytes = 1 << size
    first = address % bus_bytes
    end = (address - address % nbytes) % bus_bytes + nbytes  # the end of the container
    return ((1 << (end - first)) - 1) << first


def random_burst(
    rng: random.Random, base: int, span: int, bus_bytes: int, max_len: int = 255
) -> tuple[int, int, int, int]:
    """(address, AxLEN, AxSIZE, AxBURST) of a random legal burst inside
    [base, base + span). `span` is a multiple of 4 KiB."""
    max_size = bus_bytes.bit_length() - 1
    size = rng.choice([max_size] * 3 + list(range(max_size)))  # mostly full width
    nbytes = 1 << size
    burst = rng.choice(BURSTS if max_len >= WRAP_LENGTHS[0] else (FIXED, INCR))
    if burst == WRAP:
        length = rng.choice([n for n in WRAP_LENGTHS if n <= max_len])
        total = nbytes * (length + 1)
        address = base + rng.randrange(0, span // total) * total
        address += rng.randrange(0, length + 1) * nbytes  # wrap from any beat
        return address, length, size, burst
    if burst == FIXED:
        length = rng.randrange(0, min(15, max_len) + 1)
        address = base + rng.randrange(0, span - nbytes + 1)
        return address - address % nbytes, length, size, burst  # aligned: stays in one container
    length = rng.choice((0, 1, 3, 15, rng.randrange(0, max_len + 1), max_len))
    length = min(length, max_len, PAGE_BYTES // nbytes - 1)
    page = base + rng.randrange(0, span // PAGE_BYTES) * PAGE_BYTES
    room = PAGE_BYTES - nbytes * (length + 1)  # INCR must not cross 4 KiB
    address = page + rng.randrange(0, room + 1)
    if rng.random() < 0.7:
        address -= address % nbytes  # mostly aligned; unaligned starts are legal too
    return address, length, size, burst


def make_write(
    rng: random.Random,
    ident: int,
    address: int,
    length: int,
    size: int,
    burst: int,
    bus_bytes: int,
    **timing: int,
) -> Transaction:
    """A write of random data over exactly the lanes each beat addresses."""
    data = []
    for beat in beat_addresses(address, length + 1, size, burst):
        mask = lanes(beat, size, bus_bytes)
        if rng.random() < 0.1:
            mask &= rng.getrandbits(bus_bytes)  # sparse strobes are legal too
        data.append((rng.getrandbits(8 * bus_bytes), mask))
    return Transaction(True, ident, address, size, length, burst, data=data, **timing)


def make_read(
    ident: int, address: int, length: int, size: int, burst: int, **timing: int
) -> Transaction:
    return Transaction(False, ident, address, size, length, burst, **timing)


class ReferenceMemory:
    """What memory must hold after the writes that completed with OKAY."""

    def __init__(self, bus_bytes: int) -> None:
        self.bus_bytes = bus_bytes
        self.memory = SparseMemory()

    def write(self, txn: Transaction) -> None:
        bus = self.bus_bytes
        addresses = beat_addresses(txn.addr, txn.len + 1, txn.size, txn.burst)
        for address, (data, strobe) in zip(addresses, txn.data, strict=True):
            base = address - address % bus
            self.memory.write(base, data.to_bytes(bus, "little"), strobe)

    def mismatches(self, txn: Transaction) -> list[str]:
        """How a completed read's data differs from memory, lane by lane."""
        bus = self.bus_bytes
        out = []
        addresses = beat_addresses(txn.addr, txn.len + 1, txn.size, txn.burst)
        for index, (address, data) in enumerate(zip(addresses, txn.rdata, strict=True)):
            mask = lanes(address, txn.size, bus)
            expected = int.from_bytes(self.memory.read(address - address % bus, bus), "little")
            byte_mask = sum(0xFF << (8 * lane) for lane in range(bus) if mask >> lane & 1)
            if (data ^ expected) & byte_mask:
                out.append(
                    f"beat {index} at {address:#x}: {data:#x}, expected {expected:#x} "
                    f"in lanes {mask:#x}"
                )
        return out


def touched(address: int, length: int, size: int, burst: int) -> range:
    """The address range a burst can touch, for keeping concurrent accesses apart."""
    addresses = beat_addresses(address, length + 1, size, burst)
    low = min(addresses) - min(addresses) % (1 << size)
    high = max(addresses) - max(addresses) % (1 << size) + (1 << size)
    return range(low, high)
