// Copyright (c) 2026 The MemScheduler authors
//
// tb_axi_checker: self-test bench for msch_axi_checker (T-CHK-1). Every AXI
// signal is a top-level input, so the test can drive both sides of the port
// (cocotbext-axi models, or a raw driver that injects violations) while the
// checker watches.
// Requirements: NFR-10

module tb_axi_checker
  import msch_pkg::*;
#(
  parameter int unsigned ADDR_WIDTH      = 32,
  parameter int unsigned DATA_WIDTH      = 32,
  parameter int unsigned ID_WIDTH        = 4,
  parameter int unsigned MAX_OUTSTANDING = 16
) (
  input logic [ID_WIDTH-1:0]     axi_awid,
  input logic [ADDR_WIDTH-1:0]   axi_awaddr,
  input logic [AXI_LEN_W-1:0]    axi_awlen,
  input logic [AXI_SIZE_W-1:0]   axi_awsize,
  input logic [AXI_BURST_W-1:0]  axi_awburst,
  input logic                    axi_awlock,
  input logic [AXI_CACHE_W-1:0]  axi_awcache,
  input logic [AXI_PROT_W-1:0]   axi_awprot,
  input logic [AXI_QOS_W-1:0]    axi_awqos,
  input logic                    axi_awvalid,
  input logic                    axi_awready,

  input logic [DATA_WIDTH-1:0]   axi_wdata,
  input logic [DATA_WIDTH/8-1:0] axi_wstrb,
  input logic                    axi_wlast,
  input logic                    axi_wvalid,
  input logic                    axi_wready,

  input logic [ID_WIDTH-1:0]     axi_bid,
  input logic [AXI_RESP_W-1:0]   axi_bresp,
  input logic                    axi_bvalid,
  input logic                    axi_bready,

  input logic [ID_WIDTH-1:0]     axi_arid,
  input logic [ADDR_WIDTH-1:0]   axi_araddr,
  input logic [AXI_LEN_W-1:0]    axi_arlen,
  input logic [AXI_SIZE_W-1:0]   axi_arsize,
  input logic [AXI_BURST_W-1:0]  axi_arburst,
  input logic                    axi_arlock,
  input logic [AXI_CACHE_W-1:0]  axi_arcache,
  input logic [AXI_PROT_W-1:0]   axi_arprot,
  input logic [AXI_QOS_W-1:0]    axi_arqos,
  input logic                    axi_arvalid,
  input logic                    axi_arready,

  input logic [ID_WIDTH-1:0]     axi_rid,
  input logic [DATA_WIDTH-1:0]   axi_rdata,
  input logic [AXI_RESP_W-1:0]   axi_rresp,
  input logic                    axi_rlast,
  input logic                    axi_rvalid,
  input logic                    axi_rready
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

  msch_axi_checker #(
    .ADDR_WIDTH(ADDR_WIDTH),
    .DATA_WIDTH(DATA_WIDTH),
    .ID_WIDTH(ID_WIDTH),
    .MAX_OUTSTANDING(MAX_OUTSTANDING)
  ) u_chk (
    .aclk, .aresetn,
    .awid(axi_awid), .awaddr(axi_awaddr), .awlen(axi_awlen), .awsize(axi_awsize),
    .awburst(axi_awburst), .awlock(axi_awlock), .awcache(axi_awcache), .awprot(axi_awprot),
    .awqos(axi_awqos), .awvalid(axi_awvalid), .awready(axi_awready),
    .wdata(axi_wdata), .wstrb(axi_wstrb), .wlast(axi_wlast), .wvalid(axi_wvalid),
    .wready(axi_wready),
    .bid(axi_bid), .bresp(axi_bresp), .bvalid(axi_bvalid), .bready(axi_bready),
    .arid(axi_arid), .araddr(axi_araddr), .arlen(axi_arlen), .arsize(axi_arsize),
    .arburst(axi_arburst), .arlock(axi_arlock), .arcache(axi_arcache), .arprot(axi_arprot),
    .arqos(axi_arqos), .arvalid(axi_arvalid), .arready(axi_arready),
    .rid(axi_rid), .rdata(axi_rdata), .rresp(axi_rresp), .rlast(axi_rlast),
    .rvalid(axi_rvalid), .rready(axi_rready)
  );

endmodule
