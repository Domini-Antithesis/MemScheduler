// Copyright (c) 2026 The MemScheduler authors
//
// msch_arbiter_formal: proof harness for F-ARB. The solver drives every
// input: eligibility, levels (any manager may change level in any cycle),
// increments up to the largest PASS_W − 1 bits allow, and back-pressure.
//
// The harness keeps the specification's own state beside the arbiter: a
// pass P per manager, a virtual time V per level, the levels in use and the
// round-robin pointer, reset and updated as the policy defines, in passes,
// from the grant the policy defines. It proves:
//   - SEL: the arbiter's grant is that grant: the highest level among the
//     eligible, then the smallest offset P − V, then the smallest
//     (i − rr_ptr) mod N, not the ranking matrix the RTL uses;
//   - STATE: after every edge, each of the arbiter's offsets equals P − V of
//     its manager's level, and its levels and pointer equal the
//     specification's. This is the inductive invariant;
//   - ARB-4 and ARB-5 on the specification's state: every offset stays in
//     the lower half of the modular range, and V moves only forward.
// The arbiter's own assertions prove ARB-1 to ARB-3.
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

  // -------------------------------------------------------------------------
  // The specification's state.

  logic [N-1:0][PASS_W-1:0] p;     // pass of each manager
  logic [3:0][PASS_W-1:0]   v;     // virtual time of each level
  logic [N-1:0][1:0]        lvl;   // level in use
  logic [IDX_W-1:0]         rr;    // round-robin pointer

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
  // SEL: the policy's selection, on the specification's state.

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

  // -------------------------------------------------------------------------
  // The policy's update, in passes, driven by the specification's grant.

  logic                   won;
  int unsigned            w;
  logic [3:0][PASS_W-1:0] v_after;

  always_comb begin
    won = 1'b0;
    w   = 0;
    for (int unsigned i = 0; i < N; i++) begin
      if (expected[i]) begin
        won = 1'b1;
        w   = i;
      end
    end
    v_after = v;
    if (won) v_after[lvl[w]] = p[w];
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      p   <= '0;
      v   <= '0;
      lvl <= '0;
      rr  <= '0;
    end else begin
      for (int unsigned j = 0; j < N; j++) begin
        if (level[j] != lvl[j]) begin
          p[j] <= v_after[level[j]];
        end else if (won && j == w) begin
          p[j] <= p[j] + PASS_W'(inc[j]);
        end else if (won && lvl[j] == lvl[w] && offset(j, p, v, lvl) < offset(w, p, v, lvl)) begin
          p[j] <= p[w];
        end
      end
      v   <= v_after;
      lvl <= level;
      rr  <= won ? IDX_W'((w + 1) % N) : rr;
    end
  end

  // -------------------------------------------------------------------------
  // The properties.

  always_ff @(posedge aclk) begin
    if (aresetn && !init_q) begin
      a_sel:       assert (grant == expected);
      a_state_lvl: assert (u_dut.lvl_q == lvl);
      a_state_ptr: assert (u_dut.rr_ptr_q == rr);
    end
  end

  for (genvar i = 0; i < N; i++) begin : gen_state
    logic [PASS_W-1:0] off;
    assign off = offset(i, p, v, lvl);
    always_ff @(posedge aclk) begin
      if (aresetn && !init_q) begin
        // ARB-4: the offset stays inside half the modular range.
        a_arb4_window: assert (!off[PASS_W-1]);
        a_state_off:   assert (u_dut.off[i] == off[INC_W-1:0]);
      end
    end
  end

  for (genvar l = 0; l < 4; l++) begin : gen_arb5
    logic [PASS_W-1:0] v_step;
    assign v_step = v_after[l] - v[l];
    always_ff @(posedge aclk) begin
      if (aresetn && !init_q) begin
        // ARB-5: V moves forward, by less than half the modular range.
        a_arb5_forward: assert (!v_step[PASS_W-1]);
      end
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
      chg_now[j]   = (level[j] != lvl[j]);
      clamp_now[j] = won && j != w && !chg_now[j] && lvl[j] == lvl[w]
                  && offset(j, p, v, lvl) < offset(w, p, v, lvl);
      wrap_now[j]  = won && j == w && !chg_now[j]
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
