// Copyright (c) 2026 The MemScheduler authors
//
// tb_msch_regulator: msch_regulator for T-U-3, with its configuration
// structure and stall cause as plain vectors, and clock and reset owned by
// the bench (see tb_memscheduler.sv for why they are variables, not ports).
// Requirements: FR-9, FR-10, FR-18, FR-19, NFR-6

module tb_msch_regulator
  import msch_pkg::*;
#(
  parameter bit          WRITE           = 1'b0,
  parameter int unsigned MAX_OUTSTANDING = 3,
  parameter int unsigned R_BUF_DEPTH     = 4,
  parameter int unsigned BYTES_W         = 13,
  localparam int unsigned CNT_W = count_width(MAX_OUTSTANDING)
) (
  input  logic [7:0]             cfg_limit,
  input  logic                   cfg_tb_en,
  input  logic [15:0]            cfg_tb_rate,
  input  logic [23:0]            cfg_tb_cap,
  input  logic                   tick,
  input  logic                   head_valid,
  input  logic [BEATS_W-1:0]     head_beats,
  input  logic [BYTES_W-1:0]     head_bytes,
  input  logic                   gate_ok,
  input  logic                   can_commit,
  input  logic                   commit,
  input  logic                   done,
  input  logic                   deliver,
  input  logic                   deliver_beat,
  output logic                   eligible,
  output logic [CNT_W-1:0]       outstanding,
  output logic signed [TB_W-1:0] tb_level,
  output logic [2:0]             stall
);

  logic aclk    = 1'b0;
  logic aresetn = 1'b0;

  stall_e stall_cause, wait_cause;

  msch_regulator #(
    .WRITE(WRITE), .MAX_OUTSTANDING(MAX_OUTSTANDING), .R_BUF_DEPTH(R_BUF_DEPTH),
    .BYTES_W(BYTES_W)
  ) u_dut (
    .aclk, .aresetn,
    .cfg('{limit: cfg_limit, tb_en: cfg_tb_en, tb_rate: cfg_tb_rate, tb_cap: cfg_tb_cap}),
    .tick, .head_valid, .head_beats, .head_bytes, .gate_ok, .can_commit,
    .commit, .done, .deliver, .deliver_beat,
    .eligible, .outstanding, .tb_level, .stall(stall_cause), .wait_cause
  );

  assign stall = stall_cause;

endmodule
