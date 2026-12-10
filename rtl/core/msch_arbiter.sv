// Copyright (c) 2026 The MemScheduler authors
//
// msch_arbiter: selects which eligible manager commits next in one direction.
// Strict priority between four levels; within a level, virtual-time weighted
// fair sharing (stride scheduling) with a round-robin tie-break. The
// specification keeps a pass P per manager and a virtual time V per level;
// this arbiter keeps only what selection reads, each manager's offset
// P − V[level], from which the eligible manager at the highest level with
// the smallest offset wins. Its offset becomes the head's increment (cost ×
// stride, computed by the caller), and the offsets of its level move down
// by its own.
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
  // State. The offset off = P − V[lvl] stays below 2^(PASS_W−1)
  // (ARB-4), so INC_W bits hold it exactly. The arbiter keeps its own copy of
  // each level: a change is seen as a difference between the input and the
  // copy, and takes effect at the next edge with the offset it requires.

  //
  // The winner's new offset is its increment, a product that ends late in
  // the cycle. So every increment is registered each cycle, and the winner
  // is marked instead: its offset is then the increment registered at the
  // edge it won, and the stored offset is ignored. The next edge folds it
  // back into the stored offset. `off` is the offset in either case.

  logic [N-1:0][INC_W-1:0] off_q;       // offset of each manager within its level
  logic [N-1:0][INC_W-1:0] inc_q;       // each increment, a cycle late
  logic [N-1:0]            won_q;       // won at the last edge: its offset is inc_q
  logic [N-1:0][1:0]       lvl_q;       // level used for selection
  logic [IDX_W-1:0]        rr_ptr_q;    // one past the last granted manager
  logic [N-1:0][INC_W-1:0] off;

  always_comb begin
    for (int unsigned j = 0; j < N; j++) begin
      off[j] = won_q[j] ? inc_q[j] : off_q[j];
    end
  end

  // -------------------------------------------------------------------------
  // Pairwise differences, from registered state only. diff[j][i] = off[j] −
  // off[i], one bit wider: its top bit is the borrow, off[j] < off[i]. The
  // same subtraction gives the ranking and, should i win, j's next offset.

  logic [N-1:0][N-1:0][INC_W:0] diff;
  logic [N-1:0][N-1:0]          lt;         // lt[j][i]: off[j] < off[i]
  logic [N-1:0][N-1:0]          same_lvl;   // same level; the diagonal is unused

  always_comb begin
    diff     = '0;
    lt       = '0;
    same_lvl = '0;
    for (int unsigned j = 0; j < N; j++) begin
      for (int unsigned i = 0; i < N; i++) begin
        if (i != j) begin
          diff[j][i]     = {1'b0, off[j]} - {1'b0, off[i]};
          lt[j][i]       = diff[j][i][INC_W];
          same_lvl[j][i] = (lvl_q[j] == lvl_q[i]);
        end
      end
    end
  end

  // -------------------------------------------------------------------------
  // Ranking. ahead[i][j]: manager i is selected before manager j
  // when both are eligible. The order is lexicographic on (higher level,
  // smaller offset, smaller (i − rr_ptr) mod N), a strict total order, so
  // exactly one eligible manager is ahead of all the others. The eligibility,
  // which arrives late in the cycle, then needs only one AND-OR stage.

  logic [N-1:0][N-1:0] ahead;   // i before j; the diagonal is unused

  always_comb begin
    ahead = '1;
    for (int unsigned i = 0; i < N; i++) begin
      for (int unsigned j = i + 1; j < N; j++) begin
        logic eq, rr_first;
        eq = !lt[i][j] && !lt[j][i];
        // (i − rr_ptr) mod N < (j − rr_ptr) mod N, for i < j.
        rr_first = (32'(rr_ptr_q) <= i) || (32'(rr_ptr_q) > j);
        ahead[i][j] = (lvl_q[i] > lvl_q[j])
                   || (same_lvl[i][j] && (lt[i][j] || (eq && rr_first)));
        ahead[j][i] = !ahead[i][j];
      end
    end
  end

  // -------------------------------------------------------------------------
  // Selection: i wins if it is eligible and no other eligible manager is
  // ahead of it.

  logic [N-1:0] pick;
  logic         commit;

  always_comb begin
    for (int unsigned i = 0; i < N; i++) begin
      pick[i] = eligible[i] && ((eligible & ~ahead[i]) == '0);
    end
  end

  assign commit = (eligible != '0) && can_commit;
  assign grant  = can_commit ? pick : '0;

  // -------------------------------------------------------------------------
  // State update on commit, in offsets. When i wins at level l:
  //   - i's offset becomes its increment (its pass advances by it, and V[l]
  //     moves to its old pass), through won_q and inc_q;
  //   - every other manager j at level l moves down by i's offset, and a
  //     manager behind i (off[j] < off[i], so it was not eligible) is caught
  //     up to offset 0, the clamp;
  //   - a manager whose level changes joins the new level at offset 0, its
  //     virtual time after the edge, whatever else happens.
  // Every candidate value comes from registers and the increments; the
  // one-hot grant, which arrives last, only selects among them.

  logic [N-1:0][INC_W-1:0] won;   // j's next offset, given the grant to another
  logic [N-1:0]            chg;
  logic [IDX_W-1:0]        winner;

  always_comb begin
    winner = '0;
    for (int unsigned i = 0; i < N; i++) begin
      winner = winner | (grant[i] ? IDX_W'(i) : IDX_W'(0));
    end
    for (int unsigned j = 0; j < N; j++) begin
      won[j] = '0;
      for (int unsigned i = 0; i < N; i++) begin
        logic [INC_W-1:0] cand;
        if (i == j)                cand = '0;   // won_q takes over
        else if (!same_lvl[j][i])  cand = off[j];
        else if (lt[j][i])         cand = '0;
        else                       cand = diff[j][i][INC_W-1:0];
        won[j] = won[j] | (grant[i] ? cand : '0);
      end
      chg[j] = (level[j] != lvl_q[j]);
    end
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      off_q    <= '0;
      won_q    <= '0;
      lvl_q    <= '0;
      rr_ptr_q <= '0;
    end else begin
      for (int unsigned j = 0; j < N; j++) begin
        if (chg[j])      off_q[j] <= '0;
        else if (commit) off_q[j] <= won[j];
        else             off_q[j] <= off[j];
        won_q[j] <= grant[j] && !chg[j];
      end
      lvl_q <= level;
      if (commit) begin
        rr_ptr_q <= (32'(winner) == N - 1) ? '0 : winner + 1'b1;
      end
    end
  end

  // The increments are payload and are not reset: one is read
  // only after the edge at which its manager won.
  always_ff @(posedge aclk) begin
    inc_q <= inc;
  end

`ifdef MSCH_ASSERTIONS
  // ARB-1 to ARB-3, against the levels the selection uses. ARB-4
  // holds by the offsets' width, and F-ARB proves `off` equal to P − V.
  logic [1:0]   l_win;
  logic [N-1:0] above_win;
  always_comb begin
    l_win = '0;
    for (int unsigned i = 0; i < N; i++) begin
      l_win = l_win | (grant[i] ? lvl_q[i] : 2'd0);
    end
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
`endif

endmodule
