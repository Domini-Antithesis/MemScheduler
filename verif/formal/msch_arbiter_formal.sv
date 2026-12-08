// Copyright (c) 2026 The MemScheduler authors
//
// msch_arbiter_formal: proof harness for F-ARB. The solver drives every
// input: eligibility, levels (any manager may change level in any cycle),
// increments up to the largest PASS_W − 1 bits allow, and back-pressure. The
// arbiter's own assertions prove ARB-1 to ARB-5; ARB-4, the pass
// window, is the inductive invariant. This harness adds, from the arbiter's
// state:
//   - SEL: the grant is the selection rule, written as the policy
//     states it (the highest level among the eligible, then the smallest
//     offset, then the smallest (i − rr_ptr) mod N), not as the ranking
//     matrix the RTL uses;
//   - UPD: each register after the edge is the policy's update: the
//     winner's pass advances by its increment, its level's virtual time
//     moves to its old pass, managers of that level behind it are clamped
//     to that pass, a manager whose level changes takes the new level's
//     virtual time after the edge, and the pointer moves past the winner.
// Requirements: FR-14, FR-15, FR-16, NFR-5

module msch_arbiter_formal #(
  parameter int unsigned N      = 4,
  parameter int unsigned PASS_W = 6,
  localparam int unsigned IDX_W = msch_pkg::idx_width(N),
  localparam int unsigned INC_W = PASS_W - 1
) (
  input logic                    aclk,
  input logic                    aresetn,
  input logic [N-1:0]            eligible,
  input logic [N-1:0][1:0]       level,
  input logic [N-1:0][INC_W-1:0] inc,
  input logic                    can_commit
);

  logic [N-1:0] grant;

  msch_arbiter #(.N(N), .PASS_W(PASS_W)) u_dut (
    .aclk, .aresetn, .eligible, .level, .inc, .can_commit, .grant
  );

  // Reset is applied in the first cycle.
  logic init_q = 1'b1;
  always_ff @(posedge aclk) init_q <= 1'b0;
  always_comb if (init_q) assume (!aresetn);

  // The arbiter's state.
  logic [N-1:0][PASS_W-1:0] p;
  logic [3:0][PASS_W-1:0]   v;
  logic [N-1:0][1:0]        lvl;
  logic [IDX_W-1:0]         rr;
  assign p   = u_dut.p_q;
  assign v   = u_dut.v_q;
  assign lvl = u_dut.lvl_q;
  assign rr  = u_dut.rr_ptr_q;

  function automatic logic [PASS_W-1:0] offset(input int unsigned i,
                                               input logic [N-1:0][PASS_W-1:0] pp,
                                               input logic [3:0][PASS_W-1:0] vv,
                                               input logic [N-1:0][1:0] ll);
    return pp[i] - vv[ll[i]];
  endfunction

  // (i − ptr) mod N
  function automatic logic [IDX_W:0] rr_distance(input int unsigned i, input logic [IDX_W-1:0] ptr);
    return (i >= 32'(ptr)) ? (IDX_W + 1)'(i - 32'(ptr)) : (IDX_W + 1)'(i + N - 32'(ptr));
  endfunction

  // -------------------------------------------------------------------------
  // SEL: the selection rule of the policy.

  logic         any_eligible;
  logic [1:0]   top;
  logic [N-1:0] cand;
  logic [PASS_W-1:0] best_off;
  logic [IDX_W:0]    best_dist;
  logic [N-1:0] expected;

  always_comb begin
    any_eligible = (eligible != '0);
    top = '0;
    for (int unsigned i = 0; i < N; i++) begin
      if (eligible[i] && lvl[i] > top) top = lvl[i];
    end
    for (int unsigned i = 0; i < N; i++) begin
      cand[i] = eligible[i] && (lvl[i] == top);
    end
    best_off = '1;
    for (int unsigned i = 0; i < N; i++) begin
      if (cand[i] && offset(i, p, v, lvl) < best_off) best_off = offset(i, p, v, lvl);
    end
    best_dist = '1;
    for (int unsigned i = 0; i < N; i++) begin
      if (cand[i] && offset(i, p, v, lvl) == best_off && rr_distance(i, rr) < best_dist) begin
        best_dist = rr_distance(i, rr);
      end
    end
    expected = '0;
    for (int unsigned i = 0; i < N; i++) begin
      expected[i] = can_commit && cand[i] && offset(i, p, v, lvl) == best_off
                 && rr_distance(i, rr) == best_dist;
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn && !init_q) begin
      a_sel: assert (grant == expected);
    end
  end

  // -------------------------------------------------------------------------
  // UPD: the policy's update, computed from the state before the edge and
  // compared with the registers after it.

  logic [N-1:0][PASS_W-1:0] exp_p;
  logic [3:0][PASS_W-1:0]   exp_v;
  logic [IDX_W-1:0]         exp_rr;
  logic                     check_q = 1'b0;

  always_ff @(posedge aclk) begin
    logic [3:0][PASS_W-1:0] v_after;
    int unsigned w;
    logic        won;
    won = 1'b0;
    w   = 0;
    for (int unsigned i = 0; i < N; i++) begin
      if (grant[i]) begin
        won = 1'b1;
        w   = i;
      end
    end
    v_after = v;
    if (won) v_after[lvl[w]] = p[w];
    for (int unsigned j = 0; j < N; j++) begin
      if (level[j] != lvl[j]) begin
        exp_p[j] <= v_after[level[j]];
      end else if (won && j == w) begin
        exp_p[j] <= p[j] + PASS_W'(inc[j]);
      end else if (won && lvl[j] == lvl[w] && offset(j, p, v, lvl) < offset(w, p, v, lvl)) begin
        exp_p[j] <= p[w];
      end else begin
        exp_p[j] <= p[j];
      end
    end
    exp_v   <= v_after;
    exp_rr  <= won ? IDX_W'((w + 1) % N) : rr;
    check_q <= aresetn && !init_q;
  end

  always_ff @(posedge aclk) begin
    if (aresetn && check_q) begin
      a_upd_pass:  assert (p == exp_p);
      a_upd_vtime: assert (v == exp_v);
      a_upd_ptr:   assert (rr == exp_rr);
    end
  end

  // -------------------------------------------------------------------------
  // Reachability: each case of the update, and pass wrap-around.

  logic [N-1:0] clamp_now, chg_now, wrap_now;
  logic         lower_eligible;   // an eligible manager below the granted level
  always_comb begin
    lower_eligible = 1'b0;
    for (int unsigned i = 0; i < N; i++) begin
      if (eligible[i] && lvl[i] < top) lower_eligible = 1'b1;
    end
    for (int unsigned j = 0; j < N; j++) begin
      clamp_now[j] = u_dut.clamp[j] && !u_dut.chg[j];
      chg_now[j]   = u_dut.chg[j];
      wrap_now[j]  = grant[j] && !u_dut.chg[j]
                  && ((p[j] + PASS_W'(inc[j])) < p[j]);
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn && !init_q) begin
      c_clamp:        cover (clamp_now != '0);
      c_wrap:         cover (wrap_now != '0);
      c_level_change: cover (chg_now != '0 && grant != '0);
      c_priority:     cover (grant != '0 && lower_eligible);
      c_rr_tie:       cover (grant[2] && eligible[1] && lvl[1] == lvl[2]
                             && offset(1, p, v, lvl) == offset(2, p, v, lvl));
    end
  end

endmodule
