// Copyright (c) 2026 The MemScheduler authors
//
// msch_core: connects the blocks below the register block.
// Upstream ports are packed arrays with one element per manager. This module
// alone defines the address descriptor; the queues and issue registers carry
// it as an opaque vector. Configuration comes from the register block, and
// live status and error events go back to it.
// Requirements: FR-1, FR-2, FR-3, FR-4, FR-5, FR-6, FR-7, FR-9, FR-10, FR-11, FR-12, FR-13, FR-14, FR-15, FR-17, FR-23, FR-24, FR-25

module msch_core
  import msch_pkg::*;
#(
  parameter int unsigned NUM_MANAGERS       = 4,
  parameter int unsigned ADDR_WIDTH         = 32,
  parameter int unsigned DATA_WIDTH         = 128,
  parameter int unsigned S_ID_WIDTH         = 4,
  parameter int unsigned AR_QUEUE_DEPTH     = 4,
  parameter int unsigned AW_QUEUE_DEPTH     = 4,
  parameter int unsigned W_FIFO_DEPTH       = 16,
  parameter int unsigned R_BUF_DEPTH        = 32,
  parameter int unsigned MAX_RD_OUTSTANDING = 8,
  parameter int unsigned MAX_WR_OUTSTANDING = 8,
  parameter bit          TELEMETRY_EN       = 1'b1,
  parameter int unsigned COUNTER_WIDTH      = 48,
  localparam int unsigned N      = NUM_MANAGERS,
  localparam int unsigned IDX_W  = idx_width(NUM_MANAGERS),
  localparam int unsigned M_ID_W = S_ID_WIDTH + IDX_W,
  localparam int unsigned STRB_W = DATA_WIDTH / 8
) (
  input  logic                                  aclk,
  input  logic                                  aresetn,

  // Upstream, one element per manager.
  input  logic [N-1:0][S_ID_WIDTH-1:0]          s_axi_awid,
  input  logic [N-1:0][ADDR_WIDTH-1:0]          s_axi_awaddr,
  input  logic [N-1:0][AXI_LEN_W-1:0]           s_axi_awlen,
  input  logic [N-1:0][AXI_SIZE_W-1:0]          s_axi_awsize,
  input  logic [N-1:0][AXI_BURST_W-1:0]         s_axi_awburst,
  input  logic [N-1:0]                          s_axi_awlock,
  input  logic [N-1:0][AXI_CACHE_W-1:0]         s_axi_awcache,
  input  logic [N-1:0][AXI_PROT_W-1:0]          s_axi_awprot,
  input  logic [N-1:0][AXI_QOS_W-1:0]           s_axi_awqos,
  input  logic [N-1:0]                          s_axi_awvalid,
  output logic [N-1:0]                          s_axi_awready,

  input  logic [N-1:0][DATA_WIDTH-1:0]          s_axi_wdata,
  input  logic [N-1:0][STRB_W-1:0]              s_axi_wstrb,
  input  logic [N-1:0]                          s_axi_wlast,
  input  logic [N-1:0]                          s_axi_wvalid,
  output logic [N-1:0]                          s_axi_wready,

  output logic [N-1:0][S_ID_WIDTH-1:0]          s_axi_bid,
  output logic [N-1:0][AXI_RESP_W-1:0]          s_axi_bresp,
  output logic [N-1:0]                          s_axi_bvalid,
  input  logic [N-1:0]                          s_axi_bready,

  input  logic [N-1:0][S_ID_WIDTH-1:0]          s_axi_arid,
  input  logic [N-1:0][ADDR_WIDTH-1:0]          s_axi_araddr,
  input  logic [N-1:0][AXI_LEN_W-1:0]           s_axi_arlen,
  input  logic [N-1:0][AXI_SIZE_W-1:0]          s_axi_arsize,
  input  logic [N-1:0][AXI_BURST_W-1:0]         s_axi_arburst,
  input  logic [N-1:0]                          s_axi_arlock,
  input  logic [N-1:0][AXI_CACHE_W-1:0]         s_axi_arcache,
  input  logic [N-1:0][AXI_PROT_W-1:0]          s_axi_arprot,
  input  logic [N-1:0][AXI_QOS_W-1:0]           s_axi_arqos,
  input  logic [N-1:0]                          s_axi_arvalid,
  output logic [N-1:0]                          s_axi_arready,

  output logic [N-1:0][S_ID_WIDTH-1:0]          s_axi_rid,
  output logic [N-1:0][DATA_WIDTH-1:0]          s_axi_rdata,
  output logic [N-1:0][AXI_RESP_W-1:0]          s_axi_rresp,
  output logic [N-1:0]                          s_axi_rlast,
  output logic [N-1:0]                          s_axi_rvalid,
  input  logic [N-1:0]                          s_axi_rready,

  // Downstream.
  output logic [M_ID_W-1:0]                     m_axi_awid,
  output logic [ADDR_WIDTH-1:0]                 m_axi_awaddr,
  output logic [AXI_LEN_W-1:0]                  m_axi_awlen,
  output logic [AXI_SIZE_W-1:0]                 m_axi_awsize,
  output logic [AXI_BURST_W-1:0]                m_axi_awburst,
  output logic                                  m_axi_awlock,
  output logic [AXI_CACHE_W-1:0]                m_axi_awcache,
  output logic [AXI_PROT_W-1:0]                 m_axi_awprot,
  output logic [AXI_QOS_W-1:0]                  m_axi_awqos,
  output logic                                  m_axi_awvalid,
  input  logic                                  m_axi_awready,

  output logic [DATA_WIDTH-1:0]                 m_axi_wdata,
  output logic [STRB_W-1:0]                     m_axi_wstrb,
  output logic                                  m_axi_wlast,
  output logic                                  m_axi_wvalid,
  input  logic                                  m_axi_wready,

  input  logic [M_ID_W-1:0]                     m_axi_bid,
  input  logic [AXI_RESP_W-1:0]                 m_axi_bresp,
  input  logic                                  m_axi_bvalid,
  output logic                                  m_axi_bready,

  output logic [M_ID_W-1:0]                     m_axi_arid,
  output logic [ADDR_WIDTH-1:0]                 m_axi_araddr,
  output logic [AXI_LEN_W-1:0]                  m_axi_arlen,
  output logic [AXI_SIZE_W-1:0]                 m_axi_arsize,
  output logic [AXI_BURST_W-1:0]                m_axi_arburst,
  output logic                                  m_axi_arlock,
  output logic [AXI_CACHE_W-1:0]                m_axi_arcache,
  output logic [AXI_PROT_W-1:0]                 m_axi_arprot,
  output logic [AXI_QOS_W-1:0]                  m_axi_arqos,
  output logic                                  m_axi_arvalid,
  input  logic                                  m_axi_arready,

  input  logic [M_ID_W-1:0]                     m_axi_rid,
  input  logic [DATA_WIDTH-1:0]                 m_axi_rdata,
  input  logic [AXI_RESP_W-1:0]                 m_axi_rresp,
  input  logic                                  m_axi_rlast,
  input  logic                                  m_axi_rvalid,
  output logic                                  m_axi_rready,

  // Register block: configuration in; live status and error events out.
  input  glb_cfg_t                              glb_cfg,
  input  mgr_cfg_t [N-1:0]                      mgr_cfg,
  output mgr_status_t [N-1:0]                   mgr_status,
  output logic                                  idle,
  output err_events_t                           err,

  // Telemetry: commands in, snapshots out, the per-manager
  // counters through a read port (rd_data in the cycle after rd_en). All
  // zero, and never busy, without telemetry.
  input  logic                                              tel_snapshot,
  input  logic                                              tel_clear,
  output logic                                              tel_busy,
  input  logic                                              tel_rd_en,
  input  logic [tel_index_width(N)-1:0]                     tel_rd_index,
  output logic [COUNTER_WIDTH-1:0]                          tel_rd_data,
  output logic [N-1:0][1:0][HEAD_WAIT_W-1:0]                tel_wait_max,
  output logic [COUNTER_WIDTH-1:0]                          tel_cycles,
  output logic [COUNTER_WIDTH-1:0]                          tel_w_hol
);

  // The address descriptor: every request attribute, forwarded unchanged (FR-2).
  typedef struct packed {
    logic [ADDR_WIDTH-1:0]  addr;
    logic [S_ID_WIDTH-1:0]  id;
    logic [AXI_LEN_W-1:0]   len;
    logic [AXI_SIZE_W-1:0]  size;
    logic [AXI_BURST_W-1:0] burst;
    logic                   lock;
    logic [AXI_CACHE_W-1:0] cache;
    logic [AXI_PROT_W-1:0]  prot;
    logic [AXI_QOS_W-1:0]   qos;
  } ax_desc_t;

  localparam int unsigned DESC_W = $bits(ax_desc_t);

  // Request size in bytes. AxSIZE is clamped to the bus width so
  // that accounting stays bounded even for an illegal request.
  localparam int unsigned DB       = DATA_WIDTH / 8;
  localparam int unsigned SIZE_MAX = $clog2(DB);
  localparam int unsigned BYTES_W  = $clog2(256 * DB) + 1;

  function automatic logic [BEATS_W-1:0] request_beats(input logic [AXI_LEN_W-1:0] len);
    return BEATS_W'(len) + 1'b1;
  endfunction

  // x << min(size, SIZE_MAX), the size clamped to the bus width. Written as
  // a choice among constant shifts, not a shift by a variable: a
  // manager's request size is used only when it is granted, and a sharing
  // pass would otherwise merge the managers' shifters behind the grant.
  function automatic logic [BYTES_W-1:0] shift_by_size(input logic [BYTES_W-1:0]    x,
                                                        input logic [AXI_SIZE_W-1:0] size);
    logic [BYTES_W-1:0] shifted;
    shifted = x;
    for (int unsigned k = 1; k <= SIZE_MAX; k++) begin
      if (32'(size) >= k) shifted = x << k;
    end
    return shifted;
  endfunction

  function automatic logic [BYTES_W-1:0] request_bytes(input logic [BEATS_W-1:0]    beats,
                                                        input logic [AXI_SIZE_W-1:0] size);
    return shift_by_size(BYTES_W'(beats), size);
  endfunction

  // A queue entry: the descriptor with its beat count and size in bytes,
  // computed as the request enters, so that only flip-flops precede
  // the comparisons and the arithmetic made with the head.
  typedef struct packed {
    ax_desc_t           desc;
    logic [BEATS_W-1:0] beats;
    logic [BYTES_W-1:0] bytes;
  } q_entry_t;

  localparam int unsigned ENTRY_W = $bits(q_entry_t);

  // Pass increments come from msch_pass_inc, one per manager and
  // direction.
  localparam int unsigned PASS_W = pass_width(DB);
  localparam int unsigned INC_W  = PASS_W - 1;

  q_entry_t [N-1:0]       ar_up, aw_up, ar_entry, aw_entry;
  ax_desc_t [N-1:0]       ar_head, aw_head, ar_issue_head, aw_issue_head;
  logic     [N-1:0][BEATS_W-1:0] ar_beats, aw_beats;
  ax_desc_t               ar_out, aw_out;
  logic     [IDX_W-1:0]   ar_out_mgr, aw_out_mgr;
  logic     [N-1:0]       ar_head_valid, aw_head_valid;
  logic     [N-1:0]       ar_eligible, aw_eligible, ar_grant, aw_grant;
  logic                   ar_can_commit, aw_can_commit;
  logic     [N-1:0]       rd_pending, wr_pending;
  logic     [N-1:0]       r_done, r_deliver, r_deliver_beat, b_done, b_deliver;
  logic     [N-1:0]       mgr_idle;
  logic                   rresp_skid_busy;
  logic     [IDX_W-1:0]   aw_winner;
  logic     [N-1:0][1:0]       mgr_level;
  logic     [N-1:0][INC_W-1:0] ar_inc, aw_inc;
  logic     [N-1:0][BYTES_W-1:0] ar_bytes, aw_bytes;
  stall_e   [N-1:0]       rd_stall, wr_stall, rd_wait, wr_wait;
  // The stall cause with the commit applied: the bench's coverage and its
  // telemetry reference read it; telemetry applies the commit itself.
  logic                   unused_stall;
  assign unused_stall = ^{rd_stall, wr_stall};

  // Every READY output is low while reset is applied. run_q
  // rises at the first edge at which aresetn is sampled high; READYs that
  // depend on it are still driven from flip-flops (NFR-10).
  logic run_q;
  always_ff @(posedge aclk) run_q <= aresetn;

  // Token-bucket refill timer: one tick every REG_PERIOD cycles, a
  // period of 0 behaving as 1. The tick is a register, tick = (count ≥
  // period − 1) computed a cycle ahead. Each bucket has its own copy of the
  // register, because the tick selects the rate at the start of the bucket's
  // arithmetic and one register driving every bucket would be slow to reach
  // them all. A period lowered below the count ticks on the next cycle.
  logic [15:0] tick_cnt_q, tick_cnt_d, period_m1;
  logic        tick, tick_next;
  (* keep *) logic [N-1:0] rd_tick, wr_tick;

  assign period_m1  = (glb_cfg.reg_period == '0) ? '0 : glb_cfg.reg_period - 1'b1;
  assign tick_cnt_d = tick ? '0 : tick_cnt_q + 1'b1;
  assign tick_next  = (tick_cnt_d >= period_m1);

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      tick_cnt_q <= '0;
      tick       <= 1'b0;
      rd_tick    <= '0;
      wr_tick    <= '0;
    end else begin
      tick_cnt_q <= tick_cnt_d;
      tick       <= tick_next;
      rd_tick    <= {N{tick_next}};
      wr_tick    <= {N{tick_next}};
    end
  end

  logic                   rresp_ready;
  logic                   r_id_invalid, r_unexpected, b_id_invalid, b_unexpected;
  logic                   wlast_mismatch, w_hol_stall;
  logic     [M_ID_W-1:0]  r_err_id, b_err_id;
  logic     [IDX_W-1:0]   wlast_mismatch_mgr;
  logic     [N-1:0]                 wf_valid, wf_last, wf_pop;
  logic     [N-1:0][DATA_WIDTH-1:0] wf_data;
  logic     [N-1:0][STRB_W-1:0]     wf_strb;

  // -------------------------------------------------------------------------
  // Per manager: queues, write data, regulators

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    logic [count_width(MAX_RD_OUTSTANDING)-1:0] rd_outstanding;
    logic [count_width(MAX_WR_OUTSTANDING)-1:0] wr_outstanding;
    logic [count_width(AR_QUEUE_DEPTH)-1:0]     ar_level;
    logic [count_width(AW_QUEUE_DEPTH)-1:0]     aw_level;
    logic [count_width(W_FIFO_DEPTH)-1:0]       w_level;
    logic                                        wbuf_ready, admit, aw_admit, wgate_ok;
    logic                                        w_data_ahead;
    logic signed [TB_W-1:0]                      rd_tb_level, wr_tb_level;

    assign ar_up[i] = '{
      desc: '{addr: s_axi_araddr[i], id: s_axi_arid[i], len: s_axi_arlen[i],
              size: s_axi_arsize[i], burst: s_axi_arburst[i], lock: s_axi_arlock[i],
              cache: s_axi_arcache[i], prot: s_axi_arprot[i], qos: s_axi_arqos[i]},
      beats: request_beats(s_axi_arlen[i]),
      bytes: request_bytes(request_beats(s_axi_arlen[i]), s_axi_arsize[i])
    };
    assign aw_up[i] = '{
      desc: '{addr: s_axi_awaddr[i], id: s_axi_awid[i], len: s_axi_awlen[i],
              size: s_axi_awsize[i], burst: s_axi_awburst[i], lock: s_axi_awlock[i],
              cache: s_axi_awcache[i], prot: s_axi_awprot[i], qos: s_axi_awqos[i]},
      beats: request_beats(s_axi_awlen[i]),
      bytes: request_bytes(request_beats(s_axi_awlen[i]), s_axi_awsize[i])
    };

    // Admission (FR-11): out of reset, and enabled globally and for this
    // manager. All three are registers, so AxREADY never depends on AxVALID.
    assign admit = run_q && glb_cfg.enable && mgr_cfg[i].enable;
    // With admission off, the AW whose data is already buffered may still
    // enter, so that the data drains; w_data_ahead is a register.
    assign aw_admit = admit || (run_q && w_data_ahead);

    msch_ingress #(.DEPTH(AR_QUEUE_DEPTH), .DESC_W(ENTRY_W)) u_ar_ingress (
      .aclk, .aresetn, .enable(admit),
      .up_valid(s_axi_arvalid[i]), .up_ready(s_axi_arready[i]), .up_desc(ar_up[i]),
      .head_valid(ar_head_valid[i]), .head_desc(ar_entry[i]), .commit(ar_grant[i]),
      .level(ar_level)
    );

    msch_ingress #(.DEPTH(AW_QUEUE_DEPTH), .DESC_W(ENTRY_W)) u_aw_ingress (
      .aclk, .aresetn, .enable(aw_admit),
      .up_valid(s_axi_awvalid[i]), .up_ready(s_axi_awready[i]), .up_desc(aw_up[i]),
      .head_valid(aw_head_valid[i]), .head_desc(aw_entry[i]), .commit(aw_grant[i]),
      .level(aw_level)
    );

    assign ar_head[i]  = ar_entry[i].desc;
    assign aw_head[i]  = aw_entry[i].desc;
    assign ar_beats[i] = ar_entry[i].beats;
    assign aw_beats[i] = aw_entry[i].beats;

`ifdef MSCH_ASSERTIONS
    // The counts stored with a head are those of its AxLEN and AxSIZE.
    always_ff @(posedge aclk) begin
      if (aresetn) begin
        a_core_ar_counts: assert (!ar_head_valid[i]
                                  || (ar_beats[i] == request_beats(ar_head[i].len)
                                      && ar_entry[i].bytes == request_bytes(ar_beats[i], ar_head[i].size)));
        a_core_aw_counts: assert (!aw_head_valid[i]
                                  || (aw_beats[i] == request_beats(aw_head[i].len)
                                      && aw_entry[i].bytes == request_bytes(aw_beats[i], aw_head[i].size)));
      end
    end
`endif

    // Write data for accepted AWs is taken whatever the admission enable, so
    // their writes drain; with admission off, data ahead of its AW waits.
    msch_wdata_buf #(
      .DEPTH(W_FIFO_DEPTH), .DATA_WIDTH(DATA_WIDTH), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING),
      .AW_QUEUE_DEPTH(AW_QUEUE_DEPTH)
    ) u_wdata_buf (
      .aclk, .aresetn,
      .up_wvalid(s_axi_wvalid[i] && run_q), .up_wready(wbuf_ready), .up_wdata(s_axi_wdata[i]),
      .up_wstrb(s_axi_wstrb[i]), .up_wlast(s_axi_wlast[i]),
      .head_valid(wf_valid[i]), .head_data(wf_data[i]), .head_strb(wf_strb[i]),
      .head_last(wf_last[i]), .pop(wf_pop[i]), .level(w_level),
      .admit, .aw_accept(s_axi_awvalid[i] && s_axi_awready[i]),
      .aw_accept_beats(request_beats(s_axi_awlen[i])), .data_ahead(w_data_ahead),
      .gate_en(mgr_cfg[i].wgate_en), .aw_beats(aw_beats[i]),
      .aw_commit(aw_grant[i]), .gate_ok(wgate_ok)
    );
    assign s_axi_wready[i] = wbuf_ready && run_q;

    msch_regulator #(
      .WRITE(1'b0), .MAX_OUTSTANDING(MAX_RD_OUTSTANDING), .R_BUF_DEPTH(R_BUF_DEPTH),
      .BYTES_W(BYTES_W)
    ) u_rd_regulator (
      .aclk, .aresetn, .cfg(mgr_cfg[i].rd), .tick(rd_tick[i]),
      .head_valid(ar_head_valid[i]), .head_beats(ar_beats[i]),
      .head_bytes(ar_bytes[i]), .gate_ok(1'b1),
      .can_commit(ar_can_commit), .commit(ar_grant[i]), .done(r_done[i]),
      .deliver(r_deliver[i]), .deliver_beat(r_deliver_beat[i]),
      .eligible(ar_eligible[i]), .outstanding(rd_outstanding), .tb_level(rd_tb_level),
      .stall(rd_stall[i]), .wait_cause(rd_wait[i])
    );

    msch_regulator #(
      .WRITE(1'b1), .MAX_OUTSTANDING(MAX_WR_OUTSTANDING), .R_BUF_DEPTH(0), .BYTES_W(BYTES_W)
    ) u_wr_regulator (
      .aclk, .aresetn, .cfg(mgr_cfg[i].wr), .tick(wr_tick[i]),
      .head_valid(aw_head_valid[i]), .head_beats(aw_beats[i]),
      .head_bytes(aw_bytes[i]), .gate_ok(wgate_ok),
      .can_commit(aw_can_commit), .commit(aw_grant[i]), .done(b_done[i]),
      .deliver(b_deliver[i]), .deliver_beat(1'b0),
      .eligible(aw_eligible[i]), .outstanding(wr_outstanding), .tb_level(wr_tb_level),
      .stall(wr_stall[i]), .wait_cause(wr_wait[i])
    );

    assign ar_bytes[i]       = ar_entry[i].bytes;
    assign aw_bytes[i]       = aw_entry[i].bytes;
    assign rd_pending[i]     = (rd_outstanding != '0);
    assign wr_pending[i]     = (wr_outstanding != '0);
    assign r_deliver_beat[i] = s_axi_rvalid[i] && s_axi_rready[i];

    // QoS override (FR-24), taken into the issue register at commit.
    always_comb begin
      ar_issue_head[i] = ar_head[i];
      aw_issue_head[i] = aw_head[i];
      if (mgr_cfg[i].qos_ovr_en) begin
        ar_issue_head[i].qos = mgr_cfg[i].qos_ovr_value;
        aw_issue_head[i].qos = mgr_cfg[i].qos_ovr_value;
      end
    end

    // Idle: nothing queued, buffered or outstanding for this manager. A
    // committed request stays outstanding until its response leaves the skid
    // stage (R) or arrives (B); the R and B buffers then show it until it is
    // delivered.
    assign mgr_idle[i] = (ar_level == '0) && (aw_level == '0) && (w_level == '0)
                      && !rd_pending[i] && !wr_pending[i]
                      && !s_axi_rvalid[i] && !s_axi_bvalid[i];

    assign mgr_status[i] = '{
      ar_level:       5'(ar_level),
      aw_level:       5'(aw_level),
      w_level:        9'(w_level),
      rd_outstanding: 8'(rd_outstanding),
      wr_outstanding: 8'(wr_outstanding),
      idle:           mgr_idle[i],
      rd_tb_level:    rd_tb_level,
      wr_tb_level:    wr_tb_level
    };

    // Arbitration: the level, and the pass increment of each head in
    // the direction's cost unit.
    assign mgr_level[i] = mgr_cfg[i].prio;
    msch_pass_inc #(.DATA_BYTES(DB)) u_ar_pass_inc (
      .unit(glb_cfg.rd_cost), .stride(mgr_cfg[i].stride), .beats(ar_beats[i]),
      .size(ar_head[i].size), .inc(ar_inc[i])
    );
    msch_pass_inc #(.DATA_BYTES(DB)) u_aw_pass_inc (
      .unit(glb_cfg.wr_cost), .stride(mgr_cfg[i].stride), .beats(aw_beats[i]),
      .size(aw_head[i].size), .inc(aw_inc[i])
    );
  end

  // Idle overall: every manager idle, and no dropped beat left in the R skid.
  assign idle = (&mgr_idle) && !rresp_skid_busy;

  // -------------------------------------------------------------------------
  // Arbitration and issue, independently per direction (FR-13)

  msch_arbiter #(.N(N), .PASS_W(PASS_W)) u_ar_arbiter (
    .aclk, .aresetn, .eligible(ar_eligible), .level(mgr_level), .inc(ar_inc),
    .can_commit(ar_can_commit), .grant(ar_grant)
  );

  msch_arbiter #(.N(N), .PASS_W(PASS_W)) u_aw_arbiter (
    .aclk, .aresetn, .eligible(aw_eligible), .level(mgr_level), .inc(aw_inc),
    .can_commit(aw_can_commit), .grant(aw_grant)
  );

  msch_issue #(.N(N), .DESC_W(DESC_W)) u_ar_issue (
    .aclk, .aresetn,
    .grant(ar_grant), .heads(ar_issue_head), .can_commit(ar_can_commit),
    .down_valid(m_axi_arvalid), .down_ready(m_axi_arready),
    .down_mgr(ar_out_mgr), .down_desc(ar_out)
  );

  msch_issue #(.N(N), .DESC_W(DESC_W)) u_aw_issue (
    .aclk, .aresetn,
    .grant(aw_grant), .heads(aw_issue_head), .can_commit(aw_can_commit),
    .down_valid(m_axi_awvalid), .down_ready(m_axi_awready),
    .down_mgr(aw_out_mgr), .down_desc(aw_out)
  );

  // Downstream ID = {manager, upstream ID} (FR-3). QoS is the
  // manager's, or its override (FR-24).
  assign m_axi_arid    = {ar_out_mgr, ar_out.id};
  assign m_axi_araddr  = ar_out.addr;
  assign m_axi_arlen   = ar_out.len;
  assign m_axi_arsize  = ar_out.size;
  assign m_axi_arburst = ar_out.burst;
  assign m_axi_arlock  = ar_out.lock;
  assign m_axi_arcache = ar_out.cache;
  assign m_axi_arprot  = ar_out.prot;
  assign m_axi_arqos   = ar_out.qos;

  assign m_axi_awid    = {aw_out_mgr, aw_out.id};
  assign m_axi_awaddr  = aw_out.addr;
  assign m_axi_awlen   = aw_out.len;
  assign m_axi_awsize  = aw_out.size;
  assign m_axi_awburst = aw_out.burst;
  assign m_axi_awlock  = aw_out.lock;
  assign m_axi_awcache = aw_out.cache;
  assign m_axi_awprot  = aw_out.prot;
  assign m_axi_awqos   = aw_out.qos;

  // -------------------------------------------------------------------------
  // Write data: the write-order token is pushed in the same edge as the AW
  // commit, so that write data can never overtake its address.

  always_comb begin
    aw_winner = '0;
    for (int unsigned i = 0; i < N; i++) begin
      if (aw_grant[i]) aw_winner = IDX_W'(i);
    end
  end

  msch_wmux #(
    .N(N), .DATA_WIDTH(DATA_WIDTH), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING)
  ) u_wmux (
    .aclk, .aresetn,
    .token_push(|aw_grant), .token_owner(aw_winner), .token_len(aw_head[aw_winner].len),
    .wf_valid, .wf_data, .wf_strb, .wf_last, .wf_pop,
    .m_wvalid(m_axi_wvalid), .m_wready(m_axi_wready), .m_wdata(m_axi_wdata),
    .m_wstrb(m_axi_wstrb), .m_wlast(m_axi_wlast),
    .wlast_mismatch(wlast_mismatch), .wlast_mismatch_mgr(wlast_mismatch_mgr),
    .hol_stall(w_hol_stall)
  );

  // -------------------------------------------------------------------------
  // Responses

  msch_rresp #(
    .N(N), .S_ID_WIDTH(S_ID_WIDTH), .DATA_WIDTH(DATA_WIDTH), .R_BUF_DEPTH(R_BUF_DEPTH)
  ) u_rresp (
    .aclk, .aresetn,
    .m_rvalid(m_axi_rvalid && run_q), .m_rready(rresp_ready), .m_rid(m_axi_rid),
    .m_rdata(m_axi_rdata), .m_rresp(m_axi_rresp), .m_rlast(m_axi_rlast),
    .pending(rd_pending), .done(r_done),
    .s_rvalid(s_axi_rvalid), .s_rready(s_axi_rready), .s_rid(s_axi_rid),
    .s_rdata(s_axi_rdata), .s_rresp(s_axi_rresp), .s_rlast(s_axi_rlast),
    .deliver(r_deliver),
    .err_id_invalid(r_id_invalid), .err_unexpected(r_unexpected), .err_id(r_err_id),
    .skid_busy(rresp_skid_busy)
  );
  assign m_axi_rready = rresp_ready && run_q;

  msch_bresp #(
    .N(N), .S_ID_WIDTH(S_ID_WIDTH), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING)
  ) u_bresp (
    .aclk, .aresetn,
    .m_bvalid(m_axi_bvalid), .m_bready(m_axi_bready), .m_bid(m_axi_bid), .m_bresp(m_axi_bresp),
    .pending(wr_pending), .done(b_done),
    .s_bvalid(s_axi_bvalid), .s_bready(s_axi_bready), .s_bid(s_axi_bid), .s_bresp(s_axi_bresp),
    .deliver(b_deliver),
    .err_id_invalid(b_id_invalid), .err_unexpected(b_unexpected), .err_id(b_err_id)
  );

  // Error events for the register block, at its field widths.
  assign err = '{
    r_id_invalid:   r_id_invalid,
    r_unexpected:   r_unexpected,
    b_id_invalid:   b_id_invalid,
    b_unexpected:   b_unexpected,
    wlast_mismatch: wlast_mismatch,
    r_id:           12'(r_err_id),
    b_id:           12'(b_err_id),
    wlast_mgr:      4'(wlast_mismatch_mgr)
  };

  // -------------------------------------------------------------------------
  // Telemetry

  if (TELEMETRY_EN) begin : gen_telemetry
    logic [1:0][N-1:0]               tel_commit, tel_head_valid;
    logic [1:0][N-1:0][BYTES_W-1:0]  tel_bytes;
    logic [1:0][N-1:0][7:0]          tel_outstanding;
    logic [1:0][N-1:0][4:0]          tel_level;
    logic [1:0][N-1:0][$bits(stall_e)-1:0] tel_wait;

    always_comb begin
      tel_commit[DIR_RD]     = ar_grant;
      tel_commit[DIR_WR]     = aw_grant;
      tel_head_valid[DIR_RD] = ar_head_valid;
      tel_head_valid[DIR_WR] = aw_head_valid;
      tel_bytes[DIR_RD]      = ar_bytes;
      tel_bytes[DIR_WR]      = aw_bytes;
      for (int unsigned i = 0; i < N; i++) begin
        tel_outstanding[DIR_RD][i] = mgr_status[i].rd_outstanding;
        tel_outstanding[DIR_WR][i] = mgr_status[i].wr_outstanding;
        tel_level[DIR_RD][i]       = mgr_status[i].ar_level;
        tel_level[DIR_WR][i]       = mgr_status[i].aw_level;
        tel_wait[DIR_RD][i]        = rd_wait[i];
        tel_wait[DIR_WR][i]        = wr_wait[i];
      end
    end

    msch_telemetry #(
      .N(N), .COUNTER_WIDTH(COUNTER_WIDTH), .BYTES_W(BYTES_W), .OUT_W(8), .LEVEL_W(5)
    ) u_telemetry (
      .aclk, .aresetn,
      .commit(tel_commit), .bytes(tel_bytes), .head_valid(tel_head_valid),
      .outstanding(tel_outstanding), .queue_level(tel_level), .wait_cause(tel_wait),
      .w_hol_stall,
      .snapshot(tel_snapshot), .clear(tel_clear), .busy(tel_busy),
      .rd_en(tel_rd_en), .rd_index(tel_rd_index), .rd_data(tel_rd_data),
      .snap_wait_max(tel_wait_max),
      .snap_cycles(tel_cycles), .snap_w_hol(tel_w_hol)
    );
  end else begin : gen_no_telemetry
    assign tel_busy     = 1'b0;
    assign tel_rd_data  = '0;
    assign tel_wait_max = '0;
    assign tel_cycles   = '0;
    assign tel_w_hol    = '0;

    logic unused_tel;
    assign unused_tel = ^{tel_snapshot, tel_clear, tel_rd_en, tel_rd_index, rd_wait, wr_wait,
                          w_hol_stall};
  end

endmodule
