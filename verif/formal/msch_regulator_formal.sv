// Copyright (c) 2026 The MemScheduler authors
//
// msch_regulator_formal: proof harness for F-REG. The solver drives every
// input. The assumptions are the regulator's contract with the rest of the
// core: the arbiter commits only an eligible head that the issue stage can
// take; a completion (done) belongs to a committed transaction; an upstream
// delivery belongs to a completed write (B) or to a committed read beat (R),
// and the oversized burst's RLAST comes on its last beat. The harness keeps
// its own count of each quantity and proves:
//   - O equals the transactions committed and not done; at commit O is below
//     both the cap and MAX, so O ≤ MAX (FR-9);
//   - K equals MAX less the writes committed and not yet delivered upstream;
//   - C equals D less the beats of normal bursts committed and not yet
//     delivered, so 0 ≤ C ≤ D; X marks exactly the oversized burst in
//     progress, which is then the manager's only read beat owed (FR-19);
//   - T ≤ 2^24 − 1 and T ≥ −BYTES_MAX for any configuration; a commit needs
//     T > 0 when the bucket is on;
//   - the stall cause agrees with eligibility.
// With WINDOW = 1 the configuration is constant, the bucket on and CAP ≥ 1,
// and the solver may open a window at any cycle. Then T ≤ CAP, T ≥ 1 −
// BYTES_MAX, and over the window S + T ≤ T0 + R, where S is the bytes
// committed, R the refill offered (RATE per tick) and T0 the level when the
// window opened. Together: S ≤ CAP + BYTES_MAX − 1 + R, the bound of NFR-6,
// for every window of any length (while S − R > −2^38).
// Requirements: FR-9, FR-10, FR-18, FR-19, NFR-6

module msch_regulator_formal
  import msch_pkg::*;
#(
  parameter bit          WRITE           = 1'b0,
  parameter int unsigned MAX_OUTSTANDING = 2,
  parameter int unsigned R_BUF_DEPTH     = 3,
  parameter int unsigned BYTES_W         = 4,
  parameter bit          WINDOW          = 1'b0,
  localparam int unsigned CNT_W     = count_width(MAX_OUTSTANDING),
  localparam int unsigned BYTES_MAX = 1 << (BYTES_W - 1)
) (
  input logic               aclk,
  input logic               aresetn,
  input logic [7:0]         cfg_limit,
  input logic               cfg_tb_en,
  input logic [15:0]        cfg_tb_rate,
  input logic [23:0]        cfg_tb_cap,
  input logic               tick,
  input logic               head_valid,
  input logic [BEATS_W-1:0] head_beats,
  input logic [BYTES_W-1:0] head_bytes,
  input logic               gate_ok,
  input logic               can_commit,
  input logic               commit,
  input logic               done,
  input logic               deliver,
  input logic               deliver_beat,
  input logic               win_start
);

  localparam int unsigned D = R_BUF_DEPTH;
  localparam bit CREDITS = !WRITE && (D > 0);

  reg_cfg_t               cfg;
  logic                   eligible;
  logic [CNT_W-1:0]       outstanding;
  logic signed [TB_W-1:0] tb_level;
  stall_e                 stall, wait_cause;

  assign cfg = '{limit: cfg_limit, tb_en: cfg_tb_en, tb_rate: cfg_tb_rate, tb_cap: cfg_tb_cap};

  msch_regulator #(
    .WRITE(WRITE), .MAX_OUTSTANDING(MAX_OUTSTANDING), .R_BUF_DEPTH(R_BUF_DEPTH), .BYTES_W(BYTES_W)
  ) dut (
    .aclk, .aresetn, .cfg, .tick, .head_valid, .head_beats, .head_bytes, .gate_ok, .can_commit,
    .commit, .done, .deliver, .deliver_beat, .eligible, .outstanding, .tb_level, .stall,
    .wait_cause
  );

  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;

  // ----- The harness's own counts

  int unsigned owed_q;     // committed, not done
  int unsigned waiting_q;  // writes: done, not delivered upstream
  int unsigned beats_q;    // reads: normal-burst beats committed, not delivered
  logic        ov_q;       // reads: an oversized burst is in progress
  int unsigned ov_left_q;  // its beats not yet delivered

  logic normal;
  assign normal = 32'(head_beats) <= D;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      owed_q    <= 0;
      waiting_q <= 0;
      beats_q   <= 0;
      ov_q      <= 1'b0;
      ov_left_q <= 0;
    end else begin
      owed_q    <= owed_q + 32'(commit) - 32'(done);
      waiting_q <= waiting_q + 32'(WRITE && done) - 32'(WRITE && deliver);
      if (CREDITS) begin
        if (commit && !normal) begin
          ov_q      <= 1'b1;
          ov_left_q <= 32'(head_beats);
        end else if (ov_q && deliver_beat) begin
          ov_left_q <= ov_left_q - 1;
          if (ov_left_q == 1) ov_q <= 1'b0;
        end
        beats_q <= beats_q + ((commit && normal) ? 32'(head_beats) : 0)
                           - ((deliver_beat && !ov_q) ? 1 : 0);
      end
    end
  end

  // ----- Contract

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      m_commit:     assume (!commit || (eligible && can_commit));
      m_beats:      assume (head_beats >= 1 && 32'(head_beats) <= 256);
      m_bytes:      assume (head_bytes >= 1 && 32'(head_bytes) <= BYTES_MAX);
      m_done:       assume (!done || owed_q != 0);
      if (WRITE) begin
        m_b_deliver: assume (!deliver || waiting_q != 0);
      end else begin
        m_r_last:    assume (!deliver || deliver_beat);  // RLAST is a beat
        if (CREDITS) begin
          m_r_beat:  assume (!deliver_beat || ov_q || beats_q != 0);
          m_r_ov:    assume (!ov_q || deliver == (deliver_beat && ov_left_q == 1));
        end
      end
    end
  end

  // ----- Properties

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      // The harness's counts stay in range (this makes them inductive).
      a_owed_range: assert (owed_q <= MAX_OUTSTANDING);
      a_o_exact:    assert (32'(outstanding) == owed_q);
      a_o_commit:   assert (!commit || (32'(outstanding) < 32'(cfg_limit)
                                        && 32'(outstanding) < MAX_OUTSTANDING));
      a_t_high:     assert (tb_level <= $signed(TB_W'((1 << 24) - 1)));
      a_t_low:      assert (32'(tb_level) >= -int'(BYTES_MAX));
      a_t_commit:   assert (!commit || !cfg_tb_en || tb_level > 0);

      // One cause while the head waits, none otherwise.
      a_stall_none: assert ((stall == STALL_NONE) == (!head_valid || commit));
      a_stall_down: assert (stall != STALL_DOWN || !can_commit);
      a_stall_arb:  assert (stall != STALL_ARB || (eligible && can_commit));
      a_stall_own:  assert (!(stall inside {STALL_LIMIT, STALL_BUDGET, STALL_WDATA}) || !eligible);
      a_stall_ready: assert (!(head_valid && !commit && eligible && can_commit)
                             || stall == STALL_ARB);
      // Telemetry counts wait_cause unless the head commits: a
      // committing head would otherwise have waited for arbitration only.
      a_wait_cause: assert (stall == (commit ? STALL_NONE : wait_cause));
      a_wait_commit: assert (!commit || wait_cause == STALL_ARB);
    end
  end

  if (WRITE) begin : gen_write
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        a_wait_range: assert (waiting_q <= MAX_OUTSTANDING - owed_q);
        a_k_exact:    assert (32'(dut.gen_b_slots.k_q) == MAX_OUTSTANDING - owed_q - waiting_q);
      end
    end
  end else if (CREDITS) begin : gen_credits
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        a_beats_range: assert (beats_q <= D);
        a_x_exact:  assert (dut.gen_r_credits.x_q == ov_q);
        a_c_exact:  assert (ov_q ? (dut.gen_r_credits.c_q == '0 && beats_q == 0)
                                 : (32'(dut.gen_r_credits.c_q) == D - beats_q));
        a_ov_left:  assert (!ov_q || (ov_left_q >= 1 && ov_left_q <= 256));
      end
    end
  end

  // ----- The window bound (NFR-6)

  if (WINDOW) begin : gen_window
    // E = S − R, the bytes committed in the window beyond the refill offered
    // in it: one accumulator instead of two keeps the proof fast. The window
    // claim S + T ≤ T0 + R becomes E + T ≤ T0, and NFR-6 becomes E ≤ CAP +
    // BYTES_MAX − 1. E falls by RATE per tick while idle; the proof covers
    // windows until E reaches −2^38.
    localparam int unsigned ACC_W = 40;

    logic                    open_q;
    logic signed [ACC_W-1:0] t0_q, e_q, cap, t;
    logic [7:0]              limit_q;
    logic [15:0]             rate_q;
    logic [23:0]             cap_q;

    always_ff @(posedge aclk) begin
      limit_q <= cfg_limit;
      rate_q  <= cfg_tb_rate;
      cap_q   <= cfg_tb_cap;
    end

    assign cap = ACC_W'(cfg_tb_cap);
    assign t   = ACC_W'(tb_level);

    always_ff @(posedge aclk) begin
      if (!aresetn) begin
        open_q <= 1'b0;
        t0_q   <= '0;
        e_q    <= '0;
      end else if (open_q || win_start) begin
        open_q <= 1'b1;
        if (!open_q) t0_q <= t;
        e_q <= (open_q ? e_q : '0) + (commit ? ACC_W'(head_bytes) : '0)
                                   - (tick ? ACC_W'(cfg_tb_rate) : '0);
      end
    end

    always_ff @(posedge aclk) begin
      if (!first_q) begin
        m_cfg_stable: assume (cfg_limit == limit_q && cfg_tb_rate == rate_q
                              && cfg_tb_cap == cap_q);
      end
      m_tb_on:   assume (cfg_tb_en);
      m_cap_pos: assume (cfg_tb_cap != '0);
      m_fits:    assume (e_q > -(ACC_W'(1) <<< 38));
      if (aresetn) begin
        a_t_cap:    assert (t <= cap);
        a_t_floor:  assert (32'(tb_level) >= 1 - int'(BYTES_MAX));
        if (open_q) begin
          a_t0_range: assert (t0_q <= cap && t0_q >= 1 - $signed(ACC_W'(BYTES_MAX)));
          a_window:   assert (e_q + t <= t0_q);
          a_nfr_6:    assert (e_q <= cap + $signed(ACC_W'(BYTES_MAX - 1)));
        end
      end
    end

    always_ff @(posedge aclk) begin
      if (aresetn) begin
        // The bound is tight: a window reaches it, across a refill.
        c_window_tight: cover (open_q && e_q == cap + $signed(ACC_W'(BYTES_MAX - 1))
                               && t0_q == cap && tick);
      end
    end
  end

  // ----- Reachability

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_cap_reached: cover (32'(outstanding) == MAX_OUTSTANDING && head_valid
                            && stall == STALL_LIMIT);
      c_budget:      cover (stall == STALL_BUDGET && tb_level < 0);
      c_wdata:       cover (!WRITE || stall == STALL_WDATA);
      c_arb:         cover (stall == STALL_ARB);
      c_down:        cover (stall == STALL_DOWN);
    end
  end

  if (WRITE) begin : gen_write_cover
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        c_no_slot: cover (dut.gen_b_slots.k_q == '0 && outstanding == '0);
      end
    end
  end else if (CREDITS) begin : gen_credits_cover
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        c_oversized:    cover (dut.gen_r_credits.x_q && deliver);
        c_credits_out:  cover (dut.gen_r_credits.c_q == '0 && !dut.gen_r_credits.x_q);
      end
    end
  end

endmodule
