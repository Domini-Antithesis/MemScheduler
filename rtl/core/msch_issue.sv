// Copyright (c) 2026 The MemScheduler authors
//
// msch_issue: the issue register of one direction. A grant commits the
// winner's head descriptor into a two-entry buffer, which drives the
// downstream address channel. can_commit comes from the buffer's level
// register, so downstream AxREADY never reaches the arbiter combinationally.
// The buffer also records the winner's index, from which msch_core forms the
// downstream ID {manager, ID}.
// Requirements: FR-2, FR-3, NFR-1, NFR-2, NFR-10

module msch_issue #(
  parameter int unsigned N      = 4,
  parameter int unsigned DESC_W = 64,
  localparam int unsigned IDX_W = msch_pkg::idx_width(N)
) (
  input  logic                       aclk,
  input  logic                       aresetn,

  input  logic [N-1:0]               grant,       // one-hot or zero, already qualified by can_commit
  input  logic [N-1:0][DESC_W-1:0]   heads,       // every manager's head descriptor
  output logic                       can_commit,

  output logic                       down_valid,
  input  logic                       down_ready,
  output logic [IDX_W-1:0]           down_mgr,
  output logic [DESC_W-1:0]          down_desc
);

  localparam int unsigned ISSUE_DEPTH = 2;   // a winner can commit while the previous one waits

  logic [IDX_W-1:0]  winner;
  logic [DESC_W-1:0] winner_desc;
  logic              commit;

  always_comb begin
    winner      = '0;
    winner_desc = '0;
    for (int unsigned i = 0; i < N; i++) begin
      if (grant[i]) begin
        winner      = IDX_W'(i);
        winner_desc = heads[i];
      end
    end
  end

  assign commit = |grant;

  // The level output is not needed: can_commit is the FIFO's push_ready.
  /* verilator lint_off PINCONNECTEMPTY */
  msch_fifo #(.WIDTH(IDX_W + DESC_W), .DEPTH(ISSUE_DEPTH)) u_buffer (
    .aclk, .aresetn,
    .push_valid(commit),     .push_ready(can_commit), .push_data({winner, winner_desc}),
    .pop_valid(down_valid),  .pop_ready(down_ready),  .pop_data({down_mgr, down_desc}),
    .level()
  );
  /* verilator lint_on PINCONNECTEMPTY */

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      // A commit is final: it is never refused.
      a_issue_commit_accepted: assert (!commit || can_commit);
      a_issue_grant_onehot:    assert ($onehot0(grant));
    end
  end
`endif

endmodule
