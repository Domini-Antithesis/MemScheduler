// Copyright (c) 2026 The MemScheduler authors
//
// msch_wdata_buf: one manager's write-data FIFO and its unclaimed-beat
// counter U, which decides write-data gating. Beats may arrive before their
// address. While admission is off only work already begun may finish: WREADY
// stays high for beats that accepted AWs are still owed, and `data_ahead`
// lets the AW whose beats are already buffered in. Otherwise data ahead of an
// AW that is never accepted would keep the manager from becoming idle.
// Requirements: FR-5, FR-11, FR-12, NFR-10

module msch_wdata_buf
  import msch_pkg::*;
#(
  parameter int unsigned DEPTH              = 16,
  parameter int unsigned DATA_WIDTH         = 128,
  parameter int unsigned MAX_WR_OUTSTANDING = 8,
  parameter int unsigned AW_QUEUE_DEPTH     = 4,
  localparam int unsigned STRB_W  = DATA_WIDTH / 8,
  localparam int unsigned LEVEL_W = count_width(DEPTH)
) (
  input  logic                  aclk,
  input  logic                  aresetn,

  input  logic                  up_wvalid,
  output logic                  up_wready,
  input  logic [DATA_WIDTH-1:0] up_wdata,
  input  logic [STRB_W-1:0]     up_wstrb,
  input  logic                  up_wlast,

  output logic                  head_valid,
  output logic [DATA_WIDTH-1:0] head_data,
  output logic [STRB_W-1:0]     head_strb,
  output logic                  head_last,   // the manager's own WLAST, only compared
  input  logic                  pop,
  output logic [LEVEL_W-1:0]    level,

  // Admission (FR-11): the manager's admission enable, and its upstream AW
  // handshakes with their beats.
  input  logic                  admit,
  input  logic                  aw_accept,
  input  logic [BEATS_W-1:0]    aw_accept_beats,
  output logic                  data_ahead,  // beats are buffered ahead of their AW

  // Write-data gating, for the manager's head AW.
  input  logic                  gate_en,
  input  logic [BEATS_W-1:0]    aw_beats,    // beats of the head AW
  input  logic                  aw_commit,   // the head AW commits
  output logic                  gate_ok
);

  // A' = A + (AW accepted ? beats : 0) − (W handshake). A > 0 counts
  // beats that accepted AWs are still owed; A < 0 counts beats buffered ahead
  // of their AW. Accepted AWs without all their data are queued or committed
  // and outstanding, so A ≤ 256 × (AW_QUEUE_DEPTH + MAX_WR_OUTSTANDING); beats
  // ahead of their AW cannot leave the FIFO, so A ≥ −DEPTH.
  localparam int unsigned A_MAX = 256 * (AW_QUEUE_DEPTH + MAX_WR_OUTSTANDING);
  localparam int unsigned A_W   = $clog2(A_MAX + 1) + 2;

  logic signed [A_W-1:0] a_q;
  logic                  w_open, fifo_ready;

  // Both terms are registers, so WREADY never depends on WVALID (NFR-10).
  assign w_open     = admit || (a_q > 0);
  assign up_wready  = fifo_ready && w_open;
  assign data_ahead = a_q < 0;

  msch_fifo #(.WIDTH(DATA_WIDTH + STRB_W + 1), .DEPTH(DEPTH)) u_fifo (
    .aclk, .aresetn,
    .push_valid(up_wvalid && w_open), .push_ready(fifo_ready),
    .push_data({up_wdata, up_wstrb, up_wlast}),
    .pop_valid(head_valid), .pop_ready(pop), .pop_data({head_data, head_strb, head_last}),
    .level
  );

  // U' = U + (W handshake) − (AW commit ? beats : 0). U > 0 counts
  // buffered beats that no committed AW claims yet; U < 0 counts beats that
  // committed AWs are still owed. A manager's beats follow the order of its
  // AWs, so the oldest unclaimed beats are the head AW's.
  localparam int unsigned U_W = $clog2(256 * MAX_WR_OUTSTANDING) + 2;

  logic signed [U_W-1:0] u_q, u_kept, u_claimed;
  logic                  up_beat;

  assign up_beat = up_wvalid && up_wready;

  // Both outcomes are computed ahead of the commit, which comes late in the
  // cycle (through the arbiter) and only selects between them.
  assign u_kept    = u_q + $signed(U_W'(up_beat));
  assign u_claimed = u_kept - $signed(U_W'(aw_beats));

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      u_q <= '0;
      a_q <= '0;
    end else begin
      u_q <= aw_commit ? u_claimed : u_kept;
      if (up_beat || aw_accept) begin
        a_q <= a_q - $signed(A_W'(up_beat))
             + (aw_accept ? $signed(A_W'(aw_accept_beats)) : A_W'(0));
      end
    end
  end

  // gate_ok = !WGATE_EN || U ≥ min(beats, DEPTH): the head AW's data is all
  // here, or enough of it to fill the FIFO. Written as U ≥ DEPTH or
  // U ≥ beats, so only one comparison follows the read of the head.
  assign gate_ok = !gate_en || (u_q >= $signed(U_W'(DEPTH))) || (u_q >= $signed(U_W'(aw_beats)));

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_wdata_pop_head: assert (!pop || head_valid);
      // Unclaimed beats are buffered beats.
      a_wdata_u_level:  assert (u_q <= $signed(U_W'(level)));
      a_wdata_u_floor:  assert (32'(u_q) >= -int'(256 * MAX_WR_OUTSTANDING));
      a_wdata_a_range:  assert (32'(a_q) >= -int'(DEPTH) && 32'(a_q) <= int'(A_MAX));
    end
  end
`endif

endmodule
