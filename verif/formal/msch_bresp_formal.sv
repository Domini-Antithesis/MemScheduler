// Copyright (c) 2026 The MemScheduler authors
//
// msch_bresp_formal: proof harness for the routing part of F-RSP on write
// responses. The solver drives every input, `pending` included, and chooses,
// through `track`, one response accepted downstream to follow. It must be
// dropped and reported when no manager expects it (RSP-4), and otherwise be
// delivered only to the manager its prefix names, with the upstream ID and
// BRESP unchanged, after exactly the responses ahead of it (RSP-1, RSP-5).
// BREADY must be low in reset and high in every cycle after it.
// RSP-3 (the B buffer always has space) follows from the regulator's B slots
// in another module; here it is the environment's contract, and every
// simulation asserts it.
// Requirements: FR-4, FR-18, FR-23

module msch_bresp_formal #(
  parameter int unsigned N                  = 3,
  parameter int unsigned S_ID_WIDTH         = 1,
  parameter int unsigned MAX_WR_OUTSTANDING = 2,
  localparam int unsigned IDX_W  = msch_pkg::idx_width(N),
  localparam int unsigned M_ID_W = S_ID_WIDTH + IDX_W,
  localparam int unsigned RESP_W = msch_pkg::AXI_RESP_W
) (
  input logic              aclk,
  input logic              aresetn,
  input logic              m_bvalid,
  input logic [M_ID_W-1:0] m_bid,
  input logic [RESP_W-1:0] m_bresp,
  input logic [N-1:0]      pending,
  input logic [N-1:0]      s_bready,
  input logic              track
);

  localparam int unsigned DEPTH = MAX_WR_OUTSTANDING;
  localparam int unsigned ENTRY_W = S_ID_WIDTH + RESP_W;

  logic                         m_bready, err_id_invalid, err_unexpected;
  logic [M_ID_W-1:0]            err_id;
  logic [N-1:0]                 done, s_bvalid, deliver;
  logic [N-1:0][S_ID_WIDTH-1:0] s_bid;
  logic [N-1:0][RESP_W-1:0]     s_bresp;

  msch_bresp #(.N(N), .S_ID_WIDTH(S_ID_WIDTH), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING)) dut (
    .aclk, .aresetn,
    .m_bvalid, .m_bready, .m_bid, .m_bresp,
    .pending, .done,
    .s_bvalid, .s_bready, .s_bid, .s_bresp, .deliver,
    .err_id_invalid, .err_unexpected, .err_id
  );

  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;
  logic reset_seen_q = 1'b0;  // an edge with aresetn low has passed
  logic aresetn_q;
  always_ff @(posedge aclk) begin
    aresetn_q <= aresetn;
    if (!aresetn) reset_seen_q <= 1'b1;
  end

  logic b_hs;
  assign b_hs = m_bvalid && m_bready;

  // ----- The tracked response

  logic                tracking_q;
  logic [M_ID_W-1:0]   t_id_q;
  logic [RESP_W-1:0]   t_resp_q;
  int unsigned         ahead_q;

  logic [IDX_W-1:0] h_mgr, t_mgr;
  assign h_mgr = m_bid[M_ID_W-1:S_ID_WIDTH];
  assign t_mgr = t_id_q[M_ID_W-1:S_ID_WIDTH];

  int unsigned        buf_level [N];
  logic [ENTRY_W-1:0] buf_stored [N];
  for (genvar i = 0; i < N; i++) begin : gen_mgr
    assign buf_level[i]  = 32'(dut.gen_mgr[i].u_bbuf.level_q);
    assign buf_stored[i] = dut.gen_mgr[i].u_bbuf.mem_q[
      (32'(dut.gen_mgr[i].u_bbuf.rd_idx_q) + ahead_q) % DEPTH];
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      tracking_q <= 1'b0;
    end else if (!tracking_q) begin
      if (b_hs && track && dut.route != '0) begin
        tracking_q <= 1'b1;
        t_id_q     <= m_bid;
        t_resp_q   <= m_bresp;
        ahead_q    <= buf_level[h_mgr] - 32'(deliver[h_mgr]);
      end
    end else if (deliver[t_mgr]) begin
      if (ahead_q != 0) ahead_q <= ahead_q - 1;
      else              tracking_q <= 1'b0;
    end
  end

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      // RSP-3 is the environment's contract here (see the header).
      m_rsp3_space: assume ((dut.route & ~dut.space) == '0);
    end
    // BREADY: low in every cycle after an edge in reset, high otherwise.
    if (reset_seen_q) begin
      a_bready: assert (m_bready == aresetn_q);
    end
    if (aresetn) begin
      // Every accepted response is routed to the manager it names, or is
      // dropped with exactly one error flag and its ID (RSP-1, RSP-4).
      if (b_hs) begin
        if (32'(h_mgr) < N && pending[h_mgr]) begin
          a_route_own: assert (dut.route == N'(1) << h_mgr && done == dut.route
                               && !err_unexpected && !err_id_invalid);
        end else begin
          a_drop: assert (dut.route == '0 && done == '0 && err_id == m_bid
                          && (32'(h_mgr) < N ? err_unexpected && !err_id_invalid
                                             : err_id_invalid && !err_unexpected));
        end
      end else begin
        a_quiet: assert (dut.route == '0 && !err_unexpected && !err_id_invalid);
      end

      if (tracking_q) begin
        a_track_mgr:  assert (32'(t_mgr) < N);
        a_track_held: assert (ahead_q < buf_level[t_mgr]);
        if (ahead_q != 0) begin
          a_track_stored: assert (buf_stored[t_mgr] == {t_id_q[S_ID_WIDTH-1:0], t_resp_q});
        end else begin
          a_track_head: assert (s_bvalid[t_mgr] && s_bid[t_mgr] == t_id_q[S_ID_WIDTH-1:0]
                                && s_bresp[t_mgr] == t_resp_q);
        end
      end
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_delivered_late: cover (tracking_q && ahead_q == 0 && deliver[t_mgr] && t_mgr == 2);
      c_waited:         cover (tracking_q && ahead_q == 1);
      c_invalid:        cover (b_hs && 32'(h_mgr) >= N);
    end
  end

endmodule
