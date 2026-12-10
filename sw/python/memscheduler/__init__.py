# Copyright (c) 2026 The MemScheduler authors
#
"""Software support for MemScheduler.

`regs` is the register map, generated from regs/memscheduler.rdl. `helpers`
turns weights and bandwidth caps into register values, following the
programming sequences of the register map. `driver` applies them,
and measures telemetry intervals, over any 32-bit register bus.
"""
