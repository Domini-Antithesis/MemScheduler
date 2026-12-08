// Copyright (c) 2026 The MemScheduler authors
//
// tb_msch_fifo: test bench for msch_fifo (T-U-1). It passes every port
// through under the same name, except the clock and reset, which it owns.
// Requirements: NFR-10

module tb_msch_fifo #(
  parameter int unsigned WIDTH = 8,
  parameter int unsigned DEPTH = 4,
  localparam int unsigned LEVEL_W = msch_pkg::count_width(DEPTH)
) (
  input  logic               push_valid,
  output logic               push_ready,
  input  logic [WIDTH-1:0]   push_data,
  output logic               pop_valid,
  input  logic               pop_ready,
  output logic [WIDTH-1:0]   pop_data,
  output logic [LEVEL_W-1:0] level
);

  // Clock and reset start at 0, as in tb_memscheduler, which says why.
  logic aclk    = 1'b0;
  logic aresetn = 1'b0;

  msch_fifo #(.WIDTH(WIDTH), .DEPTH(DEPTH)) u_dut (
    .aclk, .aresetn,
    .push_valid, .push_ready, .push_data,
    .pop_valid, .pop_ready, .pop_data,
    .level
  );

endmodule
