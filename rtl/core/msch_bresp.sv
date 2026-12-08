// Copyright (c) 2026 The MemScheduler authors
//
// msch_bresp: routes downstream write responses to the manager named by the
// BID prefix, with the original ID restored. Downstream BREADY is high in
// every cycle after reset: an expected response always finds space in its
// manager's B buffer, because each outstanding write holds a B slot
// (msch_regulator), and an unexpected one is dropped and reported.
// Requirements: FR-4, FR-8, FR-18, FR-23, NFR-4, NFR-10

module msch_bresp #(
  parameter int unsigned N                  = 4,
  parameter int unsigned S_ID_WIDTH         = 4,
  parameter int unsigned MAX_WR_OUTSTANDING = 8,
  localparam int unsigned IDX_W  = msch_pkg::idx_width(N),
  localparam int unsigned M_ID_W = S_ID_WIDTH + IDX_W,
  localparam int unsigned RESP_W = msch_pkg::AXI_RESP_W
) (
  input  logic                          aclk,
  input  logic                          aresetn,

  input  logic                          m_bvalid,
  output logic                          m_bready,
  input  logic [M_ID_W-1:0]             m_bid,
  input  logic [RESP_W-1:0]             m_bresp,

  input  logic [N-1:0]                  pending,   // manager i has a write outstanding
  output logic [N-1:0]                  done,      // an expected B was routed to i

  output logic [N-1:0]                  s_bvalid,
  input  logic [N-1:0]                  s_bready,
  output logic [N-1:0][S_ID_WIDTH-1:0]  s_bid,
  output logic [N-1:0][RESP_W-1:0]      s_bresp,
  output logic [N-1:0]                  deliver,   // manager i accepted a B

  output logic                          err_id_invalid,   // pulses, with the response's ID
  output logic                          err_unexpected,
  output logic [M_ID_W-1:0]             err_id
);

  localparam int unsigned B_BUF_DEPTH = MAX_WR_OUTSTANDING;

  logic             bready_q;
  logic             b_hs;
  logic [IDX_W-1:0] prefix;
  logic             valid_prefix;
  logic [N-1:0]     route;
  logic [N-1:0]     space;

  // Low during reset, then high for good.
  always_ff @(posedge aclk) begin
    bready_q <= aresetn;
  end

  assign m_bready     = bready_q;
  assign b_hs         = m_bvalid && bready_q;
  assign prefix       = m_bid[M_ID_W-1:S_ID_WIDTH];
  assign valid_prefix = (32'(prefix) < N);

  always_comb begin
    route = '0;
    for (int unsigned i = 0; i < N; i++) begin
      route[i] = b_hs && (32'(prefix) == i) && pending[i];
    end
  end

  assign done           = route;
  assign err_id_invalid = b_hs && !valid_prefix;
  assign err_unexpected = b_hs && valid_prefix && route == '0;
  assign err_id         = m_bid;

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    // The level is not needed: the B slots (K) already bound what the buffer holds.
    /* verilator lint_off PINCONNECTEMPTY */
    msch_fifo #(.WIDTH(S_ID_WIDTH + RESP_W), .DEPTH(B_BUF_DEPTH)) u_bbuf (
      .aclk, .aresetn,
      .push_valid(route[i] && space[i]), .push_ready(space[i]),
      .push_data({m_bid[S_ID_WIDTH-1:0], m_bresp}),
      .pop_valid(s_bvalid[i]), .pop_ready(s_bready[i]), .pop_data({s_bid[i], s_bresp[i]}),
      .level()
    );
    /* verilator lint_on PINCONNECTEMPTY */
  end

  assign deliver = s_bvalid & s_bready;

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      // RSP-3: an expected response always has space.
      a_rsp3_bbuf_space:   assert ((route & ~space) == '0);
      a_bresp_route_onehot: assert ($onehot0(route));
    end
  end
`endif

endmodule
