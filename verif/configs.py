# Copyright (c) 2026 The MemScheduler authors
#
# configs: the named parameter sets (CFG-DEF, CFG-MIN, CFG-NPOT, CFG-MAX).
# Tests (verif/tb/top.py) and synthesis (tools/synth.py) both take them
# from here. Pure Python.

from __future__ import annotations

# The interface defaults; a configuration overrides some of them.
DEFAULTS = {
    "NUM_MANAGERS": 4,
    "ADDR_WIDTH": 32,
    "DATA_WIDTH": 128,
    "S_ID_WIDTH": 4,
    "AR_QUEUE_DEPTH": 4,
    "AW_QUEUE_DEPTH": 4,
    "W_FIFO_DEPTH": 16,
    "R_BUF_DEPTH": 32,
    "MAX_RD_OUTSTANDING": 8,
    "MAX_WR_OUTSTANDING": 8,
    "TELEMETRY_EN": 1,
    "COUNTER_WIDTH": 48,
}

CFG_DEF: dict[str, int] = {}
CFG_MIN = {
    "NUM_MANAGERS": 2,
    "DATA_WIDTH": 32,
    "S_ID_WIDTH": 1,
    "AR_QUEUE_DEPTH": 2,
    "AW_QUEUE_DEPTH": 2,
    "W_FIFO_DEPTH": 2,
    "R_BUF_DEPTH": 0,
    "MAX_RD_OUTSTANDING": 1,
    "MAX_WR_OUTSTANDING": 1,
    "TELEMETRY_EN": 0,
}
CFG_NPOT = {"NUM_MANAGERS": 5, "S_ID_WIDTH": 3, "R_BUF_DEPTH": 8, "W_FIFO_DEPTH": 4}
CFG_MAX = {
    "NUM_MANAGERS": 16,
    "DATA_WIDTH": 512,
    "ADDR_WIDTH": 64,
    "S_ID_WIDTH": 8,
    "AR_QUEUE_DEPTH": 16,
    "AW_QUEUE_DEPTH": 16,
    "W_FIFO_DEPTH": 256,
    "R_BUF_DEPTH": 256,
    "MAX_RD_OUTSTANDING": 32,
    "MAX_WR_OUTSTANDING": 32,
    "COUNTER_WIDTH": 64,
}

CONFIGS = {"CFG-DEF": CFG_DEF, "CFG-MIN": CFG_MIN, "CFG-NPOT": CFG_NPOT, "CFG-MAX": CFG_MAX}
