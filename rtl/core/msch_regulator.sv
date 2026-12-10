// Copyright (c) 2026 The MemScheduler authors
//
// msch_regulator: eligibility and stall cause of one manager's head request
// in one direction. State: the outstanding count O, the response space (B
// slots K for writes, R credits C with the oversized flag X for buffered
// reads) and the token bucket T. Write-data gating is computed by the write
// data buffer and arrives as gate_ok.
// Requirements: FR-9, FR-10, FR-12, FR-18, FR-19, FR-23, NFR-6

module msch_regulator
  import msch_pkg::*;
#(
  parameter bit          WRITE           = 1'b0,
  parameter int unsigned MAX_OUTSTANDING = 8,
  parameter int unsigned R_BUF_DEPTH     = 32,   // reads only; 0 = cut-through, no credits
  parameter int unsigned BYTES_W         = 13,   // width of a request's size in bytes
  localparam int unsigned CNT_W = count_width(MAX_OUTSTANDING)
) (
  input  logic                   aclk,
  input  logic                   aresetn,

  input  reg_cfg_t               cfg,
  input  logic                   tick,          // token-bucket refill

  input  logic                   head_valid,
  input  logic [BEATS_W-1:0]     head_beats,
  input  logic [BYTES_W-1:0]     head_bytes,
  input  logic                   gate_ok,       // write-data gating; writes only
  input  logic                   can_commit,    // the issue register can accept

  input  logic                   commit,        // the head enters the issue register
  input  logic                   done,          // a downstream completion
  input  logic                   deliver,       // an upstream completion: RLAST or B accepted
  input  logic                   deliver_beat,  // an upstream R beat accepted; reads only

  output logic                   eligible,
  output logic [CNT_W-1:0]       outstanding,
  output logic signed [TB_W-1:0] tb_level,
  output stall_e                 stall,
  // The cause the head would wait for if it did not commit this cycle: the
  // stall cause without the commit, for telemetry, which applies the commit
  // after its input register and so keeps it off the selection path.
  output stall_e                 wait_cause
);

  localparam logic [CNT_W-1:0] MAX = CNT_W'(MAX_OUTSTANDING);

  logic ok_out, ok_slot, ok_tb, ok_gate;

  // -------------------------------------------------------------------------
  // Outstanding count: O' = O + commit − done; ok_out = O < min(LIMIT, MAX)

  logic [CNT_W-1:0] o_q;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      o_q <= '0;
    end else if (commit != done) begin
      o_q <= commit ? o_q + 1'b1 : o_q - 1'b1;
    end
  end

  // Comparing with LIMIT and MAX separately is the comparison with their minimum.
  assign ok_out = (9'(o_q) < 9'(cfg.limit)) && (o_q < MAX);

  // -------------------------------------------------------------------------
  // Response space

  if (WRITE) begin : gen_b_slots
    // K' = K − commit + deliver, reset to B_BUF_DEPTH = MAX. The B buffer holds
    // at most MAX − K responses, so it never overflows.
    logic [CNT_W-1:0] k_q;

    always_ff @(posedge aclk) begin
      if (!aresetn) begin
        k_q <= MAX;
      end else if (commit != deliver) begin
        k_q <= commit ? k_q - 1'b1 : k_q + 1'b1;
      end
    end

    assign ok_slot = (k_q != '0);

    // B slots need no burst length, and writes have no R beats.
    logic unused_write;
    assign unused_write = deliver_beat ^ (^head_beats);

`ifdef MSCH_ASSERTIONS
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        a_reg_k_range:   assert (32'(k_q) <= MAX_OUTSTANDING);
        // A delivered B belongs to an earlier commit, which took a slot.
        a_reg_k_deliver: assert (!deliver || k_q != MAX);
      end
    end
`endif
  end else if (R_BUF_DEPTH > 0) begin : gen_r_credits
    // C counts free, unreserved beats of the manager's read-data buffer. A
    // normal burst (beats ≤ D) reserves its beats at commit and each beat
    // delivered upstream returns one. An oversized burst (beats > D) needs
    // the whole buffer, empty and unreserved, and sets X; it then streams
    // under flow control, and its delivered RLAST restores C = D.
    localparam int unsigned D   = R_BUF_DEPTH;
    localparam int unsigned C_W = count_width(D);
    localparam logic [C_W-1:0] FULL = C_W'(D);

    logic [C_W-1:0] c_q, c_kept, c_reserved;
    logic           x_q;
    logic           normal;

    // A normal burst needs C ≥ beats; an oversized one needs C = D. As C ≤ D,
    // both are (C = D or C ≥ beats), one comparison after the head is read.
    assign normal  = (32'(head_beats) <= D);
    assign ok_slot = !x_q && ((c_q == FULL) || (32'(c_q) >= 32'(head_beats)));

    // As for the token bucket: the commit only selects a precomputed value.
    assign c_kept     = c_q + C_W'(deliver_beat);
    assign c_reserved = c_kept - C_W'(head_beats);

    always_ff @(posedge aclk) begin
      if (!aresetn) begin
        c_q <= FULL;
        x_q <= 1'b0;
      end else if (commit && !normal) begin
        c_q <= '0;
        x_q <= 1'b1;
      end else if (x_q) begin
        // Beats of the oversized burst return nothing until its RLAST.
        if (deliver) begin
          c_q <= FULL;
          x_q <= 1'b0;
        end
      end else begin
        c_q <= commit ? c_reserved : c_kept;
      end
    end

`ifdef MSCH_ASSERTIONS
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        a_reg_c_range:   assert (32'(c_q) <= D);
        a_reg_x_empty:   assert (!x_q || c_q == '0);
        // A beat delivered outside an oversized burst was reserved.
        a_reg_c_deliver: assert (x_q || !deliver_beat || c_q != FULL);
      end
    end
`endif
  end else begin : gen_r_cut_through
    // No buffer, so nothing to reserve: the manager's own RREADY paces the
    // shared skid stage.
    logic unused_cut_through;
    assign unused_cut_through = deliver ^ deliver_beat ^ (^head_beats);
    assign ok_slot = 1'b1;
  end

  // -------------------------------------------------------------------------
  // Token bucket, charged in bytes:
  //   T' = TB_EN ? min(T + tick·RATE, CAP) − commit·bytes : CAP
  // A commit needs T > 0 and charges at most BYTES_MAX, so T ≥ −BYTES_MAX;
  // and T ≤ CAP < 2^24. Every value below therefore fits TB_W = 26 signed
  // bits: T + RATE < 2^24 + 2^16, CAP − RATE > −2^16, and min(·, CAP) − bytes
  // ≥ −BYTES_MAX.
  //
  // Arranged for timing (NFR-7). Every value starts from registers: T, the
  // configuration, the tick and the head's size in bytes, which the queue
  // stores with the request. The clamp test is the comparison of the refilled
  // level with CAP, and the charged level is formed for both of its outcomes,
  // so the test only selects; so does the commit, which arrives last (through
  // the arbiter). With the ranges above nothing overflows, so
  //   T + rate < CAP       is  T < CAP − rate,
  //   T + rate − bytes > 0 is  T + rate > bytes,
  //   CAP − bytes > 0      is  CAP > bytes.
  // t_pos_q = (T > 0) is kept beside T, from the same candidates, so no wide
  // test follows the commit or precedes the eligibility.
  logic signed [TB_W-1:0] t_q, t_cap, t_rate, t_bytes, t_kept, t_charged;
  (* keep *) logic signed [TB_W-1:0] t_refilled;
  logic                   t_below_cap, t_pos_q, t_pos_kept, t_pos_charged;

  function automatic logic positive(input logic signed [TB_W-1:0] t);
    return !t[TB_W-1] && (t != '0);
  endfunction

  assign t_cap       = $signed({{(TB_W - 24){1'b0}}, cfg.tb_cap});
  assign t_rate      = $signed({{(TB_W - 16){1'b0}}, tick ? cfg.tb_rate : 16'd0});
  assign t_bytes     = $signed({{(TB_W - BYTES_W){1'b0}}, head_bytes});
  assign t_refilled  = t_q + t_rate;
  assign t_below_cap = (t_refilled < t_cap);
  assign t_kept      = t_below_cap ? t_refilled : t_cap;
  assign t_charged   = t_below_cap ? t_refilled - t_bytes : t_cap - t_bytes;
  assign t_pos_kept    = t_below_cap ? positive(t_refilled) : positive(t_cap);
  assign t_pos_charged = t_below_cap ? (t_refilled > t_bytes) : (t_cap > t_bytes);

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      t_q     <= '0;
      t_pos_q <= 1'b0;
    end else if (!cfg.tb_en) begin
      t_q     <= t_cap;
      t_pos_q <= positive(t_cap);
    end else begin
      t_q     <= commit ? t_charged : t_kept;
      t_pos_q <= commit ? t_pos_charged : t_pos_kept;
    end
  end

  assign ok_tb = !cfg.tb_en || t_pos_q;

  // -------------------------------------------------------------------------
  // Eligibility and stall cause

  assign ok_gate  = !WRITE || gate_ok;
  assign eligible = head_valid && ok_out && ok_slot && ok_tb && ok_gate;

  always_comb begin
    if (!head_valid)              wait_cause = STALL_NONE;
    else if (!can_commit)         wait_cause = STALL_DOWN;
    else if (!ok_out || !ok_slot) wait_cause = STALL_LIMIT;
    else if (!ok_tb)              wait_cause = STALL_BUDGET;
    else if (!ok_gate)            wait_cause = STALL_WDATA;
    else                          wait_cause = STALL_ARB;
  end
  assign stall = commit ? STALL_NONE : wait_cause;

  assign outstanding = o_q;
  assign tb_level    = t_q;

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_reg_o_range:     assert (32'(o_q) <= MAX_OUTSTANDING);
      a_reg_commit_elig: assert (!commit || eligible);
      a_reg_done_owed:   assert (!done || o_q != '0);
      a_reg_t_floor:     assert (32'(t_q) >= -(32'sd1 <<< (BYTES_W - 1)));
      a_reg_t_pos:       assert (t_pos_q == positive(t_q));
    end
  end
`endif

endmodule
