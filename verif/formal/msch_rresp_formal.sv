// Copyright (c) 2026 The MemScheduler authors
//
// msch_rresp_formal: proof harness for the routing part of F-RSP on read
// data. The solver drives every input, `pending` included, and chooses,
// through `track`, one beat accepted downstream to follow. The harness counts
// the beats ahead of it, first in the skid buffer, then (buffered mode) in its
// manager's buffer. It leaves the skid buffer at its turn, when it is dropped
// or its manager has room for it (buffered) or takes it (cut-through), and is:
//   - dropped, with the error flag for an invalid prefix or an unexpected
//     beat and its ID, when no manager expects it (RSP-4);
//   - otherwise routed to the manager its prefix names and to no other
//     (RSP-1), and delivered there with the upstream ID, data, response and
//     RLAST unchanged after exactly the beats that were ahead of it (RSP-5).
// Because the solver may pick any beat, this holds for all of them.
// Requirements: FR-4, FR-8, FR-23

module msch_rresp_formal #(
  parameter int unsigned N           = 3,
  parameter int unsigned S_ID_WIDTH  = 1,
  parameter int unsigned DATA_WIDTH  = 4,
  parameter int unsigned R_BUF_DEPTH = 2,
  localparam int unsigned IDX_W  = msch_pkg::idx_width(N),
  localparam int unsigned M_ID_W = S_ID_WIDTH + IDX_W,
  localparam int unsigned RESP_W = msch_pkg::AXI_RESP_W
) (
  input logic                  aclk,
  input logic                  aresetn,
  input logic                  m_rvalid,
  input logic [M_ID_W-1:0]     m_rid,
  input logic [DATA_WIDTH-1:0] m_rdata,
  input logic [RESP_W-1:0]     m_rresp,
  input logic                  m_rlast,
  input logic [N-1:0]          pending,
  input logic [N-1:0]          s_rready,
  input logic                  track
);

  localparam bit          BUFFERED = (R_BUF_DEPTH > 0);
  localparam int unsigned SKID     = 2;
  localparam int unsigned BUF      = BUFFERED ? R_BUF_DEPTH : 1;
  localparam int unsigned BEAT_W   = S_ID_WIDTH + DATA_WIDTH + RESP_W + 1;

  logic                              m_rready, err_id_invalid, err_unexpected;
  logic [M_ID_W-1:0]                 err_id;
  logic [N-1:0]                      done, s_rvalid, s_rlast, deliver;
  logic [N-1:0][S_ID_WIDTH-1:0]      s_rid;
  logic [N-1:0][DATA_WIDTH-1:0]      s_rdata;
  logic [N-1:0][RESP_W-1:0]          s_rresp;

  msch_rresp #(.N(N), .S_ID_WIDTH(S_ID_WIDTH), .DATA_WIDTH(DATA_WIDTH), .R_BUF_DEPTH(R_BUF_DEPTH)) dut (
    .aclk, .aresetn,
    .m_rvalid, .m_rready, .m_rid, .m_rdata, .m_rresp, .m_rlast,
    .pending, .done,
    .s_rvalid, .s_rready, .s_rid, .s_rdata, .s_rresp, .s_rlast, .deliver,
    .err_id_invalid, .err_unexpected, .err_id
  );

  logic first_q = 1'b1;
  always_ff @(posedge aclk) first_q <= 1'b0;

  // ----- The tracked beat

  typedef enum logic [1:0] {IDLE, IN_SKID, IN_BUF} stage_t;
  stage_t                stage_q;
  logic [M_ID_W-1:0]     t_id_q;
  logic [DATA_WIDTH-1:0] t_data_q;
  logic [RESP_W-1:0]     t_resp_q;
  logic                  t_last_q;
  int unsigned           ahead_q;

  logic [IDX_W-1:0] t_mgr;
  logic             t_valid_prefix, t_expected;
  assign t_mgr          = t_id_q[M_ID_W-1:S_ID_WIDTH];
  assign t_valid_prefix = 32'(t_mgr) < N;
  // From the beat and `pending` alone, not from the design's own decode.
  assign t_expected     = t_valid_prefix && pending[t_mgr];

  logic [BEAT_W-1:0] t_beat;  // as the manager's buffer stores it
  assign t_beat = {t_id_q[S_ID_WIDTH-1:0], t_data_q, t_resp_q, t_last_q};

  // The manager buffers, by manager, for the harness.
  int unsigned       buf_level [N];
  logic [BEAT_W-1:0] buf_stored [N];  // the entry `ahead_q` places behind the head
  logic [N-1:0]      buf_pop;
  assign buf_pop = s_rvalid & s_rready;

  if (BUFFERED) begin : gen_buf
    for (genvar i = 0; i < N; i++) begin : gen_mgr
      assign buf_level[i]  = 32'(dut.gen_buffered.gen_mgr[i].u_rbuf.level_q);
      assign buf_stored[i] = dut.gen_buffered.gen_mgr[i].u_rbuf.mem_q[
        (32'(dut.gen_buffered.gen_mgr[i].u_rbuf.rd_idx_q) + ahead_q) % BUF];
    end
  end else begin : gen_no_buf
    for (genvar i = 0; i < N; i++) begin : gen_mgr
      assign buf_level[i]  = 0;
      assign buf_stored[i] = '0;
    end
  end

  logic skid_push;
  assign skid_push = m_rvalid && m_rready;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      stage_q <= IDLE;
    end else begin
      unique case (stage_q)
        IDLE: if (skid_push && track) begin
          stage_q  <= IN_SKID;
          t_id_q   <= m_rid;
          t_data_q <= m_rdata;
          t_resp_q <= m_rresp;
          t_last_q <= m_rlast;
          ahead_q  <= 32'(dut.u_skid.level_q) - 32'(dut.head_pop);
        end
        IN_SKID: if (dut.head_pop) begin
          if (ahead_q != 0) begin
            ahead_q <= ahead_q - 1;
          end else if (t_expected && BUFFERED) begin
            stage_q <= IN_BUF;
            ahead_q <= buf_level[t_mgr] - 32'(buf_pop[t_mgr]);
          end else begin
            stage_q <= IDLE;  // dropped, or delivered in cut-through mode
          end
        end
        IN_BUF: if (buf_pop[t_mgr]) begin
          if (ahead_q != 0) ahead_q <= ahead_q - 1;
          else              stage_q <= IDLE;
        end
        default: stage_q <= IDLE;
      endcase
    end
  end

  always_ff @(posedge aclk) begin
    if (first_q) begin
      m_start_in_reset: assume (!aresetn);
    end
    if (aresetn) begin
      // Nothing is ever routed except to the manager the prefix names.
      a_route_named: assert ((dut.route & ~(N'(dut.head_valid) << dut.prefix)) == '0);

      if (stage_q == IN_SKID) begin
        a_skid_held: assert (ahead_q < 32'(dut.u_skid.level_q));
        if (ahead_q != 0) begin
          a_skid_stored: assert (dut.u_skid.mem_q[(32'(dut.u_skid.rd_idx_q) + ahead_q) % SKID]
                                 == {t_id_q, t_data_q, t_resp_q, t_last_q});
        end else begin
          a_skid_head: assert (dut.head_valid && dut.head_id == t_id_q && dut.head_data == t_data_q
                               && dut.head_resp == t_resp_q && dut.head_last == t_last_q);
          // It leaves only when dropped or when its manager takes it.
          a_skid_leave: assert (dut.head_pop == (!t_expected || (BUFFERED ? buf_level[t_mgr] < BUF
                                                                          : s_rready[t_mgr])));
          if (dut.head_pop && !t_expected) begin
            // RSP-4: dropped, reported with its ID, sent nowhere.
            a_drop_flag: assert (t_valid_prefix ? err_unexpected && !err_id_invalid
                                                : err_id_invalid && !err_unexpected);
            a_drop_id:   assert (err_id == t_id_q);
            a_drop_none: assert (dut.route == '0 && done == '0);
          end
          if (dut.head_pop && t_expected) begin
            // RSP-1: routed to its manager only; RLAST completes it there.
            a_route_own:  assert (dut.route == N'(1) << t_mgr);
            a_route_done: assert (done == (t_last_q ? N'(1) << t_mgr : '0));
            a_no_error:   assert (!err_unexpected && !err_id_invalid);
            if (!BUFFERED) begin
              a_cut_deliver: assert (s_rvalid == N'(1) << t_mgr && s_rready[t_mgr]
                                     && {s_rid[t_mgr], s_rdata[t_mgr], s_rresp[t_mgr], s_rlast[t_mgr]}
                                        == t_beat);
            end
          end
        end
      end

      // The harness itself: a buffered beat names a manager; cut-through buffers nothing.
      a_stage_range: assert (stage_q != IN_BUF || (BUFFERED && t_valid_prefix));
      a_stage_known: assert (stage_q inside {IDLE, IN_SKID, IN_BUF});

      if (stage_q == IN_BUF) begin
        a_buf_held: assert (ahead_q < buf_level[t_mgr]);
        if (ahead_q != 0) begin
          a_buf_stored: assert (buf_stored[t_mgr] == t_beat);
        end else begin
          // RSP-1, RSP-5: at the head of its own manager's buffer, unchanged.
          a_buf_head: assert (s_rvalid[t_mgr]
                              && {s_rid[t_mgr], s_rdata[t_mgr], s_rresp[t_mgr], s_rlast[t_mgr]}
                                 == t_beat);
        end
      end
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_dropped_invalid:    cover (stage_q == IN_SKID && ahead_q == 0 && dut.head_pop && !t_valid_prefix);
      c_dropped_unexpected: cover (stage_q == IN_SKID && ahead_q == 0 && dut.head_pop && t_valid_prefix
                                   && !t_expected);
      c_delivered:          cover (stage_q == (BUFFERED ? IN_BUF : IN_SKID) && ahead_q == 0
                                   && buf_pop[t_mgr] && (BUFFERED || dut.head_pop));
      c_waited:             cover (stage_q == IN_SKID && ahead_q == 1);
    end
  end

endmodule
