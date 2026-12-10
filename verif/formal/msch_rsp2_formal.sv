// Copyright (c) 2026 The MemScheduler authors
//
// msch_rsp2_formal: RSP-2 of F-RSP, proved with the regulators. msch_rresp in
// buffered mode with one read regulator (R credits) per manager, wired as in
// msch_core: `pending` is O ≠ 0, the rresp's done closes the count, and each
// beat and RLAST delivered upstream returns credit. The solver commits
// bursts of 1 to MAX_BEATS beats wherever the regulator allows (beats > D are
// oversized), holds RREADY as it likes, and plays a legal downstream: for
// each manager only beats of its committed bursts, in commit order, with RLAST
// on each burst's last beat; managers interleave freely. (Invalid prefixes
// and unexpected beats are RSP-4, proved on msch_rresp alone.)
// The harness shadows the skid stage with each beat's manager, RLAST and
// whether its burst is normal (beats ≤ D), and proves:
//   - RSP-2: at the head of the skid stage, an expected beat of a normal
//     burst is always taken, so the manager buffer never overflows and a
//     manager that holds RREADY low never stalls downstream R for it;
//   - the accounting behind it: per manager, outside an oversized burst,
//     credits + buffered beats + beats in the skid stage + beats not yet sent
//     = D; during one, no normal burst is open and the credits are 0;
//   - O = bursts not fully sent + their RLASTs still in the skid stage.
// Requirements: FR-19

module msch_rsp2_formal
  import msch_pkg::*;
#(
  parameter int unsigned N                  = 2,
  parameter int unsigned S_ID_WIDTH         = 1,
  parameter int unsigned DATA_WIDTH         = 1,
  parameter int unsigned R_BUF_DEPTH        = 2,
  parameter int unsigned MAX_RD_OUTSTANDING = 2,
  parameter int unsigned MAX_BEATS          = 3,
  localparam int unsigned IDX_W  = idx_width(N),
  localparam int unsigned M_ID_W = S_ID_WIDTH + IDX_W,
  localparam int unsigned RESP_W = AXI_RESP_W,
  localparam int unsigned CNT_W  = count_width(MAX_RD_OUTSTANDING),
  localparam int unsigned D      = R_BUF_DEPTH
) (
  input logic                         aclk,
  input logic                         aresetn,
  input logic                         m_rvalid,
  input logic [M_ID_W-1:0]            m_rid,
  input logic [DATA_WIDTH-1:0]        m_rdata,
  input logic [RESP_W-1:0]            m_rresp,
  input logic                         m_rlast,
  input logic [N-1:0]                 s_rready,
  input logic [N-1:0][7:0]            limit,
  input logic [N-1:0]                 head_valid,
  input logic [N-1:0][BEATS_W-1:0]    head_beats,
  input logic [N-1:0]                 can_commit,
  input logic [N-1:0]                 commit
);

  logic                         m_rready, err_id_invalid, err_unexpected, skid_busy;
  logic [M_ID_W-1:0]            err_id;
  logic [N-1:0]                 pending, done, deliver, s_rvalid, s_rlast, eligible;
  logic [N-1:0][S_ID_WIDTH-1:0] s_rid;
  logic [N-1:0][DATA_WIDTH-1:0] s_rdata;
  logic [N-1:0][RESP_W-1:0]     s_rresp;
  logic [N-1:0][CNT_W-1:0]      outstanding;

  msch_rresp #(.N(N), .S_ID_WIDTH(S_ID_WIDTH), .DATA_WIDTH(DATA_WIDTH), .R_BUF_DEPTH(D)) dut (
    .aclk, .aresetn,
    .m_rvalid, .m_rready, .m_rid, .m_rdata, .m_rresp, .m_rlast,
    .pending, .done,
    .s_rvalid, .s_rready, .s_rid, .s_rdata, .s_rresp, .s_rlast, .deliver,
    .err_id_invalid, .err_unexpected, .err_id, .skid_busy
  );

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    logic signed [TB_W-1:0] tb_level;
    stall_e                 stall, wait_cause;

    msch_regulator #(.WRITE(1'b0), .MAX_OUTSTANDING(MAX_RD_OUTSTANDING), .R_BUF_DEPTH(D),
                     .BYTES_W(2)) u_reg (
      .aclk, .aresetn,
      .cfg('{limit: limit[i], tb_en: 1'b0, tb_rate: '0, tb_cap: '0}), .tick(1'b0),
      .head_valid(head_valid[i]), .head_beats(head_beats[i]), .head_bytes(2'd1),
      .gate_ok(1'b1), .can_commit(can_commit[i]), .commit(commit[i]),
      .done(done[i]), .deliver(deliver[i]), .deliver_beat(s_rvalid[i] && s_rready[i]),
      .eligible(eligible[i]), .outstanding(outstanding[i]), .tb_level, .stall, .wait_cause
    );

    assign pending[i] = (outstanding[i] != '0);
  end

  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;

  // ----- The downstream's view: per manager, bursts committed and not fully sent

  localparam int unsigned Q = MAX_RD_OUTSTANDING;

  logic [N-1:0][Q-1:0][BEATS_W-1:0] q_len;   // entry 0 is the oldest
  int unsigned                      q_cnt  [N];
  int unsigned                      sent   [N];  // beats of the oldest already sent

  logic [IDX_W-1:0] r_mgr;
  logic             r_hs;
  assign r_mgr = m_rid[M_ID_W-1:S_ID_WIDTH];
  assign r_hs  = m_rvalid && m_rready;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      for (int i = 0; i < N; i++) begin
        q_cnt[i] <= 0;
        sent[i]  <= 0;
      end
    end else begin
      for (int i = 0; i < N; i++) begin
        automatic int unsigned cnt = q_cnt[i];
        automatic logic [Q-1:0][BEATS_W-1:0] len = q_len[i];
        if (r_hs && 32'(r_mgr) == i) begin
          if (m_rlast) begin
            for (int j = 0; j < Q - 1; j++) len[j] = len[j + 1];
            cnt = cnt - 1;
            sent[i] <= 0;
          end else begin
            sent[i] <= sent[i] + 1;
          end
        end
        if (commit[i]) begin
          len[cnt] = head_beats[i];
          cnt = cnt + 1;
        end
        q_len[i] <= len;
        q_cnt[i] <= cnt;
      end
    end
  end

  // ----- Shadow of the two-entry skid stage: entry 0 is its head

  logic [1:0]            sh_valid;
  logic [1:0][IDX_W-1:0] sh_mgr;
  logic [1:0]            sh_normal, sh_last;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      sh_valid <= '0;
    end else begin
      automatic logic [1:0]            v = sh_valid;
      automatic logic [1:0][IDX_W-1:0] m = sh_mgr;
      automatic logic [1:0]            nrm = sh_normal, lst = sh_last;
      if (dut.head_pop) begin
        v   = {1'b0, v[1]};
        m   = {m[1], m[1]};
        nrm = {1'b0, nrm[1]};
        lst = {1'b0, lst[1]};
      end
      if (r_hs) begin
        automatic int k = v[0] ? 1 : 0;
        v[k]   = 1'b1;
        m[k]   = r_mgr;
        nrm[k] = 32'(q_len[r_mgr][0]) <= D;
        lst[k] = m_rlast;
      end
      sh_valid  <= v;
      sh_mgr    <= m;
      sh_normal <= nrm;
      sh_last   <= lst;
    end
  end

  // ----- Contract

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      m_commit: assume ((commit & ~(eligible & can_commit)) == '0);
      if (m_rvalid) begin
        // A legal downstream: the next beat of the manager's oldest burst.
        m_r_prefix: assume (32'(r_mgr) < N && q_cnt[r_mgr] != 0);
        m_r_last:   assume (m_rlast == (sent[r_mgr] + 1 == 32'(q_len[r_mgr][0])));
      end
    end
  end

  // ----- Properties

  // The skid stage's second entry, as stored: {ID, data, response, last}.
  logic [M_ID_W+DATA_WIDTH+RESP_W:0] skid_second;
  assign skid_second = dut.u_skid.mem_q[(32'(dut.u_skid.rd_idx_q) + 1) % 2];

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      // RSP-2.
      a_rsp2:       assert (!(sh_valid[0] && sh_normal[0]) || dut.head_pop);
      // The shadow follows the skid stage.
      a_sh_level:   assert (32'(dut.u_skid.level_q) == 32'(sh_valid[0]) + 32'(sh_valid[1]));
      a_sh_order:   assert (sh_valid[0] || !sh_valid[1]);
      a_sh_head:    assert (!sh_valid[0] || (dut.head_id[M_ID_W-1:S_ID_WIDTH] == sh_mgr[0]
                                             && dut.head_last == sh_last[0]));
      a_sh_second:  assert (!sh_valid[1]
                            || (skid_second[M_ID_W+DATA_WIDTH+RESP_W:S_ID_WIDTH+DATA_WIDTH+RESP_W+1]
                                == sh_mgr[1] && skid_second[0] == sh_last[1]));
      a_sh_routed:  assert (!sh_valid[0] || dut.route == N'(1) << sh_mgr[0]);
      // A beat that is not its burst's last has the rest of its burst behind
      // it: still to be sent, or its RLAST next in the skid stage.
      a_sh_rest0:   assert (!sh_valid[0] || sh_last[0] || q_cnt[sh_mgr[0]] != 0
                            || (sh_valid[1] && sh_mgr[1] == sh_mgr[0] && sh_last[1]));
      a_sh_rest1:   assert (!sh_valid[1] || sh_last[1] || q_cnt[sh_mgr[1]] != 0);
      a_sh_mgr:     assert ((!sh_valid[0] || 32'(sh_mgr[0]) < N)
                            && (!sh_valid[1] || 32'(sh_mgr[1]) < N));
    end
  end

  for (genvar i = 0; i < N; i++) begin : gen_check
    int unsigned open_beats, in_skid, ov_in_skid, lasts_in_skid, normal_open, lasts_in_buf;
    logic        lens_ok, last_inside;  // an RLAST below the youngest buffered beat
    always_comb begin
      lens_ok = 1'b1;
      for (int j = 0; j < Q; j++) begin
        if (j < q_cnt[i] && !(q_len[i][j] >= 1 && 32'(q_len[i][j]) <= MAX_BEATS)) lens_ok = 1'b0;
      end
      // RLASTs in the manager's buffer; the last bit is the entry's lowest.
      lasts_in_buf = 0;
      last_inside  = 1'b0;
      for (int k = 0; k < D; k++) begin
        if (k < 32'(dut.gen_buffered.gen_mgr[i].u_rbuf.level_q)) begin
          automatic logic last = dut.gen_buffered.gen_mgr[i].u_rbuf.mem_q[
            (32'(dut.gen_buffered.gen_mgr[i].u_rbuf.rd_idx_q) + k) % D][0];
          lasts_in_buf = lasts_in_buf + 32'(last);
          if (last && k + 1 < 32'(dut.gen_buffered.gen_mgr[i].u_rbuf.level_q)) begin
            last_inside = 1'b1;
          end
        end
      end

      open_beats  = 0;
      normal_open = 0;
      for (int j = 0; j < Q; j++) begin
        if (j < q_cnt[i] && 32'(q_len[i][j]) <= D) begin
          open_beats  = open_beats + 32'(q_len[i][j]);
          normal_open = normal_open + 1;
        end
      end
      if (q_cnt[i] != 0 && 32'(q_len[i][0]) <= D) open_beats = open_beats - sent[i];
      in_skid       = 0;
      ov_in_skid    = 0;
      lasts_in_skid = 0;
      for (int k = 0; k < 2; k++) begin
        if (sh_valid[k] && 32'(sh_mgr[k]) == i) begin
          in_skid       = in_skid + 32'(sh_normal[k]);
          ov_in_skid    = ov_in_skid + 32'(!sh_normal[k]);
          lasts_in_skid = lasts_in_skid + 32'(sh_last[k]);
        end
      end
    end

    always_ff @(posedge aclk) begin
      if (aresetn) begin
        m_beats:   assume (head_beats[i] >= 1 && 32'(head_beats[i]) <= MAX_BEATS);
        a_q_range: assert (q_cnt[i] <= Q && (q_cnt[i] == 0 ? sent[i] == 0
                                                           : sent[i] < 32'(q_len[i][0])));
        a_q_beats: assert (lens_ok);
        a_o_count: assert (32'(outstanding[i]) == q_cnt[i] + lasts_in_skid);
        if (gen_mgr[i].u_reg.gen_r_credits.x_q) begin
          // The oversized burst is the manager's only read, until its RLAST
          // is delivered: open, or its RLAST in the skid stage or buffer.
          a_x_alone:  assert (gen_mgr[i].u_reg.gen_r_credits.c_q == '0 && normal_open == 0
                              && in_skid == 0 && q_cnt[i] + lasts_in_skid + lasts_in_buf == 1
                              && !last_inside);
        end else begin
          a_credits:  assert (32'(gen_mgr[i].u_reg.gen_r_credits.c_q)
                              + 32'(dut.gen_buffered.gen_mgr[i].u_rbuf.level_q)
                              + in_skid + open_beats == D);
          a_all_normal: assert (normal_open == q_cnt[i] && ov_in_skid == 0);
        end
      end
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      // Isolation: manager 0's buffer is full and it holds RREADY low, while a
      // beat for manager 1 is taken at the head.
      c_isolated:        cover (32'(dut.gen_buffered.gen_mgr[0].u_rbuf.level_q) == D
                                && !s_rready[0] && sh_valid[0] && sh_normal[0]
                                && sh_mgr[0] == IDX_W'(1) && dut.head_pop);
      c_oversized_waits:        cover (sh_valid[0] && !sh_normal[0] && !dut.head_pop);
      c_both_managers:          cover (sh_valid[0] && sh_valid[1] && sh_mgr[0] != sh_mgr[1]);
    end
  end

endmodule
