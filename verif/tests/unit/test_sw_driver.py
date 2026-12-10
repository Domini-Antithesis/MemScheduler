# Copyright (c) 2026 The MemScheduler authors
#
# T-SW-2: the software driver (sw/python/memscheduler/driver.py) and the
# worked examples of the integration guide (sw/python/examples/,
# sw/c/examples/), against a register image without a simulator: discovery
# decodes every hardware parameter and refuses a wrong ID or major version;
# weights, priority and caps write the values the helpers compute, and caps
# replace every bucket; an interval's metrics follow the counter definitions, on
# the guide's own illustrative numbers. The C example is compiled with warnings
# as errors, and the register image it leaves equals the Python driver's.
# The driver against the RTL is T-SW-3.
# Requirements: FR-10, FR-15, FR-25, FR-26

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from memscheduler import helpers, regs
from memscheduler.driver import DriverError, HwConfig, MemScheduler
from sw.python.examples import worked_example

ROOT = Path(__file__).resolve().parents[3]
C_EXAMPLE = ROOT / "sw" / "c" / "examples" / "worked_example.c"
WINDOW_WORDS = 0x2000 // 4

# CFG-DEF as the hardware-configuration registers report it.
DEFAULT = {
    "num_managers": 4,
    "s_id_width": 4,
    "data_bytes_log2": 4,
    "addr_width": 32,
    "telemetry": 1,
    "counter_width": 48,
    "ar_queue_depth_log2": 2,
    "aw_queue_depth_log2": 2,
    "w_fifo_depth_log2": 4,
    "r_buf_depth_log2": 5,
    "max_rd_outstanding": 8,
    "max_wr_outstanding": 8,
}


def word(name: str, **fields: int) -> int:
    register = regs.GLOBAL[name]
    return sum(register.field(f).put(v) for f, v in fields.items())


class Image:
    """The control window as plain memory: the reset values of the register
    model, the discovery registers of a given build, and a log of writes."""

    def __init__(
        self, params: dict[str, int] = DEFAULT, version: tuple[int, int, int] = (1, 0, 0)
    ) -> None:
        self.words = [0] * WINDOW_WORDS
        for register in regs.GLOBAL.values():
            if register.reset is not None:
                self.words[register.offset // 4] = register.reset
        for m in range(regs.MGR_COUNT):
            for name, register in regs.MANAGER.items():
                if register.reset is not None:
                    self.words[regs.manager_address(m, name) // 4] = register.reset
        hw0 = {
            k: v for k, v in params.items() if k in {f.name for f in regs.GLOBAL["hw_cfg0"].fields}
        }
        hw1 = {
            k: v for k, v in params.items() if k in {f.name for f in regs.GLOBAL["hw_cfg1"].fields}
        }
        self.words[regs.global_address("hw_cfg0") // 4] = word("hw_cfg0", **hw0)
        self.words[regs.global_address("hw_cfg1") // 4] = word("hw_cfg1", **hw1)
        major, minor, patch = version
        self.words[regs.global_address("version") // 4] = word(
            "version", major=major, minor=minor, patch=patch
        )
        self.words[regs.global_address("source_rev") // 4] = 0x5562A8B
        self.writes: list[tuple[int, int]] = []

    def read(self, offset: int) -> int:
        assert offset % 4 == 0 and 0 <= offset < 0x2000, offset
        return self.words[offset // 4]

    def write(self, offset: int, value: int) -> None:
        assert offset % 4 == 0 and 0 <= offset < 0x2000 and 0 <= value < 1 << 32, (offset, value)
        self.words[offset // 4] = value
        self.writes.append((offset, value))

    def get(self, name: str, field: str, manager: int | None = None) -> int:
        register = regs.GLOBAL[name] if manager is None else regs.MANAGER[name]
        address = (
            regs.global_address(name) if manager is None else regs.manager_address(manager, name)
        )
        return register.field(field).get(self.words[address // 4])

    def set_pair(self, name: str, value: int, manager: int | None = None) -> None:
        for half, shift in (("lo", 0), ("hi", 32)):
            address = (
                regs.global_address(f"{name}_{half}")
                if manager is None
                else regs.manager_address(manager, f"{name}_{half}")
            )
            self.words[address // 4] = value >> shift & 0xFFFF_FFFF


@pytest.mark.req("FR-26")
def test_discover_decodes_every_parameter() -> None:
    odd = {
        **DEFAULT,
        "num_managers": 5,
        "data_bytes_log2": 6,
        "addr_width": 64,
        "r_buf_depth_log2": 0,
        "telemetry": 0,
        "counter_width": 0,
        "max_rd_outstanding": 255,
        "max_wr_outstanding": 3,
    }
    hw = MemScheduler(Image(odd)).discover()
    assert hw == HwConfig(
        version=(1, 0, 0),
        source_rev=0x5562A8B,
        managers=5,
        s_id_width=4,
        data_bytes=64,
        addr_width=64,
        telemetry=False,
        counter_width=0,
        ar_queue_depth=4,
        aw_queue_depth=4,
        w_fifo_depth=16,
        r_buf_depth=0,
        max_rd_outstanding=255,
        max_wr_outstanding=3,
    )
    assert MemScheduler(Image()).discover().r_buf_depth == 32


@pytest.mark.req("FR-26")
def test_discover_refuses_other_hardware() -> None:
    wrong_id = Image()
    wrong_id.words[0] = 0x1234_5678
    with pytest.raises(DriverError, match="not a MemScheduler"):
        MemScheduler(wrong_id).discover()
    for version in ((0, 5, 0), (2, 0, 0)):
        with pytest.raises(DriverError, match="major version"):
            MemScheduler(Image(version=version)).discover()
    with pytest.raises(DriverError, match="discover"):
        MemScheduler(Image()).set_priority(0, 1)


@pytest.mark.req("FR-15")
def test_weights_and_priority() -> None:
    image = Image()
    ms = MemScheduler(image)
    ms.discover()
    assert ms.set_weights({1: 4, 2: 2, 3: 1}) == {1: 64, 2: 128, 3: 255}
    assert [image.get("mgr_stride", "stride", m) for m in range(4)] == [16, 64, 128, 255]
    ms.set_priority(0, 3)
    assert image.get("mgr_ctrl", "prio", 0) == 3
    assert image.get("mgr_ctrl", "enable", 0) == 1  # the other fields kept
    assert image.get("mgr_ctrl", "wgate_en", 0) == 1
    with pytest.raises(ValueError):
        ms.set_priority(0, 4)
    with pytest.raises(DriverError):
        ms.set_weights({4: 1})  # CFG-DEF has managers 0 to 3


@pytest.mark.req("FR-10")
def test_caps_replace_every_bucket() -> None:
    image = Image()
    ms = MemScheduler(image)
    ms.discover()
    ms.set_caps({(3, "wr"): 100e6}, 75e6, 64)
    assert image.get("mgr_ctrl", "wr_tb_en", 3) == 1
    plan = ms.set_caps(worked_example.CAPS, 75e6, worked_example.BURSTS)
    assert plan == helpers.buckets([600e6, 300e6, 150e6], 75e6, [64, 64, 256])
    assert image.get("reg_period", "period") == 25
    assert [(image.get("rd_tb_rate", "rate", 0), image.get("rd_tb_cap", "cap", 0))] == [(200, 264)]
    assert [(image.get("wr_tb_rate", "rate", 0), image.get("wr_tb_cap", "cap", 0))] == [(100, 164)]
    assert [(image.get("rd_tb_rate", "rate", 2), image.get("rd_tb_cap", "cap", 2))] == [(50, 306)]
    enabled = {
        (m, d) for m in range(4) for d in ("rd", "wr") if image.get("mgr_ctrl", f"{d}_tb_en", m)
    }
    assert enabled == {(0, "rd"), (0, "wr"), (2, "rd")}  # manager 3's earlier cap is gone
    with pytest.raises(ValueError):
        ms.set_caps({(0, "rw"): 1e6}, 75e6, 64)


@pytest.mark.req("FR-25")
def test_interval_metrics_of_the_guide() -> None:
    """The guide's illustrative numbers, read back through the driver."""
    image = Image()
    ms = MemScheduler(image)
    ms.discover()
    ms.start_interval()
    image.set_pair("cycles", 750_000)
    image.set_pair("w_hol_stall", 0)
    for name, value in (
        ("reqs", 5_800),
        ("bytes", 1_484_800),
        ("occ_acc", 243_600),
        ("queue_acc", 2_204_000),
        ("stall_budget", 600_000),
    ):
        image.set_pair(f"rd_{name}", value, 2)
    image.set_pair("rd_bytes", 1 << 40 | 7, 1)  # both halves of a pair are read
    interval = ms.end_interval()
    command = word("cmd", snapshot=1, clear=1)
    assert [w for w in image.writes if w[0] == regs.global_address("cmd")] == [(0x28, command)] * 2
    assert interval.bandwidth(2, "rd", 75e6) == pytest.approx(148.48e6)
    assert interval.latency(2, "rd") == 42
    assert interval.queueing_delay(2, "rd") == 380
    assert interval.stall_fraction(2, "rd", "budget") == pytest.approx(0.8)
    assert interval.counters(1, "rd").bytes == 1 << 40 | 7
    assert interval.latency(0, "wr") is None  # no requests
    lines = worked_example.report(interval, 75e6)
    assert any(line.startswith("manager 2 rd: 148.5 MB/s, latency 42.0") for line in lines)
    with pytest.raises(ValueError):
        interval.stall_fraction(2, "rd", "other")


def test_interval_needs_telemetry() -> None:
    ms = MemScheduler(Image({**DEFAULT, "telemetry": 0, "counter_width": 0}))
    ms.discover()
    with pytest.raises(DriverError, match="telemetry"):
        ms.end_interval()


def harness(image: Image) -> str:
    """A C program that runs the C example on `image` and prints the image
    it leaves, then the interval report."""
    words = ",".join(f"0x{w:08X}u" for w in image.words)
    return f"""
#define MSCH_EXAMPLE_NO_MAIN
#include "{C_EXAMPLE.as_posix()}"
static uint32_t image[{WINDOW_WORDS}] = {{{words}}};
int main(void)
{{
    int status = msch_configure(image);
    if (status != 0) {{ printf("status %d\\n", status); return 1; }}
    for (unsigned i = 0; i < {WINDOW_WORDS}; i++) printf("%08X\\n", image[i]);
    msch_end_interval(image, 4, 75e6);
    return 0;
}}
"""


@pytest.mark.req("FR-10", "FR-15")
@pytest.mark.skipif(shutil.which("cc") is None, reason="needs a C compiler")
def test_c_example_writes_what_the_driver_writes(tmp_path: Path) -> None:
    # The example as a program, with its main, compiles cleanly.
    subprocess.run(
        [
            "cc",
            "-std=gnu11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-I",
            str(ROOT / "sw" / "c"),
            "-o",
            str(tmp_path / "worked_example"),
            str(C_EXAMPLE),
        ],
        check=True,
    )
    # Run on a register image with counts in its snapshot.
    start = Image()
    start.set_pair("cycles", 750_000)
    for name, value in (
        ("reqs", 5_800),
        ("bytes", 1_484_800),
        ("occ_acc", 243_600),
        ("queue_acc", 2_204_000),
    ):
        start.set_pair(f"rd_{name}", value, 2)
    source = tmp_path / "harness.c"
    source.write_text(harness(start), encoding="utf-8")
    program = tmp_path / "harness"
    subprocess.run(
        [
            "cc",
            "-std=gnu11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-I",
            str(ROOT / "sw" / "c"),
            "-o",
            str(program),
            str(source),
        ],
        check=True,
    )
    output = subprocess.run(
        [str(program)], check=True, capture_output=True, text=True
    ).stdout.splitlines()
    c_words = [int(line, 16) for line in output[:WINDOW_WORDS]]

    python = Image()
    python.words = list(start.words)
    worked_example.configure(MemScheduler(python), 75e6)
    differ = [
        f"0x{4 * i:04X}: C 0x{c:08X}, Python 0x{p:08X}"
        for i, (c, p) in enumerate(zip(c_words, python.words, strict=True))
        if c != p
    ]
    assert not differ, differ
    assert output[WINDOW_WORDS:] == [
        "interval 750000 cycles",
        "manager 2 rd: 148.480 MB/s, latency 42.000 cycles, queueing 380.000 cycles",
    ]
