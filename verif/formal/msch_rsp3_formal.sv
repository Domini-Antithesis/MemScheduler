// Copyright (c) 2026 The MemScheduler authors
//
// msch_rsp3_formal: RSP-3 of F-RSP, proved with the regulators. msch_bresp
// with one write regulator per manager, wired as in msch_core: `pending` is
// O ≠ 0, the bresp's done and deliver close the regulator's count and slot.
// The solver drives every input: any downstream B, with any ID (prefix 3
// names no manager), any upstream BREADY, any configuration, and commits
// wherever the regulator allows one. Then the B buffer always has space for
// an expected response (RSP-3, asserted inside msch_bresp), because a slot is
// taken at commit and returned at delivery: K + O + level = MAX per manager.
// Requirements: FR-18

module msch_rsp3_formal
  import msch_pkg::*;
#(
  parameter int unsigned N                  = 3,
  parameter int unsigned S_ID_WIDTH         = 1,
  parameter int unsigned MAX_WR_OUTSTANDING = 2,
  localparam int unsigned IDX_W  = idx_width(N),
  localparam int unsigned M_ID_W = S_ID_WIDTH + IDX_W,
  localparam int unsigned RESP_W = AXI_RESP_W,
  localparam int unsigned CNT_W  = count_width(MAX_WR_OUTSTANDING)
) (
  input logic                  aclk,
  input logic                  aresetn,
  input logic                  m_bvalid,
  input logic [M_ID_W-1:0]     m_bid,
  input logic [RESP_W-1:0]     m_bresp,
  input logic [N-1:0]          s_bready,
  input logic [N-1:0][7:0]     limit,
  input logic [N-1:0]          head_valid,
  input logic [N-1:0]          gate_ok,
  input logic [N-1:0]          can_commit,
  input logic [N-1:0]          commit
);

  logic                         m_bready, err_id_invalid, err_unexpected;
  logic [M_ID_W-1:0]            err_id;
  logic [N-1:0]                 pending, done, deliver, s_bvalid, eligible;
  logic [N-1:0][S_ID_WIDTH-1:0] s_bid;
  logic [N-1:0][RESP_W-1:0]     s_bresp;
  logic [N-1:0][CNT_W-1:0]      outstanding;

  msch_bresp #(.N(N), .S_ID_WIDTH(S_ID_WIDTH), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING)) dut (
    .aclk, .aresetn,
    .m_bvalid, .m_bready, .m_bid, .m_bresp,
    .pending, .done,
    .s_bvalid, .s_bready, .s_bid, .s_bresp, .deliver,
    .err_id_invalid, .err_unexpected, .err_id
  );

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    logic signed [TB_W-1:0] tb_level;
    stall_e                 stall, wait_cause;

    msch_regulator #(.WRITE(1'b1), .MAX_OUTSTANDING(MAX_WR_OUTSTANDING), .R_BUF_DEPTH(0),
                     .BYTES_W(2)) u_reg (
      .aclk, .aresetn,
      .cfg('{limit: limit[i], tb_en: 1'b0, tb_rate: '0, tb_cap: '0}), .tick(1'b0),
      .head_valid(head_valid[i]), .head_beats(BEATS_W'(1)), .head_bytes(2'd1),
      .gate_ok(gate_ok[i]), .can_commit(can_commit[i]), .commit(commit[i]),
      .done(done[i]), .deliver(deliver[i]), .deliver_beat(1'b0),
      .eligible(eligible[i]), .outstanding(outstanding[i]), .tb_level, .stall, .wait_cause
    );

    assign pending[i] = (outstanding[i] != '0);
  end

  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      m_commit: assume ((commit & ~(eligible & can_commit)) == '0);
    end
  end

  for (genvar i = 0; i < N; i++) begin : gen_check
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        // Slots, outstanding writes and buffered responses add up to MAX.
        a_slots: assert (32'(gen_mgr[i].u_reg.gen_b_slots.k_q) + 32'(outstanding[i])
                         + 32'(dut.gen_mgr[i].u_bbuf.level_q) == MAX_WR_OUTSTANDING);
      end
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_buffer_full: cover (dut.gen_mgr[0].u_bbuf.level_q == CNT_W'(MAX_WR_OUTSTANDING));
      c_full_and_b:  cover (dut.gen_mgr[1].u_bbuf.level_q == CNT_W'(MAX_WR_OUTSTANDING - 1)
                            && done[1]);
    end
  end

endmodule
