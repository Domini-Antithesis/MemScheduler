// Copyright (c) 2026 The MemScheduler authors
//
// msch_rresp: routes downstream read data to the manager named by its RID
// prefix, with the original ID restored. Downstream R enters a two-entry
// skid buffer, so RREADY comes from a register. With R_BUF_DEPTH > 0 each
// manager has a read-data buffer; with R_BUF_DEPTH = 0 the skid head goes
// straight to its manager (cut-through, no isolation). A beat that no
// manager expects (invalid prefix, or nothing outstanding) is consumed,
// dropped and reported. Buffered mode isolates managers because each read
// regulator reserves buffer space before its request commits (R credits,
// msch_regulator), so an expected beat of a normal burst always has space.
// An oversized burst streams under flow control and may make the skid head
// wait.
// Requirements: FR-4, FR-8, FR-20, FR-23, NFR-4, NFR-10

module msch_rresp #(
  parameter int unsigned N           = 4,
  parameter int unsigned S_ID_WIDTH  = 4,
  parameter int unsigned DATA_WIDTH  = 128,
  parameter int unsigned R_BUF_DEPTH = 32,
  localparam int unsigned IDX_W  = msch_pkg::idx_width(N),
  localparam int unsigned M_ID_W = S_ID_WIDTH + IDX_W,
  localparam int unsigned RESP_W = msch_pkg::AXI_RESP_W
) (
  input  logic                          aclk,
  input  logic                          aresetn,

  input  logic                          m_rvalid,
  output logic                          m_rready,
  input  logic [M_ID_W-1:0]             m_rid,
  input  logic [DATA_WIDTH-1:0]         m_rdata,
  input  logic [RESP_W-1:0]             m_rresp,
  input  logic                          m_rlast,

  input  logic [N-1:0]                  pending,   // manager i has a read outstanding
  output logic [N-1:0]                  done,      // an expected RLAST was routed to i

  output logic [N-1:0]                  s_rvalid,
  input  logic [N-1:0]                  s_rready,
  output logic [N-1:0][S_ID_WIDTH-1:0]  s_rid,
  output logic [N-1:0][DATA_WIDTH-1:0]  s_rdata,
  output logic [N-1:0][RESP_W-1:0]      s_rresp,
  output logic [N-1:0]                  s_rlast,
  output logic [N-1:0]                  deliver,   // manager i accepted an RLAST

  output logic                          err_id_invalid,   // pulses, with the beat's ID
  output logic                          err_unexpected,
  output logic [M_ID_W-1:0]             err_id,

  output logic                          skid_busy         // the skid stage holds a beat
);

  localparam int unsigned SKID_DEPTH = 2;
  localparam int unsigned BEAT_W     = S_ID_WIDTH + DATA_WIDTH + RESP_W + 1;

  logic                  head_valid, head_pop, head_last;
  logic [M_ID_W-1:0]     head_id;
  logic [DATA_WIDTH-1:0] head_data;
  logic [RESP_W-1:0]     head_resp;
  logic [IDX_W-1:0]      prefix;
  logic                  valid_prefix, expected;
  logic [N-1:0]          route;     // the head is an expected beat for manager i
  logic [N-1:0]          accept;    // manager i's side can take the head this cycle

  // The level is not needed: m_rready is the skid buffer's push_ready.
  /* verilator lint_off PINCONNECTEMPTY */
  msch_fifo #(.WIDTH(M_ID_W + DATA_WIDTH + RESP_W + 1), .DEPTH(SKID_DEPTH)) u_skid (
    .aclk, .aresetn,
    .push_valid(m_rvalid),   .push_ready(m_rready), .push_data({m_rid, m_rdata, m_rresp, m_rlast}),
    .pop_valid(head_valid),  .pop_ready(head_pop),  .pop_data({head_id, head_data, head_resp, head_last}),
    .level()
  );
  /* verilator lint_on PINCONNECTEMPTY */

  // Decode the prefix; a response is expected only for a manager
  // that exists and has a read outstanding.
  assign prefix       = head_id[M_ID_W-1:S_ID_WIDTH];
  assign valid_prefix = (32'(prefix) < N);

  always_comb begin
    route = '0;
    for (int unsigned i = 0; i < N; i++) begin
      route[i] = head_valid && (32'(prefix) == i) && pending[i];
    end
  end

  assign expected = |route;
  assign head_pop = head_valid && (!expected || |(route & accept));
  assign done     = (head_pop && head_last) ? route : '0;

  assign err_id_invalid = head_pop && !valid_prefix;
  assign err_unexpected = head_pop && valid_prefix && !expected;
  assign err_id         = head_id;

  if (R_BUF_DEPTH > 0) begin : gen_buffered
    for (genvar i = 0; i < N; i++) begin : gen_mgr
      // The level is not needed: accept is the buffer's push_ready.
      /* verilator lint_off PINCONNECTEMPTY */
      msch_fifo #(.WIDTH(BEAT_W), .DEPTH(R_BUF_DEPTH)) u_rbuf (
        .aclk, .aresetn,
        .push_valid(route[i] && accept[i]), .push_ready(accept[i]),
        .push_data({head_id[S_ID_WIDTH-1:0], head_data, head_resp, head_last}),
        .pop_valid(s_rvalid[i]), .pop_ready(s_rready[i]),
        .pop_data({s_rid[i], s_rdata[i], s_rresp[i], s_rlast[i]}),
        .level()
      );
      /* verilator lint_on PINCONNECTEMPTY */
    end
  end else begin : gen_cut_through
    // The skid head is shown only to its own manager and leaves when that
    // manager takes it. A slow manager stalls every manager's reads (FR-20).
    for (genvar i = 0; i < N; i++) begin : gen_mgr
      assign s_rvalid[i] = route[i];
      assign accept[i]   = s_rready[i];
      assign s_rid[i]    = head_id[S_ID_WIDTH-1:0];
      assign s_rdata[i]  = head_data;
      assign s_rresp[i]  = head_resp;
      assign s_rlast[i]  = head_last;
    end
  end

  assign deliver   = s_rvalid & s_rready & s_rlast;
  assign skid_busy = head_valid;

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_rresp_route_onehot: assert ($onehot0(route));
      a_rresp_drop_unexp:   assert (!(head_pop && !expected) || route == '0);
    end
  end
`endif

endmodule
