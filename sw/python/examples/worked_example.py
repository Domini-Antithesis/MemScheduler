# Copyright (c) 2026 The MemScheduler authors
#
"""The worked example of the README's programming guide: four managers on a
128-bit port, the CPU at a higher priority
with read and write caps, weights 4 : 2 : 1 for the accelerator, the DMA and
the stream, a read cap on the DMA; then one measured interval, reported per
manager.

On a Linux system with the control window mapped at a physical address:

    sudo python3 worked_example.py --base 0x43C00000 --clock-hz 75e6

`DevMemBus` maps the window through /dev/mem. It is meant for bring-up and
lab use; production software would use the C header in sw/c/ or a kernel
driver. The configuration and the report do not depend on the bus: the
verification runs them against the RTL (T-SW-3, verif/tests/top/test_software.py).
"""

from __future__ import annotations

import argparse
import mmap
import os
import time

from memscheduler.driver import DIRECTIONS, STALL_CAUSES, Interval, MemScheduler

WINDOW = 0x2000  # the 8 KiB control window

CPU, ACCELERATOR, DMA, STREAM = 0, 1, 2, 3
WEIGHTS = {ACCELERATOR: 4, DMA: 2, STREAM: 1}
CAPS = {(CPU, "rd"): 600e6, (CPU, "wr"): 300e6, (DMA, "rd"): 150e6}  # bytes per second
BURSTS = {(CPU, "rd"): 64, (CPU, "wr"): 64, (DMA, "rd"): 256}  # largest burst, bytes


def configure(ms: MemScheduler, clock_hz: float) -> None:
    """Apply the guide's policy. Caps first, then the priority, so that the
    CPU is never uncapped at the higher level."""
    hw = ms.discover()
    if hw.managers < 4:
        raise SystemExit(
            f"the worked example needs 4 managers; this MemScheduler has {hw.managers}"
        )
    ms.set_caps(CAPS, clock_hz, BURSTS)
    ms.set_weights(WEIGHTS)
    ms.set_priority(CPU, 1)


def report(interval: Interval, clock_hz: float) -> list[str]:
    """One line per manager and direction with traffic: bandwidth, latency
    behind MemScheduler, delay inside it, and the stall causes."""
    lines = [f"interval: {interval.cycles} cycles ({interval.cycles / clock_hz * 1e3:.3f} ms)"]
    for manager in range(len(interval.managers)):
        for d in DIRECTIONS:
            if not interval.counters(manager, d).reqs:
                continue
            stalls = ", ".join(
                f"{cause} {interval.stall_fraction(manager, d, cause):.0%}"
                for cause in STALL_CAUSES
                if not (cause == "wdata" and d == "rd")
            )
            mbps = interval.bandwidth(manager, d, clock_hz) / 1e6
            lines.append(
                f"manager {manager} {d}: {mbps:.1f} MB/s, "
                f"latency {interval.latency(manager, d):.1f} cycles, "
                f"queueing {interval.queueing_delay(manager, d):.1f} cycles; stalls: {stalls}"
            )
    lines.append(f"W channel waited for data: {interval.w_hol_stall} cycles")
    return lines


class DevMemBus:
    """The control window mapped from physical memory (Linux, needs root)."""

    def __init__(self, base: int, device: str = "/dev/mem") -> None:
        page = mmap.PAGESIZE
        self._skew = base % page
        fd = os.open(device, os.O_RDWR | os.O_SYNC)
        try:
            self._map = mmap.mmap(fd, WINDOW + self._skew, offset=base - self._skew)
        finally:
            os.close(fd)
        # 32-bit words: each access is one aligned word, not a byte copy.
        self._words = memoryview(self._map).cast("I")

    def read(self, offset: int) -> int:
        return self._words[(self._skew + offset) // 4]

    def write(self, offset: int, value: int) -> None:
        self._words[(self._skew + offset) // 4] = value

    def close(self) -> None:
        self._words.release()
        self._map.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--base",
        type=lambda s: int(s, 0),
        required=True,
        help="physical address of the control window",
    )
    parser.add_argument("--clock-hz", type=float, required=True, help="MemScheduler's clock")
    parser.add_argument(
        "--seconds", type=float, default=1.0, help="length of the measured interval"
    )
    parser.add_argument("--device", default="/dev/mem")
    args = parser.parse_args()

    bus = DevMemBus(args.base, args.device)
    try:
        ms = MemScheduler(bus)
        configure(ms, args.clock_hz)
        ms.start_interval()
        time.sleep(args.seconds)
        print("\n".join(report(ms.end_interval(), args.clock_hz)))
    finally:
        bus.close()


if __name__ == "__main__":
    main()
