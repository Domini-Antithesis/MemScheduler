// Copyright (c) 2026 The MemScheduler authors
//
// msch_csr: the control port. The register block is generated from
// regs/memscheduler.rdl (rtl/csr/generated/msch_regs.sv); this glue
//   - holds the control port's READYs low while reset is applied,
//   - makes the windows of absent managers read zero and ignore writes,
//   - reports the parameters, live status and errors in read-only fields,
//   - keeps ERR_INFO and the registered interrupt,
//   - passes the telemetry commands to the core and shows its snapshot
//     registers, and
//   - hands the configuration fields to the core.
// Requirements: FR-11, FR-21, FR-25, FR-26, NFR-10

module msch_csr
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
  localparam int unsigned N      = NUM_MANAGERS,
  localparam int unsigned CTL_AW = 13            // the control window
) (
  input  logic                  aclk,
  input  logic                  aresetn,

  // AXI4-Lite control port
  input  logic [CTL_AW-1:0]     s_axil_awaddr,
  input  logic [2:0]            s_axil_awprot,
  input  logic                  s_axil_awvalid,
  output logic                  s_axil_awready,
  input  logic [31:0]           s_axil_wdata,
  input  logic [3:0]            s_axil_wstrb,
  input  logic                  s_axil_wvalid,
  output logic                  s_axil_wready,
  output logic [1:0]            s_axil_bresp,
  output logic                  s_axil_bvalid,
  input  logic                  s_axil_bready,
  input  logic [CTL_AW-1:0]     s_axil_araddr,
  input  logic [2:0]            s_axil_arprot,
  input  logic                  s_axil_arvalid,
  output logic                  s_axil_arready,
  output logic [31:0]           s_axil_rdata,
  output logic [1:0]            s_axil_rresp,
  output logic                  s_axil_rvalid,
  input  logic                  s_axil_rready,

  output logic                  irq,

  // Core
  output glb_cfg_t              glb_cfg,
  output mgr_cfg_t [N-1:0]      mgr_cfg,
  input  mgr_status_t [N-1:0]   mgr_status,
  input  logic                  idle,
  input  err_events_t           err,

  // Telemetry
  output logic                  tel_snapshot,
  output logic                  tel_clear,
  input  logic [N-1:0][1:0][TEL_COUNTERS-1:0][COUNTER_WIDTH-1:0] tel_cnt,
  input  logic [N-1:0][1:0][HEAD_WAIT_W-1:0]                     tel_wait_max,
  input  logic [COUNTER_WIDTH-1:0]                               tel_cycles,
  input  logic [COUNTER_WIDTH-1:0]                               tel_w_hol
);

  localparam int unsigned NUM_ERR = 5;   // ERR_STATUS bits

  // Configuration of absent managers' windows is not used: its fields are
  // part of the generated interface.
  /* verilator lint_off UNUSEDSIGNAL */
  msch_regs_pkg::memscheduler__out_t hwif_out;
  /* verilator lint_on UNUSEDSIGNAL */
  msch_regs_pkg::memscheduler__in_t  hwif_in;

  logic run_q;
  always_ff @(posedge aclk) run_q <= aresetn;

  // -------------------------------------------------------------------------
  // Control port

  // Every manager window has its fields in the generated block, so that the
  // map is the same for every configuration. The window of a manager that
  // does not exist is moved onto an unmapped address: reads return zero and
  // writes are ignored, with an OKAY response. Window i starts
  // at (i + 1) × 0x100, and 0x1F00 lies above the last window.
  function automatic logic [CTL_AW-1:0] present_window(input logic [CTL_AW-1:0] addr);
    if (32'(addr[CTL_AW-1:8]) > N && 32'(addr[CTL_AW-1:8]) <= 16) begin
      return {5'h1F, addr[7:0]};
    end
    return addr;
  endfunction

  logic regs_awready, regs_wready, regs_arready;

  // The generated interface takes requests from reset onwards; the control
  // port's READYs stay low until reset is released. All are
  // registers, so no READY depends on a VALID (NFR-10).
  msch_regs u_regs (
    .clk(aclk), .rst_n(aresetn),
    .s_axil_awready(regs_awready), .s_axil_awvalid(s_axil_awvalid && run_q),
    .s_axil_awaddr(present_window(s_axil_awaddr)), .s_axil_awprot,
    .s_axil_wready(regs_wready), .s_axil_wvalid(s_axil_wvalid && run_q),
    .s_axil_wdata, .s_axil_wstrb,
    .s_axil_bready, .s_axil_bvalid, .s_axil_bresp,
    .s_axil_arready(regs_arready), .s_axil_arvalid(s_axil_arvalid && run_q),
    .s_axil_araddr(present_window(s_axil_araddr)), .s_axil_arprot,
    .s_axil_rready, .s_axil_rvalid, .s_axil_rdata, .s_axil_rresp,
    .hwif_in, .hwif_out
  );

  assign s_axil_awready = regs_awready && run_q;
  assign s_axil_wready  = regs_wready && run_q;
  assign s_axil_arready = regs_arready && run_q;

  // -------------------------------------------------------------------------
  // Errors and interrupt

  logic [NUM_ERR-1:0] err_now, err_status, err_enable;
  logic               err_status_zero;
  logic [2:0]         info_type_q;
  logic [3:0]         info_mgr_q;
  logic [11:0]        info_id_q;
  logic               info_valid_q;
  logic               irq_q;

  // Bit order of ERR_STATUS.
  assign err_now = {err.wlast_mismatch, err.b_unexpected, err.b_id_invalid,
                    err.r_unexpected, err.r_id_invalid};
  assign err_status = {hwif_out.err_status.wlast_mismatch.value,
                       hwif_out.err_status.b_unexpected.value,
                       hwif_out.err_status.b_id_invalid.value,
                       hwif_out.err_status.r_unexpected.value,
                       hwif_out.err_status.r_id_invalid.value};
  assign err_enable = {hwif_out.irq_en.wlast_mismatch.value,
                       hwif_out.irq_en.b_unexpected.value,
                       hwif_out.irq_en.b_id_invalid.value,
                       hwif_out.irq_en.r_unexpected.value,
                       hwif_out.irq_en.r_id_invalid.value};
  assign err_status_zero = (err_status == '0);

  // ERR_INFO holds the first error seen while ERR_STATUS is zero; of errors
  // in the same cycle, the lowest bit. It clears in the cycle after
  // ERR_STATUS becomes zero.
  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      info_valid_q <= 1'b0;
      info_type_q  <= '0;
      info_mgr_q   <= '0;
      info_id_q    <= '0;
    end else if (err_status_zero && err_now != '0) begin
      info_valid_q <= 1'b1;
      if (err.r_id_invalid || err.r_unexpected) begin
        info_type_q <= err.r_id_invalid ? 3'd0 : 3'd1;
        info_mgr_q  <= 4'(err.r_id >> S_ID_WIDTH);
        info_id_q   <= err.r_id;
      end else if (err.b_id_invalid || err.b_unexpected) begin
        info_type_q <= err.b_id_invalid ? 3'd2 : 3'd3;
        info_mgr_q  <= 4'(err.b_id >> S_ID_WIDTH);
        info_id_q   <= err.b_id;
      end else begin
        info_type_q <= 3'd4;
        info_mgr_q  <= err.wlast_mgr;
        info_id_q   <= '0;
      end
    end else if (err_status_zero) begin
      info_valid_q <= 1'b0;
      info_type_q  <= '0;
      info_mgr_q   <= '0;
      info_id_q    <= '0;
    end
  end

  // A level interrupt from a register: low while reset is applied.
  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      irq_q <= 1'b0;
    end else begin
      irq_q <= |(err_status & err_enable);
    end
  end

  assign irq = irq_q;

  // -------------------------------------------------------------------------
  // Read-only fields driven by the design

  always_comb begin
    // Absent managers read zero and their windows take no writes; without
    // telemetry its words read zero.
    hwif_in = '{default: '0};

    hwif_in.hw_cfg0.num_managers.next    = 5'(N);
    hwif_in.hw_cfg0.s_id_width.next      = 4'(S_ID_WIDTH);
    hwif_in.hw_cfg0.data_bytes_log2.next = 3'($clog2(DATA_WIDTH / 8));
    hwif_in.hw_cfg0.addr_width.next      = 8'(ADDR_WIDTH);
    hwif_in.hw_cfg0.telemetry.next       = TELEMETRY_EN;
    hwif_in.hw_cfg0.counter_width.next   = TELEMETRY_EN ? 7'(COUNTER_WIDTH) : '0;

    hwif_in.hw_cfg1.ar_queue_depth_log2.next = 4'($clog2(AR_QUEUE_DEPTH));
    hwif_in.hw_cfg1.aw_queue_depth_log2.next = 4'($clog2(AW_QUEUE_DEPTH));
    hwif_in.hw_cfg1.w_fifo_depth_log2.next   = 4'($clog2(W_FIFO_DEPTH));
    hwif_in.hw_cfg1.r_buf_depth_log2.next    = 4'((R_BUF_DEPTH > 0) ? $clog2(R_BUF_DEPTH) : 0);
    hwif_in.hw_cfg1.max_rd_outstanding.next  = 8'(MAX_RD_OUTSTANDING);
    hwif_in.hw_cfg1.max_wr_outstanding.next  = 8'(MAX_WR_OUTSTANDING);

    hwif_in.source_rev.value.next = SOURCE_REV;

    hwif_in.status.idle.next = idle;

    // Telemetry snapshots: bits [COUNTER_WIDTH-1:0] of a 64-bit pair.
    {hwif_in.cycles_hi.value.next, hwif_in.cycles_lo.value.next}           = 64'(tel_cycles);
    {hwif_in.w_hol_stall_hi.value.next, hwif_in.w_hol_stall_lo.value.next} = 64'(tel_w_hol);
    hwif_in.status.irq.next  = irq_q;

    hwif_in.err_status.r_id_invalid.hwset   = err.r_id_invalid;
    hwif_in.err_status.r_unexpected.hwset   = err.r_unexpected;
    hwif_in.err_status.b_id_invalid.hwset   = err.b_id_invalid;
    hwif_in.err_status.b_unexpected.hwset   = err.b_unexpected;
    hwif_in.err_status.wlast_mismatch.hwset = err.wlast_mismatch;

    hwif_in.err_info.err_type.next = info_type_q;
    hwif_in.err_info.mgr.next      = info_mgr_q;
    hwif_in.err_info.dn_id.next    = info_id_q;
    hwif_in.err_info.valid.next    = info_valid_q;

    for (int unsigned i = 0; i < N; i++) begin
      hwif_in.mgr[i].mgr_status0.ar_level.next       = mgr_status[i].ar_level;
      hwif_in.mgr[i].mgr_status0.aw_level.next       = mgr_status[i].aw_level;
      hwif_in.mgr[i].mgr_status0.w_level.next        = mgr_status[i].w_level;
      hwif_in.mgr[i].mgr_status1.rd_outstanding.next = mgr_status[i].rd_outstanding;
      hwif_in.mgr[i].mgr_status1.wr_outstanding.next = mgr_status[i].wr_outstanding;
      hwif_in.mgr[i].mgr_status1.idle.next           = mgr_status[i].idle;
      // Sign-extended to the register width.
      hwif_in.mgr[i].rd_tb_level.value.next          = 32'(mgr_status[i].rd_tb_level);
      hwif_in.mgr[i].wr_tb_level.value.next          = 32'(mgr_status[i].wr_tb_level);

      {hwif_in.mgr[i].rd_reqs_hi.value.next, hwif_in.mgr[i].rd_reqs_lo.value.next} =
          64'(tel_cnt[i][DIR_RD][TEL_REQS]);
      {hwif_in.mgr[i].rd_bytes_hi.value.next, hwif_in.mgr[i].rd_bytes_lo.value.next} =
          64'(tel_cnt[i][DIR_RD][TEL_BYTES]);
      {hwif_in.mgr[i].rd_occ_acc_hi.value.next, hwif_in.mgr[i].rd_occ_acc_lo.value.next} =
          64'(tel_cnt[i][DIR_RD][TEL_OCC_ACC]);
      {hwif_in.mgr[i].rd_queue_acc_hi.value.next, hwif_in.mgr[i].rd_queue_acc_lo.value.next} =
          64'(tel_cnt[i][DIR_RD][TEL_QUEUE_ACC]);
      {hwif_in.mgr[i].rd_stall_down_hi.value.next, hwif_in.mgr[i].rd_stall_down_lo.value.next} =
          64'(tel_cnt[i][DIR_RD][TEL_STALL_DOWN]);
      {hwif_in.mgr[i].rd_stall_limit_hi.value.next, hwif_in.mgr[i].rd_stall_limit_lo.value.next} =
          64'(tel_cnt[i][DIR_RD][TEL_STALL_LIMIT]);
      {hwif_in.mgr[i].rd_stall_budget_hi.value.next,
       hwif_in.mgr[i].rd_stall_budget_lo.value.next} = 64'(tel_cnt[i][DIR_RD][TEL_STALL_BUDGET]);
      {hwif_in.mgr[i].rd_stall_arb_hi.value.next, hwif_in.mgr[i].rd_stall_arb_lo.value.next} =
          64'(tel_cnt[i][DIR_RD][TEL_STALL_ARB]);
      hwif_in.mgr[i].rd_head_wait_max.value.next = tel_wait_max[i][DIR_RD];

      {hwif_in.mgr[i].wr_reqs_hi.value.next, hwif_in.mgr[i].wr_reqs_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_REQS]);
      {hwif_in.mgr[i].wr_bytes_hi.value.next, hwif_in.mgr[i].wr_bytes_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_BYTES]);
      {hwif_in.mgr[i].wr_occ_acc_hi.value.next, hwif_in.mgr[i].wr_occ_acc_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_OCC_ACC]);
      {hwif_in.mgr[i].wr_queue_acc_hi.value.next, hwif_in.mgr[i].wr_queue_acc_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_QUEUE_ACC]);
      {hwif_in.mgr[i].wr_stall_down_hi.value.next, hwif_in.mgr[i].wr_stall_down_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_STALL_DOWN]);
      {hwif_in.mgr[i].wr_stall_limit_hi.value.next, hwif_in.mgr[i].wr_stall_limit_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_STALL_LIMIT]);
      {hwif_in.mgr[i].wr_stall_budget_hi.value.next,
       hwif_in.mgr[i].wr_stall_budget_lo.value.next} = 64'(tel_cnt[i][DIR_WR][TEL_STALL_BUDGET]);
      {hwif_in.mgr[i].wr_stall_arb_hi.value.next, hwif_in.mgr[i].wr_stall_arb_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_STALL_ARB]);
      {hwif_in.mgr[i].wr_stall_wdata_hi.value.next, hwif_in.mgr[i].wr_stall_wdata_lo.value.next} =
          64'(tel_cnt[i][DIR_WR][TEL_STALL_WDATA]);
      hwif_in.mgr[i].wr_head_wait_max.value.next = tel_wait_max[i][DIR_WR];

      // Software writes reach the configuration of present managers only.
      // Accesses to absent windows are already redirected (above); with
      // their write enables tied low as well, the storage of those windows
      // provably keeps its reset value, and synthesis removes it.
      hwif_in.mgr[i].mgr_ctrl.enable.swwe        = 1'b1;
      hwif_in.mgr[i].mgr_ctrl.prio.swwe          = 1'b1;
      hwif_in.mgr[i].mgr_ctrl.rd_tb_en.swwe      = 1'b1;
      hwif_in.mgr[i].mgr_ctrl.wr_tb_en.swwe      = 1'b1;
      hwif_in.mgr[i].mgr_ctrl.wgate_en.swwe      = 1'b1;
      hwif_in.mgr[i].mgr_ctrl.qos_ovr_en.swwe    = 1'b1;
      hwif_in.mgr[i].mgr_ctrl.qos_ovr_value.swwe = 1'b1;
      hwif_in.mgr[i].mgr_stride.stride.swwe      = 1'b1;
      hwif_in.mgr[i].mgr_limit.rd_limit.swwe     = 1'b1;
      hwif_in.mgr[i].mgr_limit.wr_limit.swwe     = 1'b1;
      hwif_in.mgr[i].rd_tb_rate.rate.swwe        = 1'b1;
      hwif_in.mgr[i].rd_tb_cap.cap.swwe          = 1'b1;
      hwif_in.mgr[i].wr_tb_rate.rate.swwe        = 1'b1;
      hwif_in.mgr[i].wr_tb_cap.cap.swwe          = 1'b1;
    end
  end

  // -------------------------------------------------------------------------
  // Telemetry commands: CMD bits are one-cycle pulses.

  assign tel_snapshot = hwif_out.cmd.snapshot.value;
  assign tel_clear    = hwif_out.cmd.clear.value;

  // The read snapshot has no write-data stall counter.
  logic unused_tel;
  always_comb begin
    unused_tel = 1'b0;
    for (int unsigned i = 0; i < N; i++) unused_tel ^= ^tel_cnt[i][DIR_RD][TEL_STALL_WDATA];
  end

  // -------------------------------------------------------------------------
  // Configuration for the core

  assign glb_cfg = '{
    enable:     hwif_out.ctrl.enable.value,
    rd_cost:    hwif_out.ctrl.rd_cost.value,
    wr_cost:    hwif_out.ctrl.wr_cost.value,
    reg_period: hwif_out.reg_period.period.value
  };

  for (genvar i = 0; i < N; i++) begin : gen_mgr_cfg
    assign mgr_cfg[i] = '{
      enable:        hwif_out.mgr[i].mgr_ctrl.enable.value,
      prio:          hwif_out.mgr[i].mgr_ctrl.prio.value,
      stride:        hwif_out.mgr[i].mgr_stride.stride.value,
      wgate_en:      hwif_out.mgr[i].mgr_ctrl.wgate_en.value,
      qos_ovr_en:    hwif_out.mgr[i].mgr_ctrl.qos_ovr_en.value,
      qos_ovr_value: hwif_out.mgr[i].mgr_ctrl.qos_ovr_value.value,
      rd: '{
        limit:   hwif_out.mgr[i].mgr_limit.rd_limit.value,
        tb_en:   hwif_out.mgr[i].mgr_ctrl.rd_tb_en.value,
        tb_rate: hwif_out.mgr[i].rd_tb_rate.rate.value,
        tb_cap:  hwif_out.mgr[i].rd_tb_cap.cap.value
      },
      wr: '{
        limit:   hwif_out.mgr[i].mgr_limit.wr_limit.value,
        tb_en:   hwif_out.mgr[i].mgr_ctrl.wr_tb_en.value,
        tb_rate: hwif_out.mgr[i].wr_tb_rate.rate.value,
        tb_cap:  hwif_out.mgr[i].wr_tb_cap.cap.value
      }
    };
  end

endmodule
