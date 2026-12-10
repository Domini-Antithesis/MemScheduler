// Copyright (c) 2026 The MemScheduler authors
//
// msch_top_formal: F-TOP, a bounded check of the whole
// MemScheduler: 2 managers, 32-bit data, 1-bit IDs, queues and buffers of
// depth 2, 2 transactions outstanding per manager and direction, telemetry
// absent. The registers keep their reset values (the control port is idle):
// both managers admitted, uncapped below the hardware maximum, no token
// buckets, write-data gating on.
//   - Every AXI port obeys the protocol when its environment does: the
//     protocol checker on each port turns the rules for signals the
//     environment drives into assumptions and the rules for MemScheduler's
//     outputs into assertions. Among them, AXI-R-1, AXI-R-2
//     and AXI-B-1 on the upstream ports check routing end to end: a manager
//     receives responses only for IDs it has open, in order, each burst with
//     the length it asked for.
//   - Progress: with a fair environment, in which every party that is waited
//     on answers within FAIR cycles, a MemScheduler with any transaction
//     open makes a handshake on some port within BOUND cycles. This is the
//     bounded form of the liveness argument: no reachable
//     state blocks all progress.
// Requirements: FR-2, FR-3, FR-4, FR-5, FR-6, FR-7, FR-8

module msch_top_formal
  import msch_pkg::*;
#(
  parameter int unsigned R_BUF_DEPTH = 2,
  parameter int unsigned FAIR        = 3,    // cycles the environment may keep MemScheduler waiting
  // Cycles without a handshake that count as stuck. 6 holds with no
  // counterexample to depth 14 (measured); 12, the first value, could
  // be exercised only in the last steps of a run that deep.
  parameter int unsigned BOUND       = 6,
  localparam int unsigned N          = 2,
  localparam int unsigned AW         = 32,
  localparam int unsigned DW         = 32,
  localparam int unsigned SID        = 1,
  localparam int unsigned MID        = SID + idx_width(N),
  localparam int unsigned STRB_W     = DW / 8,
  localparam int unsigned DEPTH      = 2,
  localparam int unsigned MAX_OUT    = 2,
  localparam int unsigned UP_MAX     = DEPTH + MAX_OUT + R_BUF_DEPTH + 2,
  localparam int unsigned DOWN_MAX   = N * MAX_OUT
) (
  input logic                    aclk,
  input logic                    aresetn,

  // Control port inputs; held idle below.
  input logic [12:0]             s_axil_awaddr,
  input logic [2:0]              s_axil_awprot,
  input logic                    s_axil_awvalid,
  input logic [31:0]             s_axil_wdata,
  input logic [3:0]              s_axil_wstrb,
  input logic                    s_axil_wvalid,
  input logic                    s_axil_bready,
  input logic [12:0]             s_axil_araddr,
  input logic [2:0]              s_axil_arprot,
  input logic                    s_axil_arvalid,
  input logic                    s_axil_rready,

  // Upstream inputs, packed as at MemScheduler's ports.
  input logic [N*SID-1:0]        s_axi_awid,
  input logic [N*AW-1:0]         s_axi_awaddr,
  input logic [N*AXI_LEN_W-1:0]  s_axi_awlen,
  input logic [N*AXI_SIZE_W-1:0] s_axi_awsize,
  input logic [N*AXI_BURST_W-1:0] s_axi_awburst,
  input logic [N-1:0]            s_axi_awlock,
  input logic [N*AXI_CACHE_W-1:0] s_axi_awcache,
  input logic [N*AXI_PROT_W-1:0] s_axi_awprot,
  input logic [N*AXI_QOS_W-1:0]  s_axi_awqos,
  input logic [N-1:0]            s_axi_awvalid,
  input logic [N*DW-1:0]         s_axi_wdata,
  input logic [N*STRB_W-1:0]     s_axi_wstrb,
  input logic [N-1:0]            s_axi_wlast,
  input logic [N-1:0]            s_axi_wvalid,
  input logic [N-1:0]            s_axi_bready,
  input logic [N*SID-1:0]        s_axi_arid,
  input logic [N*AW-1:0]         s_axi_araddr,
  input logic [N*AXI_LEN_W-1:0]  s_axi_arlen,
  input logic [N*AXI_SIZE_W-1:0] s_axi_arsize,
  input logic [N*AXI_BURST_W-1:0] s_axi_arburst,
  input logic [N-1:0]            s_axi_arlock,
  input logic [N*AXI_CACHE_W-1:0] s_axi_arcache,
  input logic [N*AXI_PROT_W-1:0] s_axi_arprot,
  input logic [N*AXI_QOS_W-1:0]  s_axi_arqos,
  input logic [N-1:0]            s_axi_arvalid,
  input logic [N-1:0]            s_axi_rready,

  // Downstream inputs.
  input logic                    m_axi_awready,
  input logic                    m_axi_wready,
  input logic [MID-1:0]          m_axi_bid,
  input logic [AXI_RESP_W-1:0]   m_axi_bresp,
  input logic                    m_axi_bvalid,
  input logic                    m_axi_arready,
  input logic [MID-1:0]          m_axi_rid,
  input logic [DW-1:0]           m_axi_rdata,
  input logic [AXI_RESP_W-1:0]   m_axi_rresp,
  input logic                    m_axi_rlast,
  input logic                    m_axi_rvalid
);

  // ----- MemScheduler's outputs

  logic                    irq;
  logic                    s_axil_awready, s_axil_wready, s_axil_bvalid, s_axil_arready, s_axil_rvalid;
  logic [1:0]              s_axil_bresp, s_axil_rresp;
  logic [31:0]             s_axil_rdata;
  logic [N-1:0]            s_axi_awready, s_axi_wready, s_axi_bvalid, s_axi_arready;
  logic [N-1:0]            s_axi_rlast, s_axi_rvalid;
  logic [N*SID-1:0]        s_axi_bid, s_axi_rid;
  logic [N*AXI_RESP_W-1:0] s_axi_bresp, s_axi_rresp;
  logic [N*DW-1:0]         s_axi_rdata;
  logic [MID-1:0]          m_axi_awid, m_axi_arid;
  logic [AW-1:0]           m_axi_awaddr, m_axi_araddr;
  logic [AXI_LEN_W-1:0]    m_axi_awlen, m_axi_arlen;
  logic [AXI_SIZE_W-1:0]   m_axi_awsize, m_axi_arsize;
  logic [AXI_BURST_W-1:0]  m_axi_awburst, m_axi_arburst;
  logic                    m_axi_awlock, m_axi_arlock;
  logic [AXI_CACHE_W-1:0]  m_axi_awcache, m_axi_arcache;
  logic [AXI_PROT_W-1:0]   m_axi_awprot, m_axi_arprot;
  logic [AXI_QOS_W-1:0]    m_axi_awqos, m_axi_arqos;
  logic                    m_axi_awvalid, m_axi_arvalid, m_axi_wvalid, m_axi_wlast;
  logic                    m_axi_bready, m_axi_rready;
  logic [DW-1:0]           m_axi_wdata;
  logic [STRB_W-1:0]       m_axi_wstrb;

  memscheduler #(
    .NUM_MANAGERS(N), .ADDR_WIDTH(AW), .DATA_WIDTH(DW), .S_ID_WIDTH(SID),
    .AR_QUEUE_DEPTH(DEPTH), .AW_QUEUE_DEPTH(DEPTH), .W_FIFO_DEPTH(DEPTH),
    .R_BUF_DEPTH(R_BUF_DEPTH), .MAX_RD_OUTSTANDING(MAX_OUT), .MAX_WR_OUTSTANDING(MAX_OUT),
    .TELEMETRY_EN(1'b0), .COUNTER_WIDTH(32)
  ) dut (.*);

  // ----- Reset and the control port

  logic first_q = 1'b1;
  logic second_q = 1'b1;
  always_ff @(posedge aclk) begin
    first_q  <= 1'b0;
    second_q <= first_q;
  end

  always_ff @(posedge aclk) begin
    // Reset for the first two cycles, then never again.
    m_reset: assume (aresetn == !(first_q || second_q));
    m_axil_idle: assume (!s_axil_awvalid && !s_axil_wvalid && !s_axil_arvalid);
    if (aresetn) begin
      a_axil_quiet: assert (!s_axil_bvalid && !s_axil_rvalid);
    end
  end

  // ----- What the environment may vary
  //
  // MemScheduler carries addresses, data, strobes, AxBURST, AxLOCK, AxCACHE,
  // AxPROT, AxQOS and response codes without deciding anything on them (the
  // QoS override is off here); their passage is the scoreboard's check in
  // simulation (T-RT-1 to T-RT-4, T-RND-1). Holding them at one legal value
  // keeps the solver on what steers MemScheduler: handshakes, IDs and
  // AxLEN, here up to 3 (4 beats, twice the W FIFO). AxSIZE is full width.

  for (genvar i = 0; i < N; i++) begin : gen_fixed
    always_ff @(posedge aclk) begin
      m_aw_fixed: assume (s_axi_awaddr[i*AW +: AW] == '0 && s_axi_awlen[i*AXI_LEN_W +: AXI_LEN_W] <= 3
                          && s_axi_awsize[i*AXI_SIZE_W +: AXI_SIZE_W] == AXI_SIZE_W'($clog2(STRB_W))
                          && s_axi_awburst[i*AXI_BURST_W +: AXI_BURST_W] == AXI_BURST_W'(1)
                          && !s_axi_awlock[i] && s_axi_awcache[i*AXI_CACHE_W +: AXI_CACHE_W] == '0
                          && s_axi_awprot[i*AXI_PROT_W +: AXI_PROT_W] == '0
                          && s_axi_awqos[i*AXI_QOS_W +: AXI_QOS_W] == '0);
      m_ar_fixed: assume (s_axi_araddr[i*AW +: AW] == '0 && s_axi_arlen[i*AXI_LEN_W +: AXI_LEN_W] <= 3
                          && s_axi_arsize[i*AXI_SIZE_W +: AXI_SIZE_W] == AXI_SIZE_W'($clog2(STRB_W))
                          && s_axi_arburst[i*AXI_BURST_W +: AXI_BURST_W] == AXI_BURST_W'(1)
                          && !s_axi_arlock[i] && s_axi_arcache[i*AXI_CACHE_W +: AXI_CACHE_W] == '0
                          && s_axi_arprot[i*AXI_PROT_W +: AXI_PROT_W] == '0
                          && s_axi_arqos[i*AXI_QOS_W +: AXI_QOS_W] == '0);
      m_w_fixed:  assume (s_axi_wdata[i*DW +: DW] == '0 && s_axi_wstrb[i*STRB_W +: STRB_W] == '1);
    end
  end

  always_ff @(posedge aclk) begin
    m_down_fixed: assume (m_axi_rdata == '0 && m_axi_rresp == '0 && m_axi_bresp == '0);
  end

  // ----- Protocol checkers

  for (genvar i = 0; i < N; i++) begin : gen_up
    msch_axi_checker #(
      .ADDR_WIDTH(AW), .DATA_WIDTH(DW), .ID_WIDTH(SID), .MAX_OUTSTANDING(UP_MAX),
      .DUT_IS_MANAGER(1'b0)
    ) u_chk (
      .aclk, .aresetn,
      .awid(s_axi_awid[i*SID +: SID]), .awaddr(s_axi_awaddr[i*AW +: AW]),
      .awlen(s_axi_awlen[i*AXI_LEN_W +: AXI_LEN_W]),
      .awsize(s_axi_awsize[i*AXI_SIZE_W +: AXI_SIZE_W]),
      .awburst(s_axi_awburst[i*AXI_BURST_W +: AXI_BURST_W]), .awlock(s_axi_awlock[i]),
      .awcache(s_axi_awcache[i*AXI_CACHE_W +: AXI_CACHE_W]),
      .awprot(s_axi_awprot[i*AXI_PROT_W +: AXI_PROT_W]),
      .awqos(s_axi_awqos[i*AXI_QOS_W +: AXI_QOS_W]),
      .awvalid(s_axi_awvalid[i]), .awready(s_axi_awready[i]),
      .wdata(s_axi_wdata[i*DW +: DW]), .wstrb(s_axi_wstrb[i*STRB_W +: STRB_W]),
      .wlast(s_axi_wlast[i]), .wvalid(s_axi_wvalid[i]), .wready(s_axi_wready[i]),
      .bid(s_axi_bid[i*SID +: SID]), .bresp(s_axi_bresp[i*AXI_RESP_W +: AXI_RESP_W]),
      .bvalid(s_axi_bvalid[i]), .bready(s_axi_bready[i]),
      .arid(s_axi_arid[i*SID +: SID]), .araddr(s_axi_araddr[i*AW +: AW]),
      .arlen(s_axi_arlen[i*AXI_LEN_W +: AXI_LEN_W]),
      .arsize(s_axi_arsize[i*AXI_SIZE_W +: AXI_SIZE_W]),
      .arburst(s_axi_arburst[i*AXI_BURST_W +: AXI_BURST_W]), .arlock(s_axi_arlock[i]),
      .arcache(s_axi_arcache[i*AXI_CACHE_W +: AXI_CACHE_W]),
      .arprot(s_axi_arprot[i*AXI_PROT_W +: AXI_PROT_W]),
      .arqos(s_axi_arqos[i*AXI_QOS_W +: AXI_QOS_W]),
      .arvalid(s_axi_arvalid[i]), .arready(s_axi_arready[i]),
      .rid(s_axi_rid[i*SID +: SID]), .rdata(s_axi_rdata[i*DW +: DW]),
      .rresp(s_axi_rresp[i*AXI_RESP_W +: AXI_RESP_W]), .rlast(s_axi_rlast[i]),
      .rvalid(s_axi_rvalid[i]), .rready(s_axi_rready[i])
    );
  end

  msch_axi_checker #(
    .ADDR_WIDTH(AW), .DATA_WIDTH(DW), .ID_WIDTH(MID), .MAX_OUTSTANDING(DOWN_MAX),
    .DUT_IS_MANAGER(1'b1)
  ) u_down_chk (
    .aclk, .aresetn,
    .awid(m_axi_awid), .awaddr(m_axi_awaddr), .awlen(m_axi_awlen), .awsize(m_axi_awsize),
    .awburst(m_axi_awburst), .awlock(m_axi_awlock), .awcache(m_axi_awcache),
    .awprot(m_axi_awprot), .awqos(m_axi_awqos), .awvalid(m_axi_awvalid), .awready(m_axi_awready),
    .wdata(m_axi_wdata), .wstrb(m_axi_wstrb), .wlast(m_axi_wlast), .wvalid(m_axi_wvalid),
    .wready(m_axi_wready),
    .bid(m_axi_bid), .bresp(m_axi_bresp), .bvalid(m_axi_bvalid), .bready(m_axi_bready),
    .arid(m_axi_arid), .araddr(m_axi_araddr), .arlen(m_axi_arlen), .arsize(m_axi_arsize),
    .arburst(m_axi_arburst), .arlock(m_axi_arlock), .arcache(m_axi_arcache),
    .arprot(m_axi_arprot), .arqos(m_axi_arqos), .arvalid(m_axi_arvalid), .arready(m_axi_arready),
    .rid(m_axi_rid), .rdata(m_axi_rdata), .rresp(m_axi_rresp), .rlast(m_axi_rlast),
    .rvalid(m_axi_rvalid), .rready(m_axi_rready)
  );

  // ----- Handshakes and what is open

  localparam int unsigned CW = 6;   // counts handshakes; the bound is far below 2**CW

  logic [N-1:0] up_ar, up_aw, up_wl, up_w, up_rl, up_r, up_b;
  assign up_ar = s_axi_arvalid & s_axi_arready;
  assign up_aw = s_axi_awvalid & s_axi_awready;
  assign up_w  = s_axi_wvalid & s_axi_wready;
  assign up_wl = up_w & s_axi_wlast;
  assign up_r  = s_axi_rvalid & s_axi_rready;
  assign up_rl = up_r & s_axi_rlast;
  assign up_b  = s_axi_bvalid & s_axi_bready;

  logic dn_ar, dn_aw, dn_w, dn_wl, dn_r, dn_rl, dn_b;
  assign dn_ar = m_axi_arvalid && m_axi_arready;
  assign dn_aw = m_axi_awvalid && m_axi_awready;
  assign dn_w  = m_axi_wvalid && m_axi_wready;
  assign dn_wl = dn_w && m_axi_wlast;
  assign dn_r  = m_axi_rvalid && m_axi_rready;
  assign dn_rl = dn_r && m_axi_rlast;
  assign dn_b  = m_axi_bvalid && m_axi_bready;

  // Per manager: reads and writes open (request taken, response not yet
  // delivered), and write addresses minus WLASTs (positive: data owed;
  // negative: data ahead of its address). w_owed_q is an unpacked array of
  // signed counters: an element of a packed array is unsigned, and would make
  // every comparison with 0 below unsigned.
  logic [N-1:0][CW-1:0]        rd_open_q, wr_open_q;
  logic signed [CW-1:0]        w_owed_q [N];
  // Downstream: reads open, and writes whose address and data are complete
  // but whose response has not come.
  logic [CW-1:0]               dn_rd_open_q, dn_aw_q, dn_wl_q, dn_b_q;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      rd_open_q    <= '0;
      wr_open_q    <= '0;
      w_owed_q     <= '{default: '0};
      dn_rd_open_q <= '0;
      dn_aw_q      <= '0;
      dn_wl_q      <= '0;
      dn_b_q       <= '0;
    end else begin
      for (int unsigned i = 0; i < N; i++) begin
        rd_open_q[i] <= rd_open_q[i] + CW'(up_ar[i]) - CW'(up_rl[i]);
        wr_open_q[i] <= wr_open_q[i] + CW'(up_aw[i]) - CW'(up_b[i]);
        w_owed_q[i]  <= w_owed_q[i] + $signed(CW'(up_aw[i])) - $signed(CW'(up_wl[i]));
      end
      dn_rd_open_q <= dn_rd_open_q + CW'(dn_ar) - CW'(dn_rl);
      dn_aw_q      <= dn_aw_q + CW'(dn_aw);
      dn_wl_q      <= dn_wl_q + CW'(dn_wl);
      dn_b_q       <= dn_b_q + CW'(dn_b);
    end
  end

  logic [CW-1:0] dn_complete;
  assign dn_complete = ((dn_aw_q < dn_wl_q) ? dn_aw_q : dn_wl_q) - dn_b_q;

  // ----- A fair environment: whoever is waited on answers within FAIR cycles

  // One waiting counter per condition: it counts consecutive cycles in which
  // MemScheduler waits on the environment, and the environment must end the
  // wait before FAIR.
  localparam int unsigned WAITS = 4 * N + 5;
  logic [WAITS-1:0] waiting;
  logic [WAITS-1:0][3:0] wait_q;

  for (genvar i = 0; i < N; i++) begin : gen_wait_up
    assign waiting[4*i + 0] = s_axi_rvalid[i] && !s_axi_rready[i];
    assign waiting[4*i + 1] = s_axi_bvalid[i] && !s_axi_bready[i];
    assign waiting[4*i + 2] = (w_owed_q[i] > 0) && !s_axi_wvalid[i];    // data owed
    assign waiting[4*i + 3] = (w_owed_q[i] < 0) && !s_axi_awvalid[i];   // address owed
  end
  assign waiting[4*N + 0] = m_axi_arvalid && !m_axi_arready;
  assign waiting[4*N + 1] = m_axi_awvalid && !m_axi_awready;
  assign waiting[4*N + 2] = m_axi_wvalid && !m_axi_wready;
  assign waiting[4*N + 3] = (dn_rd_open_q != 0) && !m_axi_rvalid;
  assign waiting[4*N + 4] = (dn_complete != 0) && !m_axi_bvalid;

  always_ff @(posedge aclk) begin
    for (int unsigned k = 0; k < WAITS; k++) begin
      wait_q[k] <= (aresetn && waiting[k]) ? wait_q[k] + 1'b1 : '0;
    end
  end

  for (genvar k = 0; k < WAITS; k++) begin : gen_fair
    always_ff @(posedge aclk) begin
      if (aresetn) m_fair: assume (32'(wait_q[k]) < FAIR);
    end
  end

  // ----- Progress

  logic busy, progress;
  logic [4:0] stuck_q;
  always_comb begin
    busy = 1'b0;
    for (int unsigned i = 0; i < N; i++) begin
      busy |= (rd_open_q[i] != 0) || (wr_open_q[i] != 0) || (w_owed_q[i] != 0);
    end
  end
  assign progress = |{up_ar, up_aw, up_w, up_r, up_b, dn_ar, dn_aw, dn_w, dn_r, dn_b};

  always_ff @(posedge aclk) begin
    stuck_q <= (aresetn && busy && !progress) ? stuck_q + 1'b1 : '0;
    if (aresetn) begin
      a_progress: assert (32'(stuck_q) < BOUND);
    end
  end

  // ----- Reachability (F-COVER at the top level)

  logic [N-1:0] read_done_q, write_done_q;
  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      read_done_q  <= '0;
      write_done_q <= '0;
    end else begin
      read_done_q  <= read_done_q | up_rl;
      write_done_q <= write_done_q | up_b;
    end
  end

  always_ff @(posedge aclk) begin
    if (aresetn) begin
      c_reads_both:     cover (&read_done_q);
      c_writes_both:    cover (&write_done_q);
      if (R_BUF_DEPTH == 0) begin
        // Both managers at their read cap downstream at once: cut-through
        // RREADY follows the managers, which may hold it low.
        c_reads_at_cap: cover (32'(dn_rd_open_q) == DOWN_MAX);
      end else begin
        // Buffered, RREADY stays high and the fair downstream must answer
        // within FAIR - 1 cycles, so a beat completes a read before the
        // fourth can commit: three open is the most a fair run allows.
        c_reads_open:   cover (32'(dn_rd_open_q) == DOWN_MAX - 1);
      end
      // A response for manager 1 downstream, and data ahead of its address.
      c_mgr1_response:  cover (dn_rl && m_axi_rid[MID-1]);
      c_data_first:     cover (w_owed_q[1] < 0);
      // Manager 0 back-pressured with its queue and its outstanding slots full.
      c_queue_full:     cover (s_axi_arvalid[0] && !s_axi_arready[0]
                               && 32'(rd_open_q[0]) == DEPTH + MAX_OUT);
    end
  end

endmodule
