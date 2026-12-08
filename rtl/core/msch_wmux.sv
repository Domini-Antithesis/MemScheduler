// Copyright (c) 2026 The MemScheduler authors
//
// msch_wmux: the downstream write-data path. Every AW commit pushes a token
// {owner, AWLEN} into the write-order FIFO in the same edge, so W data can
// flow before the AW is accepted downstream (FR-6). The token at the head
// owns the W channel until its last beat (burst lock). Downstream WLAST is
// generated from AWLEN; a manager's own WLAST is only compared (FR-7). A
// two-entry output buffer keeps downstream WREADY away from the W FIFOs.
// Requirements: FR-5, FR-6, FR-7, FR-12, NFR-3, NFR-10

module msch_wmux #(
  parameter int unsigned N                  = 4,
  parameter int unsigned DATA_WIDTH         = 128,
  parameter int unsigned MAX_WR_OUTSTANDING = 8,
  localparam int unsigned IDX_W  = msch_pkg::idx_width(N),
  localparam int unsigned STRB_W = DATA_WIDTH / 8,
  localparam int unsigned LEN_W  = msch_pkg::AXI_LEN_W
) (
  input  logic                           aclk,
  input  logic                           aresetn,

  // A write commit: its owner and AWLEN.
  input  logic                           token_push,
  input  logic [IDX_W-1:0]               token_owner,
  input  logic [LEN_W-1:0]               token_len,

  // The head beat of every manager's W FIFO.
  input  logic [N-1:0]                   wf_valid,
  input  logic [N-1:0][DATA_WIDTH-1:0]   wf_data,
  input  logic [N-1:0][STRB_W-1:0]       wf_strb,
  input  logic [N-1:0]                   wf_last,
  output logic [N-1:0]                   wf_pop,

  output logic                           m_wvalid,
  input  logic                           m_wready,
  output logic [DATA_WIDTH-1:0]          m_wdata,
  output logic [STRB_W-1:0]              m_wstrb,
  output logic                           m_wlast,

  output logic                           wlast_mismatch,   // pulse (FR-7, FR-21)
  output logic [IDX_W-1:0]               wlast_mismatch_mgr,

  // The W channel waits for the owner's data: counted as
  // W_HOL_STALL by telemetry.
  output logic                           hol_stall
);

  // Can never overflow: every token holds a B slot.
  localparam int unsigned WORDER_DEPTH = N * MAX_WR_OUTSTANDING;
  localparam int unsigned SKID_DEPTH   = 2;

  logic                    order_space;
  logic                    active;            // a token is at the head
  logic [IDX_W-1:0]        owner;
  logic [LEN_W-1:0]        len;
  logic [LEN_W-1:0]        beat_q;            // beats of the head burst already taken
  logic                    gen_wlast;
  logic                    skid_space;
  logic                    take;              // a beat moves into the output buffer

  // The level is not needed: a token is pushed only when the queue has space.
  /* verilator lint_off PINCONNECTEMPTY */
  msch_fifo #(.WIDTH(IDX_W + LEN_W), .DEPTH(WORDER_DEPTH)) u_order (
    .aclk, .aresetn,
    .push_valid(token_push && order_space), .push_ready(order_space),
    .push_data({token_owner, token_len}),
    .pop_valid(active), .pop_ready(take && gen_wlast), .pop_data({owner, len}),
    .level()
  );
  /* verilator lint_on PINCONNECTEMPTY */

  assign gen_wlast = (beat_q == len);
  assign take      = active && wf_valid[owner] && skid_space;

  always_comb begin
    wf_pop        = '0;
    wf_pop[owner] = take;
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      beat_q <= '0;
    end else if (take) begin
      beat_q <= gen_wlast ? '0 : beat_q + 1'b1;
    end
  end

  // The level is not needed: a beat moves in only when the buffer has space.
  /* verilator lint_off PINCONNECTEMPTY */
  msch_fifo #(.WIDTH(DATA_WIDTH + STRB_W + 1), .DEPTH(SKID_DEPTH)) u_out (
    .aclk, .aresetn,
    .push_valid(take),     .push_ready(skid_space),
    .push_data({wf_data[owner], wf_strb[owner], gen_wlast}),
    .pop_valid(m_wvalid),  .pop_ready(m_wready), .pop_data({m_wdata, m_wstrb, m_wlast}),
    .level()
  );
  /* verilator lint_on PINCONNECTEMPTY */

  assign wlast_mismatch     = take && (wf_last[owner] != gen_wlast);
  assign wlast_mismatch_mgr = owner;
  assign hol_stall          = active && !wf_valid[owner] && skid_space;

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_wmux_order_space: assert (!token_push || order_space);
      a_wmux_beat_bound:  assert (!active || beat_q <= len);
      a_wmux_idle_beat:   assert (active || beat_q == '0);
      a_wmux_owner_range: assert (!active || 32'(owner) < N);
    end
  end
`endif

endmodule
