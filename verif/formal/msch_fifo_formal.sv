// Copyright (c) 2026 The MemScheduler authors
//
// msch_fifo_formal: proof harness for F-FIFO. The solver drives every input
// and chooses, through `track`, one pushed entry to follow. The harness counts
// the entries ahead of it and checks that it leaves exactly when they have
// gone, with its data unchanged. Because the solver may pick any entry, this
// proves order, no loss and no duplication for all of them. The level and the
// flow-control outputs are checked against an independent count.
// Requirements: NFR-10

module msch_fifo_formal #(
  parameter int unsigned WIDTH = 4,
  parameter int unsigned DEPTH = 3
) (
  input logic             aclk,
  input logic             aresetn,
  input logic             push_valid,
  input logic [WIDTH-1:0] push_data,
  input logic             pop_ready,
  input logic             track
);

  localparam int unsigned IDX_W   = msch_pkg::idx_width(DEPTH);
  localparam int unsigned LEVEL_W = msch_pkg::count_width(DEPTH);

  logic               push_ready, pop_valid;
  logic [WIDTH-1:0]   pop_data;
  logic [LEVEL_W-1:0] level;

  msch_fifo #(.WIDTH(WIDTH), .DEPTH(DEPTH)) dut (
    .aclk, .aresetn,
    .push_valid, .push_ready, .push_data,
    .pop_valid,  .pop_ready,  .pop_data,
    .level
  );

  logic push, pop;
  assign push = push_valid && push_ready;
  assign pop  = pop_valid && pop_ready;

  // The proof starts in reset.
  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;

  // Independent count of the entries held.
  int unsigned count_q;
  always_ff @(posedge aclk) begin
    if (!aresetn) count_q <= 0;
    else          count_q <= count_q + 32'(push) - 32'(pop);
  end

  // The tracked entry: its data and the number of entries ahead of it.
  logic             tracking_q;
  logic [WIDTH-1:0] track_data_q;
  int unsigned      ahead_q;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      tracking_q <= 1'b0;
    end else if (!tracking_q && push && track) begin
      tracking_q   <= 1'b1;
      track_data_q <= push_data;
      ahead_q      <= count_q - 32'(pop);
    end else if (tracking_q && pop) begin
      if (ahead_q == 0) tracking_q <= 1'b0;
      else              ahead_q    <= ahead_q - 1;
    end
  end

  // Where the tracked entry must be stored, for the induction step.
  logic [IDX_W-1:0] track_idx;
  assign track_idx = IDX_W'((32'(dut.rd_idx_q) + ahead_q) % DEPTH);

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      // Level and flow control against the independent count.
      a_level:      assert (32'(level) == count_q);
      a_pop_valid:  assert (pop_valid == (count_q != 0));
      a_push_ready: assert (push_ready == (count_q != DEPTH));
      // The tracked entry is held, unchanged, behind exactly ahead_q entries,
      // and leaves with its own data when they have gone.
      if (tracking_q) begin
        a_track_held:   assert (ahead_q < count_q);
        a_track_stored: assert (dut.mem_q[track_idx] == track_data_q);
        if (ahead_q == 0) begin
          a_track_order: assert (pop_valid && pop_data == track_data_q);
        end
      end
    end
  end

  // Reachability: the FIFO fills and the tracked entry leaves.
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_full:        cover (count_q == DEPTH);
      c_track_leave: cover (tracking_q && ahead_q == 0 && pop);
    end
  end

endmodule
