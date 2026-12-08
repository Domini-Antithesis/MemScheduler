// Copyright (c) 2026 The MemScheduler authors
//
// tb_msch_arbiter: msch_arbiter for T-U-2, with its per-manager inputs as
// flat vectors, its pass and virtual-time registers brought out for the
// state comparison, and clock and reset owned by the bench (see
// tb_memscheduler.sv for why they are variables, not ports).
// Requirements: FR-14, FR-15, FR-16, NFR-5

module tb_msch_arbiter #(
  parameter int unsigned N      = 4,
  parameter int unsigned PASS_W = 21,
  localparam int unsigned INC_W = PASS_W - 1
) (
  input  logic [N-1:0]        eligible,
  input  logic [2*N-1:0]      level,
  input  logic [N*INC_W-1:0]  inc,
  input  logic                can_commit,
  output logic [N-1:0]        grant,
  output logic [N*PASS_W-1:0] pass_q,
  output logic [4*PASS_W-1:0] vtime_q
);

  logic aclk    = 1'b0;
  logic aresetn = 1'b0;

  logic [N-1:0][1:0]       level_a;
  logic [N-1:0][INC_W-1:0] inc_a;

  assign level_a = level;
  assign inc_a   = inc;

  msch_arbiter #(.N(N), .PASS_W(PASS_W)) u_dut (
    .aclk, .aresetn, .eligible, .level(level_a), .inc(inc_a), .can_commit, .grant
  );

  assign pass_q  = u_dut.p_q;
  assign vtime_q = u_dut.v_q;

endmodule
