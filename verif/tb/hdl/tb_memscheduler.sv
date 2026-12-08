// Copyright (c) 2026 The MemScheduler authors
//
// tb_memscheduler: the top-level test bench. It names every manager's slice
// of the packed upstream ports inside gen_mgr[i] (s_axi_* signals there are
// driven and read by that manager's agent), exposes the downstream port as
// m_axi_* and the control port as s_axil_*, and binds a protocol checker to
// every port (NFR-10). It also keeps the bench's own count of every
// telemetry event (tb_telemetry_ref, NFR-13).
// Requirements: NFR-10, NFR-13

module tb_memscheduler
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
  parameter logic [31:0] SOURCE_REV         = '0,
  // Bit i set: manager i's driver breaks the protocol on purpose (T-W-6), so
  // its port has no checker. Every other port, downstream included, keeps one.
  parameter int unsigned UNCHECKED_MANAGERS = 0,
  // 1: the downstream model sends responses that answer no request on
  // purpose (T-ERR-1, T-ERR-2), so the downstream port has no checker.
  parameter bit          UNCHECKED_DOWNSTREAM = 1'b0,
  localparam int unsigned N          = NUM_MANAGERS,
  localparam int unsigned M_ID_WIDTH = S_ID_WIDTH + idx_width(NUM_MANAGERS),
  localparam int unsigned STRB_W     = DATA_WIDTH / 8
) (
  output logic [M_ID_WIDTH-1:0]   m_axi_awid,
  output logic [ADDR_WIDTH-1:0]   m_axi_awaddr,
  output logic [AXI_LEN_W-1:0]    m_axi_awlen,
  output logic [AXI_SIZE_W-1:0]   m_axi_awsize,
  output logic [AXI_BURST_W-1:0]  m_axi_awburst,
  output logic                    m_axi_awlock,
  output logic [AXI_CACHE_W-1:0]  m_axi_awcache,
  output logic [AXI_PROT_W-1:0]   m_axi_awprot,
  output logic [AXI_QOS_W-1:0]    m_axi_awqos,
  output logic                    m_axi_awvalid,
  input  logic                    m_axi_awready,
  output logic [DATA_WIDTH-1:0]   m_axi_wdata,
  output logic [STRB_W-1:0]       m_axi_wstrb,
  output logic                    m_axi_wlast,
  output logic                    m_axi_wvalid,
  input  logic                    m_axi_wready,
  input  logic [M_ID_WIDTH-1:0]   m_axi_bid,
  input  logic [AXI_RESP_W-1:0]   m_axi_bresp,
  input  logic                    m_axi_bvalid,
  output logic                    m_axi_bready,
  output logic [M_ID_WIDTH-1:0]   m_axi_arid,
  output logic [ADDR_WIDTH-1:0]   m_axi_araddr,
  output logic [AXI_LEN_W-1:0]    m_axi_arlen,
  output logic [AXI_SIZE_W-1:0]   m_axi_arsize,
  output logic [AXI_BURST_W-1:0]  m_axi_arburst,
  output logic                    m_axi_arlock,
  output logic [AXI_CACHE_W-1:0]  m_axi_arcache,
  output logic [AXI_PROT_W-1:0]   m_axi_arprot,
  output logic [AXI_QOS_W-1:0]    m_axi_arqos,
  output logic                    m_axi_arvalid,
  input  logic                    m_axi_arready,
  input  logic [M_ID_WIDTH-1:0]   m_axi_rid,
  input  logic [DATA_WIDTH-1:0]   m_axi_rdata,
  input  logic [AXI_RESP_W-1:0]   m_axi_rresp,
  input  logic                    m_axi_rlast,
  input  logic                    m_axi_rvalid,
  output logic                    m_axi_rready,

  input  logic [12:0]             s_axil_awaddr,
  input  logic [2:0]              s_axil_awprot,
  input  logic                    s_axil_awvalid,
  output logic                    s_axil_awready,
  input  logic [31:0]             s_axil_wdata,
  input  logic [3:0]              s_axil_wstrb,
  input  logic                    s_axil_wvalid,
  output logic                    s_axil_wready,
  output logic [1:0]              s_axil_bresp,
  output logic                    s_axil_bvalid,
  input  logic                    s_axil_bready,
  input  logic [12:0]             s_axil_araddr,
  input  logic [2:0]              s_axil_arprot,
  input  logic                    s_axil_arvalid,
  output logic                    s_axil_arready,
  output logic [31:0]             s_axil_rdata,
  output logic [1:0]              s_axil_rresp,
  output logic                    s_axil_rvalid,
  input  logic                    s_axil_rready,
  output logic                    irq
);

  // Clock and reset are variables of the bench, not ports, and start at 0.
  // In simulation each module's copy of a port starts at its own random
  // value, and the model is evaluated once before cocotb drives
  // anything, so a clock port that happened to start at 1 would be a rising
  // edge for some modules and not others. Initialised here, the first
  // evaluation can only bring a falling edge, and the bench is in reset from
  // the start. The tests drive both (verif/tb/sim.py).
  logic aclk    = 1'b0;
  logic aresetn = 1'b0;

  // Transactions one port can hold open, for sizing each checker's tables.
  // Writes: queued, plus committed ones, which each hold a B slot until the
  // manager takes its B. Reads: queued, plus committed ones up to the cap,
  // plus finished bursts still waiting in the R buffer (one beat each at least).
  localparam int unsigned UP_RD_MAX   = AR_QUEUE_DEPTH + MAX_RD_OUTSTANDING + R_BUF_DEPTH + 2;
  localparam int unsigned UP_WR_MAX   = AW_QUEUE_DEPTH + MAX_WR_OUTSTANDING + 2;
  localparam int unsigned UP_MAX      = (UP_RD_MAX > UP_WR_MAX) ? UP_RD_MAX : UP_WR_MAX;
  localparam int unsigned DOWN_RD_MAX = N * MAX_RD_OUTSTANDING;
  localparam int unsigned DOWN_WR_MAX = N * MAX_WR_OUTSTANDING;
  localparam int unsigned DOWN_MAX    = (DOWN_RD_MAX > DOWN_WR_MAX) ? DOWN_RD_MAX : DOWN_WR_MAX;

  logic [N*S_ID_WIDTH-1:0]   awid, arid, bid, rid;
  logic [N*ADDR_WIDTH-1:0]   awaddr, araddr;
  logic [N*AXI_LEN_W-1:0]    awlen, arlen;
  logic [N*AXI_SIZE_W-1:0]   awsize, arsize;
  logic [N*AXI_BURST_W-1:0]  awburst, arburst;
  logic [N-1:0]              awlock, arlock;
  logic [N*AXI_CACHE_W-1:0]  awcache, arcache;
  logic [N*AXI_PROT_W-1:0]   awprot, arprot;
  logic [N*AXI_QOS_W-1:0]    awqos, arqos;
  logic [N-1:0]              awvalid, awready, arvalid, arready;
  logic [N*DATA_WIDTH-1:0]   wdata, rdata;
  logic [N*STRB_W-1:0]       wstrb;
  logic [N-1:0]              wlast, wvalid, wready, rlast, rvalid, rready;
  logic [N*AXI_RESP_W-1:0]   bresp, rresp;
  logic [N-1:0]              bvalid, bready;

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    // Driven and read by manager i's agent.
    logic [S_ID_WIDTH-1:0]  s_axi_awid, s_axi_arid, s_axi_bid, s_axi_rid;
    logic [ADDR_WIDTH-1:0]  s_axi_awaddr, s_axi_araddr;
    logic [AXI_LEN_W-1:0]   s_axi_awlen, s_axi_arlen;
    logic [AXI_SIZE_W-1:0]  s_axi_awsize, s_axi_arsize;
    logic [AXI_BURST_W-1:0] s_axi_awburst, s_axi_arburst;
    logic                   s_axi_awlock, s_axi_arlock;
    logic [AXI_CACHE_W-1:0] s_axi_awcache, s_axi_arcache;
    logic [AXI_PROT_W-1:0]  s_axi_awprot, s_axi_arprot;
    logic [AXI_QOS_W-1:0]   s_axi_awqos, s_axi_arqos;
    logic                   s_axi_awvalid, s_axi_awready, s_axi_arvalid, s_axi_arready;
    logic [DATA_WIDTH-1:0]  s_axi_wdata, s_axi_rdata;
    logic [STRB_W-1:0]      s_axi_wstrb;
    logic                   s_axi_wlast, s_axi_wvalid, s_axi_wready;
    logic                   s_axi_rlast, s_axi_rvalid, s_axi_rready;
    logic [AXI_RESP_W-1:0]  s_axi_bresp, s_axi_rresp;
    logic                   s_axi_bvalid, s_axi_bready;

    assign awid[i*S_ID_WIDTH +: S_ID_WIDTH]      = s_axi_awid;
    assign awaddr[i*ADDR_WIDTH +: ADDR_WIDTH]    = s_axi_awaddr;
    assign awlen[i*AXI_LEN_W +: AXI_LEN_W]       = s_axi_awlen;
    assign awsize[i*AXI_SIZE_W +: AXI_SIZE_W]    = s_axi_awsize;
    assign awburst[i*AXI_BURST_W +: AXI_BURST_W] = s_axi_awburst;
    assign awlock[i]                             = s_axi_awlock;
    assign awcache[i*AXI_CACHE_W +: AXI_CACHE_W] = s_axi_awcache;
    assign awprot[i*AXI_PROT_W +: AXI_PROT_W]    = s_axi_awprot;
    assign awqos[i*AXI_QOS_W +: AXI_QOS_W]       = s_axi_awqos;
    assign awvalid[i]                            = s_axi_awvalid;
    assign s_axi_awready                         = awready[i];

    assign wdata[i*DATA_WIDTH +: DATA_WIDTH]     = s_axi_wdata;
    assign wstrb[i*STRB_W +: STRB_W]             = s_axi_wstrb;
    assign wlast[i]                              = s_axi_wlast;
    assign wvalid[i]                             = s_axi_wvalid;
    assign s_axi_wready                          = wready[i];

    assign s_axi_bid                             = bid[i*S_ID_WIDTH +: S_ID_WIDTH];
    assign s_axi_bresp                           = bresp[i*AXI_RESP_W +: AXI_RESP_W];
    assign s_axi_bvalid                          = bvalid[i];
    assign bready[i]                             = s_axi_bready;

    assign arid[i*S_ID_WIDTH +: S_ID_WIDTH]      = s_axi_arid;
    assign araddr[i*ADDR_WIDTH +: ADDR_WIDTH]    = s_axi_araddr;
    assign arlen[i*AXI_LEN_W +: AXI_LEN_W]       = s_axi_arlen;
    assign arsize[i*AXI_SIZE_W +: AXI_SIZE_W]    = s_axi_arsize;
    assign arburst[i*AXI_BURST_W +: AXI_BURST_W] = s_axi_arburst;
    assign arlock[i]                             = s_axi_arlock;
    assign arcache[i*AXI_CACHE_W +: AXI_CACHE_W] = s_axi_arcache;
    assign arprot[i*AXI_PROT_W +: AXI_PROT_W]    = s_axi_arprot;
    assign arqos[i*AXI_QOS_W +: AXI_QOS_W]       = s_axi_arqos;
    assign arvalid[i]                            = s_axi_arvalid;
    assign s_axi_arready                         = arready[i];

    assign s_axi_rid                             = rid[i*S_ID_WIDTH +: S_ID_WIDTH];
    assign s_axi_rdata                           = rdata[i*DATA_WIDTH +: DATA_WIDTH];
    assign s_axi_rresp                           = rresp[i*AXI_RESP_W +: AXI_RESP_W];
    assign s_axi_rlast                           = rlast[i];
    assign s_axi_rvalid                          = rvalid[i];
    assign rready[i]                             = s_axi_rready;

    // The manager drives this port: MemScheduler is the subordinate.
    if (((UNCHECKED_MANAGERS >> i) & 1) == 0) begin : gen_chk
      msch_axi_checker #(
        .ADDR_WIDTH(ADDR_WIDTH), .DATA_WIDTH(DATA_WIDTH), .ID_WIDTH(S_ID_WIDTH),
        .MAX_OUTSTANDING(UP_MAX), .DUT_IS_MANAGER(1'b0)
      ) u_chk (
        .aclk, .aresetn,
        .awid(s_axi_awid), .awaddr(s_axi_awaddr), .awlen(s_axi_awlen), .awsize(s_axi_awsize),
        .awburst(s_axi_awburst), .awlock(s_axi_awlock), .awcache(s_axi_awcache),
        .awprot(s_axi_awprot), .awqos(s_axi_awqos), .awvalid(s_axi_awvalid),
        .awready(s_axi_awready),
        .wdata(s_axi_wdata), .wstrb(s_axi_wstrb), .wlast(s_axi_wlast), .wvalid(s_axi_wvalid),
        .wready(s_axi_wready),
        .bid(s_axi_bid), .bresp(s_axi_bresp), .bvalid(s_axi_bvalid), .bready(s_axi_bready),
        .arid(s_axi_arid), .araddr(s_axi_araddr), .arlen(s_axi_arlen), .arsize(s_axi_arsize),
        .arburst(s_axi_arburst), .arlock(s_axi_arlock), .arcache(s_axi_arcache),
        .arprot(s_axi_arprot), .arqos(s_axi_arqos), .arvalid(s_axi_arvalid),
        .arready(s_axi_arready),
        .rid(s_axi_rid), .rdata(s_axi_rdata), .rresp(s_axi_rresp), .rlast(s_axi_rlast),
        .rvalid(s_axi_rvalid), .rready(s_axi_rready)
      );
    end
  end

  memscheduler #(
    .NUM_MANAGERS(NUM_MANAGERS), .ADDR_WIDTH(ADDR_WIDTH), .DATA_WIDTH(DATA_WIDTH),
    .S_ID_WIDTH(S_ID_WIDTH), .AR_QUEUE_DEPTH(AR_QUEUE_DEPTH), .AW_QUEUE_DEPTH(AW_QUEUE_DEPTH),
    .W_FIFO_DEPTH(W_FIFO_DEPTH), .R_BUF_DEPTH(R_BUF_DEPTH),
    .MAX_RD_OUTSTANDING(MAX_RD_OUTSTANDING), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING),
    .TELEMETRY_EN(TELEMETRY_EN), .COUNTER_WIDTH(COUNTER_WIDTH), .SOURCE_REV(SOURCE_REV)
  ) u_dut (
    .aclk, .aresetn,
    .s_axi_awid(awid), .s_axi_awaddr(awaddr), .s_axi_awlen(awlen), .s_axi_awsize(awsize),
    .s_axi_awburst(awburst), .s_axi_awlock(awlock), .s_axi_awcache(awcache),
    .s_axi_awprot(awprot), .s_axi_awqos(awqos), .s_axi_awvalid(awvalid),
    .s_axi_awready(awready),
    .s_axi_wdata(wdata), .s_axi_wstrb(wstrb), .s_axi_wlast(wlast), .s_axi_wvalid(wvalid),
    .s_axi_wready(wready),
    .s_axi_bid(bid), .s_axi_bresp(bresp), .s_axi_bvalid(bvalid), .s_axi_bready(bready),
    .s_axi_arid(arid), .s_axi_araddr(araddr), .s_axi_arlen(arlen), .s_axi_arsize(arsize),
    .s_axi_arburst(arburst), .s_axi_arlock(arlock), .s_axi_arcache(arcache),
    .s_axi_arprot(arprot), .s_axi_arqos(arqos), .s_axi_arvalid(arvalid),
    .s_axi_arready(arready),
    .s_axi_rid(rid), .s_axi_rdata(rdata), .s_axi_rresp(rresp), .s_axi_rlast(rlast),
    .s_axi_rvalid(rvalid), .s_axi_rready(rready),
    .m_axi_awid, .m_axi_awaddr, .m_axi_awlen, .m_axi_awsize, .m_axi_awburst, .m_axi_awlock,
    .m_axi_awcache, .m_axi_awprot, .m_axi_awqos, .m_axi_awvalid, .m_axi_awready,
    .m_axi_wdata, .m_axi_wstrb, .m_axi_wlast, .m_axi_wvalid, .m_axi_wready,
    .m_axi_bid, .m_axi_bresp, .m_axi_bvalid, .m_axi_bready,
    .m_axi_arid, .m_axi_araddr, .m_axi_arlen, .m_axi_arsize, .m_axi_arburst, .m_axi_arlock,
    .m_axi_arcache, .m_axi_arprot, .m_axi_arqos, .m_axi_arvalid, .m_axi_arready,
    .m_axi_rid, .m_axi_rdata, .m_axi_rresp, .m_axi_rlast, .m_axi_rvalid, .m_axi_rready,
    .s_axil_awaddr, .s_axil_awprot, .s_axil_awvalid, .s_axil_awready,
    .s_axil_wdata, .s_axil_wstrb, .s_axil_wvalid, .s_axil_wready,
    .s_axil_bresp, .s_axil_bvalid, .s_axil_bready,
    .s_axil_araddr, .s_axil_arprot, .s_axil_arvalid, .s_axil_arready,
    .s_axil_rdata, .s_axil_rresp, .s_axil_rvalid, .s_axil_rready,
    .irq
  );

  // MemScheduler drives this port: it is the manager.
  if (!UNCHECKED_DOWNSTREAM) begin : gen_down_chk
    msch_axi_checker #(
      .ADDR_WIDTH(ADDR_WIDTH), .DATA_WIDTH(DATA_WIDTH), .ID_WIDTH(M_ID_WIDTH),
      .MAX_OUTSTANDING(DOWN_MAX), .DUT_IS_MANAGER(1'b1)
    ) u_down_chk (
      .aclk, .aresetn,
      .awid(m_axi_awid), .awaddr(m_axi_awaddr), .awlen(m_axi_awlen), .awsize(m_axi_awsize),
      .awburst(m_axi_awburst), .awlock(m_axi_awlock), .awcache(m_axi_awcache),
      .awprot(m_axi_awprot), .awqos(m_axi_awqos), .awvalid(m_axi_awvalid),
      .awready(m_axi_awready),
      .wdata(m_axi_wdata), .wstrb(m_axi_wstrb), .wlast(m_axi_wlast), .wvalid(m_axi_wvalid),
      .wready(m_axi_wready),
      .bid(m_axi_bid), .bresp(m_axi_bresp), .bvalid(m_axi_bvalid), .bready(m_axi_bready),
      .arid(m_axi_arid), .araddr(m_axi_araddr), .arlen(m_axi_arlen), .arsize(m_axi_arsize),
      .arburst(m_axi_arburst), .arlock(m_axi_arlock), .arcache(m_axi_arcache),
      .arprot(m_axi_arprot), .arqos(m_axi_arqos), .arvalid(m_axi_arvalid),
      .arready(m_axi_arready),
      .rid(m_axi_rid), .rdata(m_axi_rdata), .rresp(m_axi_rresp), .rlast(m_axi_rlast),
      .rvalid(m_axi_rvalid), .rready(m_axi_rready)
    );
  end

  // The bench's own telemetry count (NFR-13), from the events where they
  // happen. It runs with telemetry absent too: the tests then expect zeros.
  localparam int unsigned TEL_BYTES_W = $clog2(256 * (DATA_WIDTH / 8)) + 1;

  logic [1:0][N-1:0]                       ref_commit, ref_head_valid;
  logic [1:0][N-1:0][TEL_BYTES_W-1:0]      ref_bytes;
  logic [1:0][N-1:0][7:0]                  ref_outstanding;
  logic [1:0][N-1:0][4:0]                  ref_level;
  logic [1:0][N-1:0][$bits(stall_e)-1:0]   ref_stall;

  always_comb begin
    ref_commit[DIR_RD]     = u_dut.u_core.ar_grant;
    ref_commit[DIR_WR]     = u_dut.u_core.aw_grant;
    ref_head_valid[DIR_RD] = u_dut.u_core.ar_head_valid;
    ref_head_valid[DIR_WR] = u_dut.u_core.aw_head_valid;
    ref_bytes[DIR_RD]      = u_dut.u_core.ar_bytes;
    ref_bytes[DIR_WR]      = u_dut.u_core.aw_bytes;
    for (int unsigned i = 0; i < N; i++) begin
      ref_outstanding[DIR_RD][i] = u_dut.u_core.mgr_status[i].rd_outstanding;
      ref_outstanding[DIR_WR][i] = u_dut.u_core.mgr_status[i].wr_outstanding;
      ref_level[DIR_RD][i]       = u_dut.u_core.mgr_status[i].ar_level;
      ref_level[DIR_WR][i]       = u_dut.u_core.mgr_status[i].aw_level;
      ref_stall[DIR_RD][i]       = u_dut.u_core.rd_stall[i];
      ref_stall[DIR_WR][i]       = u_dut.u_core.wr_stall[i];
    end
  end

  tb_telemetry_ref #(.N(N), .BYTES_W(TEL_BYTES_W)) u_tel_ref (
    .aclk, .aresetn,
    .commit(ref_commit), .bytes(ref_bytes), .head_valid(ref_head_valid),
    .outstanding(ref_outstanding), .queue_level(ref_level), .stall(ref_stall),
    .w_hol_stall(u_dut.u_core.w_hol_stall),
    .snapshot(u_dut.u_csr.tel_snapshot), .clear(u_dut.u_csr.tel_clear)
  );

  // Functional coverage of internal state, read by coverage.py.
  tb_coverage #(
    .N(N), .W_FIFO_DEPTH(W_FIFO_DEPTH), .R_BUF_DEPTH(R_BUF_DEPTH),
    .MAX_RD_OUTSTANDING(MAX_RD_OUTSTANDING), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING)
  ) u_cov (
    .aclk, .aresetn
  );

  // The control port, AXI4-Lite: the fields AXI4-Lite lacks are tied to the
  // values it implies (single 32-bit beats, one ID, normal access).
  msch_axi_checker #(
    .ADDR_WIDTH(13), .DATA_WIDTH(32), .ID_WIDTH(1), .MAX_OUTSTANDING(4), .DUT_IS_MANAGER(1'b0)
  ) u_ctl_chk (
    .aclk, .aresetn,
    .awid('0), .awaddr(s_axil_awaddr), .awlen('0), .awsize(3'd2), .awburst(AXI_BURST_INCR),
    .awlock(1'b0), .awcache('0), .awprot(s_axil_awprot), .awqos('0),
    .awvalid(s_axil_awvalid), .awready(s_axil_awready),
    .wdata(s_axil_wdata), .wstrb(s_axil_wstrb), .wlast(1'b1), .wvalid(s_axil_wvalid),
    .wready(s_axil_wready),
    .bid('0), .bresp(s_axil_bresp), .bvalid(s_axil_bvalid), .bready(s_axil_bready),
    .arid('0), .araddr(s_axil_araddr), .arlen('0), .arsize(3'd2), .arburst(AXI_BURST_INCR),
    .arlock(1'b0), .arcache('0), .arprot(s_axil_arprot), .arqos('0),
    .arvalid(s_axil_arvalid), .arready(s_axil_arready),
    .rid('0), .rdata(s_axil_rdata), .rresp(s_axil_rresp), .rlast(1'b1),
    .rvalid(s_axil_rvalid), .rready(s_axil_rready)
  );

endmodule
