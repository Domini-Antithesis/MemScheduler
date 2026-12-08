// Copyright (c) 2026 The MemScheduler authors
//
// msch_arbiter: selects which eligible manager commits next in one direction.
// Strict priority between four levels; within a level, virtual-time weighted
// fair sharing (stride scheduling) with a round-robin tie-break. Each manager
// has a pass P, its virtual finishing time; each level has a virtual time V,
// the pass at which it was last served. The eligible manager at the highest
// level with the smallest offset P − V wins, and its pass advances by the
// head's increment (cost × stride, computed by the caller).
// Requirements: FR-13, FR-14, FR-15, FR-16, FR-17, NFR-2, NFR-5

module msch_arbiter #(
  parameter int unsigned N      = 4,
  parameter int unsigned PASS_W = 21,   // msch_pkg::pass_width; one guard bit
  localparam int unsigned IDX_W = msch_pkg::idx_width(N),
  localparam int unsigned INC_W = PASS_W - 1
) (
  input  logic                    aclk,
  input  logic                    aresetn,

  input  logic [N-1:0]            eligible,
  input  logic [N-1:0][1:0]       level,        // MGR_CTRL.PRIO, a register; 3 is highest
  input  logic [N-1:0][INC_W-1:0] inc,          // pass increment of each head
  input  logic                    can_commit,   // the issue register can accept this cycle
  output logic [N-1:0]            grant         // one-hot or zero; a grant is the commit
);

  // -------------------------------------------------------------------------
  // State. The arbiter keeps its own copy of each level: a change is
  // seen as a difference between the input and the copy, and takes effect at
  // the next edge together with the pass reset it requires.

  logic [N-1:0][PASS_W-1:0] p_q;        // pass of each manager
  logic [3:0][PASS_W-1:0]   v_q;        // virtual time of each level
  logic [N-1:0][1:0]        lvl_q;      // level used for selection
  logic [IDX_W-1:0]         rr_ptr_q;   // one past the last granted manager

  // -------------------------------------------------------------------------
  // Ranking, from registered state only. ahead[i][j]: manager i is
  // selected before manager j when both are eligible. The order is
  // lexicographic on (higher level, smaller offset, smaller (i − rr_ptr) mod
  // N), a strict total order, so exactly one eligible manager is ahead of all
  // the others. Each pair is compared once; the eligibility, which arrives
  // late in the cycle, then needs only one AND-OR stage.

  logic [N-1:0][PASS_W-1:0] off;        // (P − V[level]) mod 2^PASS_W
  logic [N-1:0][N-1:0]      ahead;      // i before j; the diagonal is unused
  logic [N-1:0][N-1:0]      same_lvl;   // same level
  logic [N-1:0][N-1:0]      off_lt;     // off[i] < off[j]

  always_comb begin
    for (int unsigned i = 0; i < N; i++) begin
      off[i] = p_q[i] - v_q[lvl_q[i]];
    end
  end

  always_comb begin
    ahead    = '1;
    same_lvl = '1;
    off_lt   = '0;
    for (int unsigned i = 0; i < N; i++) begin
      for (int unsigned j = i + 1; j < N; j++) begin
        logic lt, eq, rr_first;
        lt = (off[i] < off[j]);
        eq = (off[i] == off[j]);
        // (i − rr_ptr) mod N < (j − rr_ptr) mod N, for i < j.
        rr_first = (32'(rr_ptr_q) <= i) || (32'(rr_ptr_q) > j);
        same_lvl[i][j] = (lvl_q[i] == lvl_q[j]);
        same_lvl[j][i] = same_lvl[i][j];
        off_lt[i][j]   = lt;
        off_lt[j][i]   = !lt && !eq;
        ahead[i][j]    = (lvl_q[i] > lvl_q[j])
                      || (same_lvl[i][j] && (lt || (eq && rr_first)));
        ahead[j][i]    = !ahead[i][j];
      end
    end
  end

  // -------------------------------------------------------------------------
  // Selection: i wins if it is eligible and no other eligible manager is
  // ahead of it.

  logic [N-1:0] pick;
  logic         any, commit;

  always_comb begin
    for (int unsigned i = 0; i < N; i++) begin
      pick[i] = eligible[i] && ((eligible & ~ahead[i]) == '0);
    end
  end

  assign any    = (eligible != '0);
  assign commit = any && can_commit;
  assign grant  = can_commit ? pick : '0;

  // -------------------------------------------------------------------------
  // State update on commit

  logic [IDX_W-1:0]         winner;
  logic [PASS_W-1:0]        p_win;      // the winner's pass before the edge
  logic [1:0]               l_win;      // the winner's level
  logic [3:0][PASS_W-1:0]   v_next;
  logic [N-1:0]             clamp, chg;

  // grant is one-hot, so the winner's values are ORs over the granted bits.
  always_comb begin
    winner = '0;
    p_win  = '0;
    l_win  = '0;
    for (int unsigned i = 0; i < N; i++) begin
      winner = winner | (grant[i] ? IDX_W'(i) : IDX_W'(0));
      p_win  = p_win  | (grant[i] ? p_q[i] : '0);
      l_win  = l_win  | (grant[i] ? lvl_q[i] : 2'd0);
    end
  end

  // The level's virtual time advances to the winner's pass.
  always_comb begin
    for (int unsigned l = 0; l < 4; l++) begin
      v_next[l] = (commit && 32'(l_win) == l) ? p_win : v_q[l];
    end
  end

  // Catch-up clamp: a manager at the winner's level whose offset is below the
  // winner's (so it was not eligible) moves up to the winner's pass, the
  // level's new virtual time. Level change: a manager whose level changes
  // joins the new level at its virtual time after this edge.
  always_comb begin
    for (int unsigned j = 0; j < N; j++) begin
      clamp[j] = 1'b0;
      for (int unsigned i = 0; i < N; i++) begin
        if (i != j) clamp[j] = clamp[j] || (grant[i] && same_lvl[i][j] && off_lt[j][i]);
      end
      chg[j] = (level[j] != lvl_q[j]);
    end
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      p_q      <= '0;
      v_q      <= '0;
      lvl_q    <= '0;
      rr_ptr_q <= '0;
    end else begin
      for (int unsigned j = 0; j < N; j++) begin
        if (chg[j])        p_q[j] <= v_next[level[j]];
        else if (grant[j]) p_q[j] <= p_q[j] + PASS_W'(inc[j]);
        else if (clamp[j]) p_q[j] <= p_win;
      end
      v_q   <= v_next;
      lvl_q <= level;
      if (commit) begin
        rr_ptr_q <= (32'(winner) == N - 1) ? '0 : winner + 1'b1;
      end
    end
  end

`ifdef MSCH_ASSERTIONS
  // ARB-1 to ARB-5, against the levels the selection uses.
  logic [N-1:0] above_win;
  always_comb begin
    for (int unsigned i = 0; i < N; i++) begin
      above_win[i] = eligible[i] && (lvl_q[i] > l_win);
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_arb1_onehot:   assert ($onehot0(grant) && (grant & ~eligible) == '0);
      a_arb2_level:    assert (!commit || above_win == '0);
      a_arb3_conserve: assert (!(can_commit && |eligible) || |grant);
      a_arb_ptr_range: assert (32'(rr_ptr_q) < N);
    end
  end

  for (genvar i = 0; i < N; i++) begin : gen_arb4
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        // The offset stays inside half the modular range: 0 ≤ off ≤ 2^(PASS_W−1) − 1.
        a_arb4_window: assert (!off[i][PASS_W-1]);
      end
    end
  end

  for (genvar l = 0; l < 4; l++) begin : gen_arb5
    logic [PASS_W-1:0] v_step;
    assign v_step = v_next[l] - v_q[l];
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        // V moves forward, by less than half the modular range.
        a_arb5_forward: assert (!v_step[PASS_W-1]);
      end
    end
  end
`endif

endmodule
