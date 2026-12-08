// Copyright (c) 2026 The MemScheduler authors
//
// msch_wmux_formal: proof harness for F-WMUX. The solver drives every input
// and chooses, through `track`, one committed write token to follow. The
// harness counts the tokens ahead of it in the write-order FIFO. Once it is at
// the head, every beat taken must come from its owner's W FIFO and from no
// other, the owner must not change before its last beat (burst lock), the
// generated WLAST must be high on exactly beat AWLEN, and the token must then
// leave. Because the solver may pick any token, this holds for all of them.
// The environment keeps at most MAX_WR_OUTSTANDING tokens per manager open, as
// the B slots guarantee in the core; under that contract the
// write-order FIFO never overflows.
// Requirements: FR-5, FR-7

module msch_wmux_formal #(
  parameter int unsigned N                  = 3,
  parameter int unsigned DATA_WIDTH         = 8,
  parameter int unsigned MAX_WR_OUTSTANDING = 2
) (
  input logic                         aclk,
  input logic                         aresetn,
  input logic                         token_push,
  input logic [msch_pkg::idx_width(N)-1:0] token_owner,
  input logic [msch_pkg::AXI_LEN_W-1:0] token_len,
  input logic [N-1:0]                 wf_valid,
  input logic [N-1:0][DATA_WIDTH-1:0] wf_data,
  input logic [N-1:0][DATA_WIDTH/8-1:0] wf_strb,
  input logic [N-1:0]                 wf_last,
  input logic                         m_wready,
  input logic                         track
);

  localparam int unsigned IDX_W  = msch_pkg::idx_width(N);
  localparam int unsigned LEN_W  = msch_pkg::AXI_LEN_W;
  localparam int unsigned DEPTH  = N * MAX_WR_OUTSTANDING;
  localparam int unsigned ORD_W  = msch_pkg::idx_width(DEPTH);

  logic [N-1:0]            wf_pop;
  logic                    m_wvalid, m_wlast, wlast_mismatch;
  logic [DATA_WIDTH-1:0]   m_wdata;
  logic [DATA_WIDTH/8-1:0] m_wstrb;
  logic [IDX_W-1:0]        wlast_mismatch_mgr;

  msch_wmux #(.N(N), .DATA_WIDTH(DATA_WIDTH), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING)) dut (
    .aclk, .aresetn,
    .token_push, .token_owner, .token_len,
    .wf_valid, .wf_data, .wf_strb, .wf_last, .wf_pop,
    .m_wvalid, .m_wready, .m_wdata, .m_wstrb, .m_wlast,
    .wlast_mismatch, .wlast_mismatch_mgr
  );

  // A token leaves when the last beat of its burst is taken.
  logic leave;
  assign leave = dut.take && dut.gen_wlast;

  // The proof starts in reset.
  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;

  // Open tokens, in all and per manager.
  int unsigned count_q;
  int unsigned open_q [N];
  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      count_q <= 0;
      for (int i = 0; i < N; i++) open_q[i] <= 0;
    end else begin
      count_q <= count_q + 32'(token_push) - 32'(leave);
      for (int i = 0; i < N; i++) begin
        open_q[i] <= open_q[i] + 32'(token_push && 32'(token_owner) == i)
                               - 32'(leave && 32'(dut.owner) == i);
      end
    end
  end

  // The tracked token: owner, AWLEN, tokens ahead, beats of it taken.
  logic             tracking_q;
  logic [IDX_W-1:0] t_owner_q;
  logic [LEN_W-1:0] t_len_q;
  int unsigned      ahead_q;
  int unsigned      taken_q;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      tracking_q <= 1'b0;
    end else if (!tracking_q && token_push && track) begin
      tracking_q <= 1'b1;
      t_owner_q  <= token_owner;
      t_len_q    <= token_len;
      ahead_q    <= count_q - 32'(leave);
      taken_q    <= 0;
    end else if (tracking_q) begin
      if (ahead_q != 0) begin
        if (leave) ahead_q <= ahead_q - 1;
      end else if (dut.take) begin
        if (dut.gen_wlast) tracking_q <= 1'b0;
        else               taken_q    <= taken_q + 1;
      end
    end
  end

  // Open tokens per manager as the order FIFO holds them, for the induction.
  int unsigned held [N];
  int unsigned foreign;  // held tokens whose owner names no manager
  always_comb begin
    for (int i = 0; i < N; i++) held[i] = 0;
    foreign = 0;
    for (int k = 0; k < DEPTH; k++) begin
      if (k < 32'(dut.u_order.level_q)) begin
        automatic int unsigned who =
          32'(dut.u_order.mem_q[(32'(dut.u_order.rd_idx_q) + k) % DEPTH][IDX_W+LEN_W-1:LEN_W]);
        if (who < N) held[who] += 1;
        else         foreign  += 1;
      end
    end
  end

  // Where the tracked token is stored while it waits.
  logic [ORD_W-1:0] track_idx;
  assign track_idx = ORD_W'((32'(dut.u_order.rd_idx_q) + ahead_q) % DEPTH);

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      m_owner_range: assume (32'(token_owner) < N);
      // The core's B slots: at most MAX_WR_OUTSTANDING open tokens per manager.
      m_slots: assume (!token_push || open_q[token_owner] < MAX_WR_OUTSTANDING);

      // The write-order FIFO holds every open token and never overflows.
      a_count:       assert (32'(dut.u_order.level_q) == count_q);
      a_no_overflow: assert (!token_push || dut.order_space);
      a_active:      assert (dut.active == (count_q != 0));
      a_no_foreign:  assert (foreign == 0);
      // Only the head token's owner is ever popped, and at most one beat a cycle.
      a_pop_owner:   assert (wf_pop == (dut.take ? N'(1) << dut.owner : '0));
      a_pop_valid:   assert ((wf_pop & ~wf_valid) == '0);

      if (tracking_q) begin
        a_track_held: assert (ahead_q < count_q);
        if (ahead_q != 0) begin
          a_track_stored: assert (dut.u_order.mem_q[track_idx] == {t_owner_q, t_len_q});
          a_track_waiting: assert (taken_q == 0);
        end else begin
          // At the head: its owner holds the channel (burst lock) until the
          // beat numbered AWLEN, which alone carries the generated WLAST.
          a_track_head:  assert (dut.active && dut.owner == t_owner_q && dut.len == t_len_q);
          a_track_beats: assert (32'(dut.beat_q) == taken_q && taken_q <= 32'(t_len_q));
          a_track_wlast: assert (dut.gen_wlast == (taken_q == 32'(t_len_q)));
        end
      end
      if (!dut.active) begin
        a_idle_beat: assert (dut.beat_q == '0);
      end
    end
  end

  // Per manager, open tokens are exactly those the FIFO holds, within the limit.
  for (genvar i = 0; i < N; i++) begin : gen_open
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        a_open_held:  assert (open_q[i] == held[i]);
        a_open_bound: assert (open_q[i] <= MAX_WR_OUTSTANDING);
      end
    end
  end

  // Reachability: the order FIFO fills; a tracked multi-beat burst completes.
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_full:         cover (count_q == DEPTH);
      c_track_leaves: cover (tracking_q && ahead_q == 0 && leave && t_len_q == 2);
      c_mismatch:     cover (wlast_mismatch);
    end
  end

endmodule
