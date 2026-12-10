// Copyright (c) 2026 The MemScheduler authors
//
// msch_csr: the control port. The register block is generated from
// regs/memscheduler.rdl (rtl/csr/generated/msch_regs.sv); this glue
//   - holds the control port's READYs low while reset is applied,
//   - makes the windows of absent managers read zero and ignore writes,
//   - reports the parameters, live status and errors in read-only fields,
//   - keeps ERR_INFO and the registered interrupt,
//   - passes the telemetry commands to the core, holding one that arrives
//     while the last is being applied, and answers reads of the snapshot
//     words, external to the generated block, once it is, and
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
  input  logic                  tel_busy,
  output logic                  tel_rd_en,
  output logic [tel_index_width(N)-1:0]                          tel_rd_index,
  input  logic [COUNTER_WIDTH-1:0]                               tel_rd_data,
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

  // The answer to a read of a telemetry snapshot word (below).
  logic        snap_ack;
  logic [31:0] snap_word;
  localparam int unsigned MGR_W = (N > 1) ? $clog2(N) : 1;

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
  err_events_t        err_q;

  // The error events pass through one register first, for timing: the
  // W channel's ownership lookup ends here otherwise (NFR-7). A flag is
  // set one cycle after its event.
  always_ff @(posedge aclk) begin
    if (!aresetn) err_q <= '0;
    else          err_q <= err;
  end

  // Bit order of ERR_STATUS.
  assign err_now = {err_q.wlast_mismatch, err_q.b_unexpected, err_q.b_id_invalid,
                    err_q.r_unexpected, err_q.r_id_invalid};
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
      if (err_q.r_id_invalid || err_q.r_unexpected) begin
        info_type_q <= err_q.r_id_invalid ? 3'd0 : 3'd1;
        info_mgr_q  <= 4'(err_q.r_id >> S_ID_WIDTH);
        info_id_q   <= err_q.r_id;
      end else if (err_q.b_id_invalid || err_q.b_unexpected) begin
        info_type_q <= err_q.b_id_invalid ? 3'd2 : 3'd3;
        info_mgr_q  <= 4'(err_q.b_id >> S_ID_WIDTH);
        info_id_q   <= err_q.b_id;
      end else begin
        info_type_q <= 3'd4;
        info_mgr_q  <= err_q.wlast_mgr;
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
    hwif_in.cycles_lo.rd_ack        = snap_ack;
    hwif_in.cycles_lo.rd_data.value = snap_word;
    hwif_in.cycles_hi.rd_ack        = snap_ack;
    hwif_in.cycles_hi.rd_data.value = snap_word;
    hwif_in.w_hol_stall_lo.rd_ack        = snap_ack;
    hwif_in.w_hol_stall_lo.rd_data.value = snap_word;
    hwif_in.w_hol_stall_hi.rd_ack        = snap_ack;
    hwif_in.w_hol_stall_hi.rd_data.value = snap_word;

    hwif_in.status.irq.next  = irq_q;

    hwif_in.err_status.r_id_invalid.hwset   = err_q.r_id_invalid;
    hwif_in.err_status.r_unexpected.hwset   = err_q.r_unexpected;
    hwif_in.err_status.b_id_invalid.hwset   = err_q.b_id_invalid;
    hwif_in.err_status.b_unexpected.hwset   = err_q.b_unexpected;
    hwif_in.err_status.wlast_mismatch.hwset = err_q.wlast_mismatch;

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

      // Telemetry snapshot words: answered below.
      hwif_in.mgr[i].rd_reqs_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_reqs_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_reqs_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_reqs_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_bytes_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_bytes_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_bytes_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_bytes_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_occ_acc_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_occ_acc_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_occ_acc_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_occ_acc_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_queue_acc_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_queue_acc_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_queue_acc_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_queue_acc_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_down_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_down_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_down_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_down_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_limit_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_limit_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_limit_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_limit_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_budget_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_budget_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_budget_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_budget_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_arb_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_arb_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_stall_arb_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_stall_arb_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].rd_head_wait_max.rd_ack         = snap_ack;
      hwif_in.mgr[i].rd_head_wait_max.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_reqs_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_reqs_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_reqs_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_reqs_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_bytes_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_bytes_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_bytes_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_bytes_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_occ_acc_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_occ_acc_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_occ_acc_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_occ_acc_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_queue_acc_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_queue_acc_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_queue_acc_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_queue_acc_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_down_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_down_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_down_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_down_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_limit_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_limit_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_limit_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_limit_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_budget_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_budget_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_budget_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_budget_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_arb_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_arb_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_arb_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_arb_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_wdata_lo.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_wdata_lo.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_stall_wdata_hi.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_stall_wdata_hi.rd_data.value  = snap_word;
      hwif_in.mgr[i].wr_head_wait_max.rd_ack         = snap_ack;
      hwif_in.mgr[i].wr_head_wait_max.rd_data.value  = snap_word;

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
  // Telemetry commands: CMD bits are one-cycle pulses. Telemetry
  // applies a command over one sweep of its counters; a
  // command written meanwhile is held until the sweep is over, and commands
  // held together act as one, the snapshot before the clear.

  logic want_snap, want_clr, cmd_go, held_snap_q, held_clr_q;

  assign want_snap    = held_snap_q || hwif_out.cmd.snapshot.value;
  assign want_clr     = held_clr_q || hwif_out.cmd.clear.value;
  assign cmd_go       = !tel_busy;
  assign tel_snapshot = want_snap && cmd_go;
  assign tel_clear    = want_clr && cmd_go;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      held_snap_q <= 1'b0;
      held_clr_q  <= 1'b0;
    end else begin
      held_snap_q <= want_snap && !cmd_go;
      held_clr_q  <= want_clr && !cmd_go;
    end
  end

  // -------------------------------------------------------------------------
  // Telemetry snapshot words. They are external registers of the
  // generated block: it raises one word's req and waits for rd_ack, with
  // rd_data, which may come any number of cycles later. A read waits while
  // a command is held or being applied, so that every word it returns
  // belongs to the latest snapshot. The per-manager counters come from the
  // snapshot RAM, read in the cycle before the answer; the others from
  // snapshot registers. Without telemetry every word reads zero.

  localparam int unsigned WORDS = 36;   // snapshot words of one window

  typedef enum logic [1:0] {SRC_CNT, SRC_WAIT, SRC_CYCLES, SRC_W_HOL} snap_src_e;

  typedef struct packed {
    snap_src_e  src;
    logic       dir;   // per-manager words
    logic [3:0] cnt;   // TEL_*
    logic       hi;    // bits [63:32] of the value
  } snap_word_t;

  // Word k of a manager window, in address order.
  function automatic snap_word_t word_of(input int unsigned k);
    case (k)
     0: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd0, hi: 1'b0};
     1: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd0, hi: 1'b1};
     2: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd1, hi: 1'b0};
     3: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd1, hi: 1'b1};
     4: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd2, hi: 1'b0};
     5: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd2, hi: 1'b1};
     6: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd3, hi: 1'b0};
     7: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd3, hi: 1'b1};
     8: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd4, hi: 1'b0};
     9: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd4, hi: 1'b1};
    10: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd5, hi: 1'b0};
    11: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd5, hi: 1'b1};
    12: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd6, hi: 1'b0};
    13: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd6, hi: 1'b1};
    14: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd7, hi: 1'b0};
    15: word_of = '{src: SRC_CNT, dir: 1'd0, cnt: 4'd7, hi: 1'b1};
    16: word_of = '{src: SRC_WAIT, dir: 1'd0, cnt: 4'd0, hi: 1'b0};
    17: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd0, hi: 1'b0};
    18: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd0, hi: 1'b1};
    19: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd1, hi: 1'b0};
    20: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd1, hi: 1'b1};
    21: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd2, hi: 1'b0};
    22: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd2, hi: 1'b1};
    23: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd3, hi: 1'b0};
    24: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd3, hi: 1'b1};
    25: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd4, hi: 1'b0};
    26: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd4, hi: 1'b1};
    27: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd5, hi: 1'b0};
    28: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd5, hi: 1'b1};
    29: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd6, hi: 1'b0};
    30: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd6, hi: 1'b1};
    31: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd7, hi: 1'b0};
    32: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd7, hi: 1'b1};
    33: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd8, hi: 1'b0};
    34: word_of = '{src: SRC_CNT, dir: 1'd1, cnt: 4'd8, hi: 1'b1};
    35: word_of = '{src: SRC_WAIT, dir: 1'd1, cnt: 4'd0, hi: 1'b0};
    default: word_of = '{src: SRC_CNT, dir: 1'b0, cnt: 4'd0, hi: 1'b0};
    endcase
  endfunction

  logic [N-1:0][WORDS-1:0] win_req;
  logic [3:0]              glb_req;   // CYCLES LO/HI, W_HOL_STALL LO/HI

  always_comb begin
    for (int unsigned i = 0; i < N; i++) begin
      win_req[i][0] = hwif_out.mgr[i].rd_reqs_lo.req;
      win_req[i][1] = hwif_out.mgr[i].rd_reqs_hi.req;
      win_req[i][2] = hwif_out.mgr[i].rd_bytes_lo.req;
      win_req[i][3] = hwif_out.mgr[i].rd_bytes_hi.req;
      win_req[i][4] = hwif_out.mgr[i].rd_occ_acc_lo.req;
      win_req[i][5] = hwif_out.mgr[i].rd_occ_acc_hi.req;
      win_req[i][6] = hwif_out.mgr[i].rd_queue_acc_lo.req;
      win_req[i][7] = hwif_out.mgr[i].rd_queue_acc_hi.req;
      win_req[i][8] = hwif_out.mgr[i].rd_stall_down_lo.req;
      win_req[i][9] = hwif_out.mgr[i].rd_stall_down_hi.req;
      win_req[i][10] = hwif_out.mgr[i].rd_stall_limit_lo.req;
      win_req[i][11] = hwif_out.mgr[i].rd_stall_limit_hi.req;
      win_req[i][12] = hwif_out.mgr[i].rd_stall_budget_lo.req;
      win_req[i][13] = hwif_out.mgr[i].rd_stall_budget_hi.req;
      win_req[i][14] = hwif_out.mgr[i].rd_stall_arb_lo.req;
      win_req[i][15] = hwif_out.mgr[i].rd_stall_arb_hi.req;
      win_req[i][16] = hwif_out.mgr[i].rd_head_wait_max.req;
      win_req[i][17] = hwif_out.mgr[i].wr_reqs_lo.req;
      win_req[i][18] = hwif_out.mgr[i].wr_reqs_hi.req;
      win_req[i][19] = hwif_out.mgr[i].wr_bytes_lo.req;
      win_req[i][20] = hwif_out.mgr[i].wr_bytes_hi.req;
      win_req[i][21] = hwif_out.mgr[i].wr_occ_acc_lo.req;
      win_req[i][22] = hwif_out.mgr[i].wr_occ_acc_hi.req;
      win_req[i][23] = hwif_out.mgr[i].wr_queue_acc_lo.req;
      win_req[i][24] = hwif_out.mgr[i].wr_queue_acc_hi.req;
      win_req[i][25] = hwif_out.mgr[i].wr_stall_down_lo.req;
      win_req[i][26] = hwif_out.mgr[i].wr_stall_down_hi.req;
      win_req[i][27] = hwif_out.mgr[i].wr_stall_limit_lo.req;
      win_req[i][28] = hwif_out.mgr[i].wr_stall_limit_hi.req;
      win_req[i][29] = hwif_out.mgr[i].wr_stall_budget_lo.req;
      win_req[i][30] = hwif_out.mgr[i].wr_stall_budget_hi.req;
      win_req[i][31] = hwif_out.mgr[i].wr_stall_arb_lo.req;
      win_req[i][32] = hwif_out.mgr[i].wr_stall_arb_hi.req;
      win_req[i][33] = hwif_out.mgr[i].wr_stall_wdata_lo.req;
      win_req[i][34] = hwif_out.mgr[i].wr_stall_wdata_hi.req;
      win_req[i][35] = hwif_out.mgr[i].wr_head_wait_max.req;
    end
    glb_req[0] = hwif_out.cycles_lo.req;
    glb_req[1] = hwif_out.cycles_hi.req;
    glb_req[2] = hwif_out.w_hol_stall_lo.req;
    glb_req[3] = hwif_out.w_hol_stall_hi.req;
  end

  // The request of this cycle, if any: one word at a time.
  logic                    snap_req;
  snap_word_t              req_word;
  logic [MGR_W-1:0]         req_mgr;

  always_comb begin
    snap_req = (win_req != '0) || (glb_req != '0);
    req_word = '{src: SRC_CNT, dir: 1'b0, cnt: 4'd0, hi: 1'b0};
    req_mgr  = '0;
    for (int unsigned i = 0; i < N; i++) begin
      for (int unsigned k = 0; k < WORDS; k++) begin
        if (win_req[i][k]) begin
          req_word = word_of(k);
          req_mgr  = MGR_W'(i);
        end
      end
    end
    if (glb_req[0] || glb_req[1]) req_word = '{src: SRC_CYCLES, dir: 1'b0, cnt: 4'd0, hi: glb_req[1]};
    if (glb_req[2] || glb_req[3]) req_word = '{src: SRC_W_HOL, dir: 1'b0, cnt: 4'd0, hi: glb_req[3]};
  end

  logic                     snap_pend_q;
  snap_word_t               word_q;
  logic [MGR_W-1:0]         mgr_q;
  logic                     snap_ready;
  logic [63:0]              snap_value;

  assign snap_ready = !tel_busy && !want_snap && !want_clr;
  assign tel_rd_en  = snap_pend_q && snap_ready && !snap_ack;
  // (mgr × 2 + dir) × 9 + cnt, with shifts and adds: as a product, synthesis
  // took a DSP block for it (NFR-8 allows none).
  logic [31:0] pair_index;
  assign pair_index   = (32'(mgr_q) << 1) + 32'(word_q.dir);
  assign tel_rd_index = tel_index_width(N)'((pair_index << 3) + pair_index + 32'(word_q.cnt));
  if (TEL_COUNTERS != 9) begin : gen_check_counters
    $error("msch_csr: tel_rd_index multiplies by 9 = TEL_COUNTERS");
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      snap_pend_q <= 1'b0;
      snap_ack    <= 1'b0;
      word_q      <= '{src: SRC_CNT, dir: 1'b0, cnt: 4'd0, hi: 1'b0};
      mgr_q       <= '0;
    end else begin
      snap_ack <= tel_rd_en;   // the RAM's word is ready in the next cycle
      if (snap_req) begin
        snap_pend_q <= 1'b1;
        word_q      <= req_word;
        mgr_q       <= req_mgr;
      end else if (snap_ack) begin
        snap_pend_q <= 1'b0;
      end
    end
  end

  always_comb begin
    case (word_q.src)
      SRC_CNT:    snap_value = 64'(tel_rd_data);
      SRC_WAIT:   snap_value = 64'(tel_wait_max[mgr_q][word_q.dir]);
      SRC_CYCLES: snap_value = 64'(tel_cycles);
      default:    snap_value = 64'(tel_w_hol);
    endcase
    snap_word = word_q.hi ? snap_value[63:32] : snap_value[31:0];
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
