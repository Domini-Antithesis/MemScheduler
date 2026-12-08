// Copyright (c) 2026 The MemScheduler authors
//
// RTL compile order, used by every flow. Paths are relative to this file:
// pass it with -F (Verilator, slang).
pkg/msch_pkg.sv
csr/generated/msch_regs_pkg.sv
common/msch_fifo.sv
core/msch_ingress.sv
core/msch_wdata_buf.sv
core/msch_regulator.sv
core/msch_arbiter.sv
core/msch_pass_inc.sv
core/msch_telemetry.sv
core/msch_issue.sv
core/msch_wmux.sv
core/msch_rresp.sv
core/msch_bresp.sv
core/msch_core.sv
csr/generated/msch_regs.sv
csr/msch_csr.sv
top/memscheduler.sv
