// Copyright (c) 2026 The MemScheduler authors
//
// memscheduler: the top level. Flat AXI4 ports, with manager i of every
// upstream signal in slice [(i+1)*W-1 : i*W], the AXI4-Lite control port and
// the interrupt, and an elaboration check of every parameter against its
// legal set.
// Requirements: FR-1, FR-3, FR-21, FR-25, FR-26, NFR-12

module memscheduler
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
  parameter logic [31:0] SOURCE_REV         = '0,   // reported in SOURCE_REV
  localparam int unsigned N          = NUM_MANAGERS,
  localparam int unsigned M_ID_WIDTH = S_ID_WIDTH + idx_width(NUM_MANAGERS),
  localparam int unsigned STRB_W     = DATA_WIDTH / 8
) (
  input  logic                         aclk,
  input  logic                         aresetn,
  output logic                         irq,

  // Control port
  input  logic [12:0]                  s_axil_awaddr,
  input  logic [2:0]                   s_axil_awprot,
  input  logic                         s_axil_awvalid,
  output logic                         s_axil_awready,
  input  logic [31:0]                  s_axil_wdata,
  input  logic [3:0]                   s_axil_wstrb,
  input  logic                         s_axil_wvalid,
  output logic                         s_axil_wready,
  output logic [1:0]                   s_axil_bresp,
  output logic                         s_axil_bvalid,
  input  logic                         s_axil_bready,
  input  logic [12:0]                  s_axil_araddr,
  input  logic [2:0]                   s_axil_arprot,
  input  logic                         s_axil_arvalid,
  output logic                         s_axil_arready,
  output logic [31:0]                  s_axil_rdata,
  output logic [1:0]                   s_axil_rresp,
  output logic                         s_axil_rvalid,
  input  logic                         s_axil_rready,

  // Upstream ports 0 … N−1, packed per manager
  input  logic [N*S_ID_WIDTH-1:0]      s_axi_awid,
  input  logic [N*ADDR_WIDTH-1:0]      s_axi_awaddr,
  input  logic [N*AXI_LEN_W-1:0]       s_axi_awlen,
  input  logic [N*AXI_SIZE_W-1:0]      s_axi_awsize,
  input  logic [N*AXI_BURST_W-1:0]     s_axi_awburst,
  input  logic [N-1:0]                 s_axi_awlock,
  input  logic [N*AXI_CACHE_W-1:0]     s_axi_awcache,
  input  logic [N*AXI_PROT_W-1:0]      s_axi_awprot,
  input  logic [N*AXI_QOS_W-1:0]       s_axi_awqos,
  input  logic [N-1:0]                 s_axi_awvalid,
  output logic [N-1:0]                 s_axi_awready,

  input  logic [N*DATA_WIDTH-1:0]      s_axi_wdata,
  input  logic [N*STRB_W-1:0]          s_axi_wstrb,
  input  logic [N-1:0]                 s_axi_wlast,
  input  logic [N-1:0]                 s_axi_wvalid,
  output logic [N-1:0]                 s_axi_wready,

  output logic [N*S_ID_WIDTH-1:0]      s_axi_bid,
  output logic [N*AXI_RESP_W-1:0]      s_axi_bresp,
  output logic [N-1:0]                 s_axi_bvalid,
  input  logic [N-1:0]                 s_axi_bready,

  input  logic [N*S_ID_WIDTH-1:0]      s_axi_arid,
  input  logic [N*ADDR_WIDTH-1:0]      s_axi_araddr,
  input  logic [N*AXI_LEN_W-1:0]       s_axi_arlen,
  input  logic [N*AXI_SIZE_W-1:0]      s_axi_arsize,
  input  logic [N*AXI_BURST_W-1:0]     s_axi_arburst,
  input  logic [N-1:0]                 s_axi_arlock,
  input  logic [N*AXI_CACHE_W-1:0]     s_axi_arcache,
  input  logic [N*AXI_PROT_W-1:0]      s_axi_arprot,
  input  logic [N*AXI_QOS_W-1:0]       s_axi_arqos,
  input  logic [N-1:0]                 s_axi_arvalid,
  output logic [N-1:0]                 s_axi_arready,

  output logic [N*S_ID_WIDTH-1:0]      s_axi_rid,
  output logic [N*DATA_WIDTH-1:0]      s_axi_rdata,
  output logic [N*AXI_RESP_W-1:0]      s_axi_rresp,
  output logic [N-1:0]                 s_axi_rlast,
  output logic [N-1:0]                 s_axi_rvalid,
  input  logic [N-1:0]                 s_axi_rready,

  // Downstream port
  output logic [M_ID_WIDTH-1:0]        m_axi_awid,
  output logic [ADDR_WIDTH-1:0]        m_axi_awaddr,
  output logic [AXI_LEN_W-1:0]         m_axi_awlen,
  output logic [AXI_SIZE_W-1:0]        m_axi_awsize,
  output logic [AXI_BURST_W-1:0]       m_axi_awburst,
  output logic                         m_axi_awlock,
  output logic [AXI_CACHE_W-1:0]       m_axi_awcache,
  output logic [AXI_PROT_W-1:0]        m_axi_awprot,
  output logic [AXI_QOS_W-1:0]         m_axi_awqos,
  output logic                         m_axi_awvalid,
  input  logic                         m_axi_awready,

  output logic [DATA_WIDTH-1:0]        m_axi_wdata,
  output logic [STRB_W-1:0]            m_axi_wstrb,
  output logic                         m_axi_wlast,
  output logic                         m_axi_wvalid,
  input  logic                         m_axi_wready,

  input  logic [M_ID_WIDTH-1:0]        m_axi_bid,
  input  logic [AXI_RESP_W-1:0]        m_axi_bresp,
  input  logic                         m_axi_bvalid,
  output logic                         m_axi_bready,

  output logic [M_ID_WIDTH-1:0]        m_axi_arid,
  output logic [ADDR_WIDTH-1:0]        m_axi_araddr,
  output logic [AXI_LEN_W-1:0]         m_axi_arlen,
  output logic [AXI_SIZE_W-1:0]        m_axi_arsize,
  output logic [AXI_BURST_W-1:0]       m_axi_arburst,
  output logic                         m_axi_arlock,
  output logic [AXI_CACHE_W-1:0]       m_axi_arcache,
  output logic [AXI_PROT_W-1:0]        m_axi_arprot,
  output logic [AXI_QOS_W-1:0]         m_axi_arqos,
  output logic                         m_axi_arvalid,
  input  logic                         m_axi_arready,

  input  logic [M_ID_WIDTH-1:0]        m_axi_rid,
  input  logic [DATA_WIDTH-1:0]        m_axi_rdata,
  input  logic [AXI_RESP_W-1:0]        m_axi_rresp,
  input  logic                         m_axi_rlast,
  input  logic                         m_axi_rvalid,
  output logic                         m_axi_rready
);

  // -------------------------------------------------------------------------
  // Elaboration checks (NFR-12): each names the parameter it rejects.

  if (NUM_MANAGERS < 2 || NUM_MANAGERS > 16) begin : gen_bad_num_managers
    $error("memscheduler: NUM_MANAGERS = %0d is outside 2 to 16", NUM_MANAGERS);
  end
  if (ADDR_WIDTH < 32 || ADDR_WIDTH > 64) begin : gen_bad_addr_width
    $error("memscheduler: ADDR_WIDTH = %0d is outside 32 to 64", ADDR_WIDTH);
  end
  if (!is_pow2(DATA_WIDTH) || DATA_WIDTH < 32 || DATA_WIDTH > 512) begin : gen_bad_data_width
    $error("memscheduler: DATA_WIDTH = %0d is not 32, 64, 128, 256 or 512", DATA_WIDTH);
  end
  if (S_ID_WIDTH < 1 || S_ID_WIDTH > 8) begin : gen_bad_s_id_width
    $error("memscheduler: S_ID_WIDTH = %0d is outside 1 to 8", S_ID_WIDTH);
  end
  if (!is_pow2(AR_QUEUE_DEPTH) || AR_QUEUE_DEPTH < 2 || AR_QUEUE_DEPTH > 16)
  begin : gen_bad_ar_queue_depth
    $error("memscheduler: AR_QUEUE_DEPTH = %0d is not 2, 4, 8 or 16", AR_QUEUE_DEPTH);
  end
  if (!is_pow2(AW_QUEUE_DEPTH) || AW_QUEUE_DEPTH < 2 || AW_QUEUE_DEPTH > 16)
  begin : gen_bad_aw_queue_depth
    $error("memscheduler: AW_QUEUE_DEPTH = %0d is not 2, 4, 8 or 16", AW_QUEUE_DEPTH);
  end
  if (!is_pow2(W_FIFO_DEPTH) || W_FIFO_DEPTH < 2 || W_FIFO_DEPTH > 256)
  begin : gen_bad_w_fifo_depth
    $error("memscheduler: W_FIFO_DEPTH = %0d is not a power of two from 2 to 256",
           W_FIFO_DEPTH);
  end
  if (R_BUF_DEPTH != 0 && (!is_pow2(R_BUF_DEPTH) || R_BUF_DEPTH < 2 || R_BUF_DEPTH > 256))
  begin : gen_bad_r_buf_depth
    $error("memscheduler: R_BUF_DEPTH = %0d is neither 0 nor a power of two from 2 to 256",
           R_BUF_DEPTH);
  end
  if (MAX_RD_OUTSTANDING < 1 || MAX_RD_OUTSTANDING > 255) begin : gen_bad_max_rd_outstanding
    $error("memscheduler: MAX_RD_OUTSTANDING = %0d is outside 1 to 255", MAX_RD_OUTSTANDING);
  end
  if (MAX_WR_OUTSTANDING < 1 || MAX_WR_OUTSTANDING > 255) begin : gen_bad_max_wr_outstanding
    $error("memscheduler: MAX_WR_OUTSTANDING = %0d is outside 1 to 255", MAX_WR_OUTSTANDING);
  end
  if (COUNTER_WIDTH < 32 || COUNTER_WIDTH > 64) begin : gen_bad_counter_width
    $error("memscheduler: COUNTER_WIDTH = %0d is outside 32 to 64", COUNTER_WIDTH);
  end

  // -------------------------------------------------------------------------
  // Register block and core

  glb_cfg_t              glb_cfg;
  mgr_cfg_t    [N-1:0]   mgr_cfg;
  mgr_status_t [N-1:0]   mgr_status;
  err_events_t           err;
  logic                  idle;
  logic                  tel_snapshot, tel_clear, tel_busy, tel_rd_en;
  logic [tel_index_width(N)-1:0]                          tel_rd_index;
  logic [COUNTER_WIDTH-1:0]                               tel_rd_data;
  logic [N-1:0][1:0][HEAD_WAIT_W-1:0]                     tel_wait_max;
  logic [COUNTER_WIDTH-1:0]                               tel_cycles, tel_w_hol;

  msch_csr #(
    .NUM_MANAGERS(NUM_MANAGERS), .ADDR_WIDTH(ADDR_WIDTH), .DATA_WIDTH(DATA_WIDTH),
    .S_ID_WIDTH(S_ID_WIDTH), .AR_QUEUE_DEPTH(AR_QUEUE_DEPTH), .AW_QUEUE_DEPTH(AW_QUEUE_DEPTH),
    .W_FIFO_DEPTH(W_FIFO_DEPTH), .R_BUF_DEPTH(R_BUF_DEPTH),
    .MAX_RD_OUTSTANDING(MAX_RD_OUTSTANDING), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING),
    .TELEMETRY_EN(TELEMETRY_EN), .COUNTER_WIDTH(COUNTER_WIDTH), .SOURCE_REV(SOURCE_REV)
  ) u_csr (
    .aclk, .aresetn,
    .s_axil_awaddr, .s_axil_awprot, .s_axil_awvalid, .s_axil_awready,
    .s_axil_wdata, .s_axil_wstrb, .s_axil_wvalid, .s_axil_wready,
    .s_axil_bresp, .s_axil_bvalid, .s_axil_bready,
    .s_axil_araddr, .s_axil_arprot, .s_axil_arvalid, .s_axil_arready,
    .s_axil_rdata, .s_axil_rresp, .s_axil_rvalid, .s_axil_rready,
    .irq, .glb_cfg, .mgr_cfg, .mgr_status, .idle, .err,
    .tel_snapshot, .tel_clear, .tel_busy, .tel_rd_en, .tel_rd_index, .tel_rd_data,
    .tel_wait_max, .tel_cycles, .tel_w_hol
  );

  msch_core #(
    .NUM_MANAGERS(NUM_MANAGERS), .ADDR_WIDTH(ADDR_WIDTH), .DATA_WIDTH(DATA_WIDTH),
    .S_ID_WIDTH(S_ID_WIDTH), .AR_QUEUE_DEPTH(AR_QUEUE_DEPTH), .AW_QUEUE_DEPTH(AW_QUEUE_DEPTH),
    .W_FIFO_DEPTH(W_FIFO_DEPTH), .R_BUF_DEPTH(R_BUF_DEPTH),
    .MAX_RD_OUTSTANDING(MAX_RD_OUTSTANDING), .MAX_WR_OUTSTANDING(MAX_WR_OUTSTANDING),
    .TELEMETRY_EN(TELEMETRY_EN), .COUNTER_WIDTH(COUNTER_WIDTH)
  ) u_core (
    .aclk, .aresetn,
    .s_axi_awid, .s_axi_awaddr, .s_axi_awlen, .s_axi_awsize, .s_axi_awburst, .s_axi_awlock,
    .s_axi_awcache, .s_axi_awprot, .s_axi_awqos, .s_axi_awvalid, .s_axi_awready,
    .s_axi_wdata, .s_axi_wstrb, .s_axi_wlast, .s_axi_wvalid, .s_axi_wready,
    .s_axi_bid, .s_axi_bresp, .s_axi_bvalid, .s_axi_bready,
    .s_axi_arid, .s_axi_araddr, .s_axi_arlen, .s_axi_arsize, .s_axi_arburst, .s_axi_arlock,
    .s_axi_arcache, .s_axi_arprot, .s_axi_arqos, .s_axi_arvalid, .s_axi_arready,
    .s_axi_rid, .s_axi_rdata, .s_axi_rresp, .s_axi_rlast, .s_axi_rvalid, .s_axi_rready,
    .m_axi_awid, .m_axi_awaddr, .m_axi_awlen, .m_axi_awsize, .m_axi_awburst, .m_axi_awlock,
    .m_axi_awcache, .m_axi_awprot, .m_axi_awqos, .m_axi_awvalid, .m_axi_awready,
    .m_axi_wdata, .m_axi_wstrb, .m_axi_wlast, .m_axi_wvalid, .m_axi_wready,
    .m_axi_bid, .m_axi_bresp, .m_axi_bvalid, .m_axi_bready,
    .m_axi_arid, .m_axi_araddr, .m_axi_arlen, .m_axi_arsize, .m_axi_arburst, .m_axi_arlock,
    .m_axi_arcache, .m_axi_arprot, .m_axi_arqos, .m_axi_arvalid, .m_axi_arready,
    .m_axi_rid, .m_axi_rdata, .m_axi_rresp, .m_axi_rlast, .m_axi_rvalid, .m_axi_rready,
    .glb_cfg, .mgr_cfg, .mgr_status, .idle, .err,
    .tel_snapshot, .tel_clear, .tel_busy, .tel_rd_en, .tel_rd_index, .tel_rd_data,
    .tel_wait_max, .tel_cycles, .tel_w_hol
  );

endmodule
