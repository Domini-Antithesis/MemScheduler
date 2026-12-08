// Copyright (c) 2026 The MemScheduler authors
//
// msch_wdata_buf_formal: proof harness for the write-data part of F-REG. The
// solver drives every input. The assumptions are the buffer's contract with
// the core: an AW is accepted only into a queue with room, and commits only
// once accepted, only when gating allows it, and only while the writes owed
// data fit the outstanding limit; the W mux pops only beats of committed AWs.
// With its own counts of beats queued (accepted, not committed) and owed
// (committed, not popped), the harness proves:
//   - U equals the buffered beats less the beats owed, so U ≤ level and
//     U ≥ −256 × MAX_WR_OUTSTANDING;
//   - A equals the queued beats less U, so −DEPTH ≤ A ≤ 256 ×
//     (AW_QUEUE_DEPTH + MAX_WR_OUTSTANDING);
//   - with gating on, a commit finds min(beats, DEPTH) beats waiting for it
//     (FR-12);
//   - with admission off, a beat is taken only for an accepted AW that is
//     owed it, and `data_ahead` says exactly that beats wait for their AW
//     (FR-11).
// Requirements: FR-5, FR-11, FR-12

module msch_wdata_buf_formal
  import msch_pkg::*;
#(
  parameter int unsigned DEPTH              = 3,
  parameter int unsigned DATA_WIDTH         = 8,
  parameter int unsigned MAX_WR_OUTSTANDING = 2,
  parameter int unsigned AW_QUEUE_DEPTH     = 2,
  localparam int unsigned STRB_W  = DATA_WIDTH / 8,
  localparam int unsigned LEVEL_W = count_width(DEPTH)
) (
  input logic                  aclk,
  input logic                  aresetn,
  input logic                  up_wvalid,
  input logic [DATA_WIDTH-1:0] up_wdata,
  input logic [STRB_W-1:0]     up_wstrb,
  input logic                  up_wlast,
  input logic                  pop,
  input logic                  admit,
  input logic                  aw_accept,
  input logic [BEATS_W-1:0]    aw_accept_beats,
  input logic                  gate_en,
  input logic [BEATS_W-1:0]    aw_beats,
  input logic                  aw_commit
);

  localparam int unsigned OWED_MAX  = 256 * MAX_WR_OUTSTANDING;
  localparam int unsigned QUEUE_MAX = 256 * AW_QUEUE_DEPTH;

  logic                  up_wready, head_valid, head_last, data_ahead, gate_ok;
  logic [DATA_WIDTH-1:0] head_data;
  logic [STRB_W-1:0]     head_strb;
  logic [LEVEL_W-1:0]    level;

  msch_wdata_buf #(
    .DEPTH(DEPTH), .DATA_WIDTH(DATA_WIDTH), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING),
    .AW_QUEUE_DEPTH(AW_QUEUE_DEPTH)
  ) dut (
    .aclk, .aresetn,
    .up_wvalid, .up_wready, .up_wdata, .up_wstrb, .up_wlast,
    .head_valid, .head_data, .head_strb, .head_last, .pop, .level,
    .admit, .aw_accept, .aw_accept_beats, .data_ahead,
    .gate_en, .aw_beats, .aw_commit, .gate_ok
  );

  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;

  int unsigned queued_q;  // beats of AWs accepted, not committed
  int unsigned owed_q;    // beats of committed AWs not yet popped
  logic        beat;

  assign beat = up_wvalid && up_wready;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      queued_q <= 0;
      owed_q   <= 0;
    end else begin
      queued_q <= queued_q + (aw_accept ? 32'(aw_accept_beats) : 0)
                           - (aw_commit ? 32'(aw_beats) : 0);
      owed_q   <= owed_q + (aw_commit ? 32'(aw_beats) : 0) - 32'(pop);
    end
  end

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      m_beats:  assume (aw_beats >= 1 && 32'(aw_beats) <= 256
                        && aw_accept_beats >= 1 && 32'(aw_accept_beats) <= 256);
      m_accept: assume (!aw_accept || queued_q + 32'(aw_accept_beats) <= QUEUE_MAX);
      m_commit: assume (!aw_commit || (gate_ok && 32'(aw_beats) <= queued_q
                                       && owed_q + 32'(aw_beats) <= OWED_MAX));
      m_pop:    assume (!pop || (head_valid && owed_q != 0));
    end
  end

  logic signed [31:0] u, a, needed;
  assign u      = 32'(dut.u_q);
  assign a      = 32'(dut.a_q);
  assign needed = (32'(aw_beats) < DEPTH) ? 32'(aw_beats) : 32'(DEPTH);

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_u_exact:   assert (u == $signed(32'(level)) - $signed(owed_q));
      a_a_exact:   assert (a == $signed(queued_q) - u);
      a_gate:      assert (!(aw_commit && gate_en) || u >= needed);
      a_closed:    assert (admit || !beat || a > 0);
      a_ahead:     assert (data_ahead == (a < 0));
      a_queued:    assert (queued_q <= QUEUE_MAX && owed_q <= OWED_MAX);
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_ahead_closed: cover (data_ahead && !admit && aw_accept);
      c_owed_closed:  cover (!admit && beat && a > 0);
      c_gated:        cover (gate_en && !gate_ok && u > 0);
      c_full_gate:    cover (gate_en && aw_commit && 32'(aw_beats) > DEPTH);
      c_u_negative:   cover (u < 0 && beat);
    end
  end

endmodule
