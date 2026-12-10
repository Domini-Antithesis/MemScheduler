// Copyright (c) 2026 The MemScheduler authors
//
// tb_coverage: the functional coverage bins that need internal
// state, kept as sticky bits at simulator speed: queue levels, outstanding
// counts, stall causes, the oversized-read mode, cost unit × level mix, level
// changes, token-bucket levels, error types, telemetry commands, drain and
// reset during traffic. The bits are never reset, so a test that resets the
// bench keeps what it covered before. verif/tb/coverage.py reads them at the
// end of each test, together with the bins it counts from port events.

module tb_coverage
  import msch_pkg::*;
#(
  parameter int unsigned N                  = 4,
  parameter int unsigned W_FIFO_DEPTH       = 16,
  parameter int unsigned R_BUF_DEPTH        = 32,
  parameter int unsigned MAX_RD_OUTSTANDING = 8,
  parameter int unsigned MAX_WR_OUTSTANDING = 8
) (
  input  logic aclk,
  input  logic aresetn
);

  // [direction]: DIR_RD, DIR_WR. Queue levels: bit l set once a queue held l
  // (one bit per value of the 5-bit level; bits above the depth stay 0).
  logic [31:0]             ar_level_seen;
  logic [31:0]             aw_level_seen;
  logic                    w_fifo_full;
  // Outstanding count: [0] zero, [1] between zero and the cap, [2] at the cap.
  logic [1:0][2:0]         outstanding_seen;
  // Stall causes, indexed by stall_e.
  logic [1:0][7:0]         stall_seen;
  logic                    oversized_seen;
  // Commits: [direction][cost unit][1 if the eligible managers spanned more
  // than one level].
  logic [1:0][3:0][1:0]    cost_mix_seen;
  logic [1:0]              level_change_seen;
  // Token bucket while enabled: [0] empty (≤ 0), [1] between, [2] full (CAP).
  logic [1:0][2:0]         bucket_seen;
  logic [4:0]              error_seen;   // ERR_STATUS bit order
  logic                    snapshot_and_clear_seen;
  // Telemetry busy with a sweep: a command waited for it, and a
  // counter read waited for it.
  logic                    command_held_seen;
  logic                    read_held_seen;
  logic                    drain_busy_seen;
  logic                    reset_busy_seen;

  // Reset during traffic: reset applied while MemScheduler was not idle.
  logic was_running, was_idle;

  // Sticky: cleared once at time 0 and never by reset. Plain always blocks,
  // not always_ff, because the initial block writes the same variables.
  initial begin
    ar_level_seen           = '0;
    aw_level_seen           = '0;
    w_fifo_full             = 1'b0;
    outstanding_seen        = '0;
    stall_seen              = '0;
    oversized_seen          = 1'b0;
    cost_mix_seen           = '0;
    level_change_seen       = '0;
    bucket_seen             = '0;
    error_seen              = '0;
    snapshot_and_clear_seen = 1'b0;
    command_held_seen       = 1'b0;
    read_held_seen          = 1'b0;
    drain_busy_seen         = 1'b0;
    reset_busy_seen         = 1'b0;
    was_running             = 1'b0;
    was_idle                = 1'b1;
  end

  always @(posedge aclk) begin
    was_running <= aresetn;
    was_idle    <= tb_memscheduler.u_dut.u_core.idle;
    if (was_running && !aresetn && !was_idle) reset_busy_seen <= 1'b1;
  end

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    mgr_status_t st;
    mgr_cfg_t    cfg;
    int unsigned rd_cap, wr_cap;
    assign st     = tb_memscheduler.u_dut.u_core.mgr_status[i];
    assign cfg    = tb_memscheduler.u_dut.u_core.mgr_cfg[i];
    assign rd_cap = (32'(cfg.rd.limit) < MAX_RD_OUTSTANDING) ? 32'(cfg.rd.limit) : MAX_RD_OUTSTANDING;
    assign wr_cap = (32'(cfg.wr.limit) < MAX_WR_OUTSTANDING) ? 32'(cfg.wr.limit) : MAX_WR_OUTSTANDING;

    always @(posedge aclk) begin
      if (aresetn) begin
        ar_level_seen[st.ar_level] <= 1'b1;
        aw_level_seen[st.aw_level] <= 1'b1;
        if (32'(st.w_level) == W_FIFO_DEPTH) w_fifo_full <= 1'b1;

        if (st.rd_outstanding == '0)                    outstanding_seen[DIR_RD][0] <= 1'b1;
        else if (rd_cap > 0 && 32'(st.rd_outstanding) >= rd_cap) outstanding_seen[DIR_RD][2] <= 1'b1;
        else                                            outstanding_seen[DIR_RD][1] <= 1'b1;
        if (st.wr_outstanding == '0)                    outstanding_seen[DIR_WR][0] <= 1'b1;
        else if (wr_cap > 0 && 32'(st.wr_outstanding) >= wr_cap) outstanding_seen[DIR_WR][2] <= 1'b1;
        else                                            outstanding_seen[DIR_WR][1] <= 1'b1;

        stall_seen[DIR_RD][tb_memscheduler.u_dut.u_core.rd_stall[i]] <= 1'b1;
        stall_seen[DIR_WR][tb_memscheduler.u_dut.u_core.wr_stall[i]] <= 1'b1;

        if (cfg.rd.tb_en) begin
          if (st.rd_tb_level <= 0)                              bucket_seen[DIR_RD][0] <= 1'b1;
          else if (st.rd_tb_level >= $signed(TB_W'(cfg.rd.tb_cap))) bucket_seen[DIR_RD][2] <= 1'b1;
          else                                                  bucket_seen[DIR_RD][1] <= 1'b1;
        end
        if (cfg.wr.tb_en) begin
          if (st.wr_tb_level <= 0)                              bucket_seen[DIR_WR][0] <= 1'b1;
          else if (st.wr_tb_level >= $signed(TB_W'(cfg.wr.tb_cap))) bucket_seen[DIR_WR][2] <= 1'b1;
          else                                                  bucket_seen[DIR_WR][1] <= 1'b1;
        end
      end
    end

    if (R_BUF_DEPTH > 0) begin : gen_oversized
      always @(posedge aclk) begin
        if (aresetn && tb_memscheduler.u_dut.u_core.gen_mgr[i].u_rd_regulator.gen_r_credits.x_q) begin
          oversized_seen <= 1'b1;
        end
      end
    end
  end

  // Cost unit × level mix at each commit, and level changes.
  function automatic logic spans_levels(input logic [N-1:0] eligible);
    logic [3:0] levels;
    levels = '0;
    for (int unsigned i = 0; i < N; i++) begin
      if (eligible[i]) levels[tb_memscheduler.u_dut.u_core.mgr_level[i]] = 1'b1;
    end
    return $countones(levels) > 1;
  endfunction

  glb_cfg_t    g;
  err_events_t e;
  assign g = tb_memscheduler.u_dut.u_core.glb_cfg;
  assign e = tb_memscheduler.u_dut.u_core.err;

  always @(posedge aclk) begin
    if (aresetn) begin
      if (|tb_memscheduler.u_dut.u_core.ar_grant) begin
        cost_mix_seen[DIR_RD][g.rd_cost][spans_levels(tb_memscheduler.u_dut.u_core.ar_eligible)] <= 1'b1;
      end
      if (|tb_memscheduler.u_dut.u_core.aw_grant) begin
        cost_mix_seen[DIR_WR][g.wr_cost][spans_levels(tb_memscheduler.u_dut.u_core.aw_eligible)] <= 1'b1;
      end
      if (|tb_memscheduler.u_dut.u_core.u_ar_arbiter.chg) level_change_seen[DIR_RD] <= 1'b1;
      if (|tb_memscheduler.u_dut.u_core.u_aw_arbiter.chg) level_change_seen[DIR_WR] <= 1'b1;
      if (e.r_id_invalid)   error_seen[0] <= 1'b1;
      if (e.r_unexpected)   error_seen[1] <= 1'b1;
      if (e.b_id_invalid)   error_seen[2] <= 1'b1;
      if (e.b_unexpected)   error_seen[3] <= 1'b1;
      if (e.wlast_mismatch) error_seen[4] <= 1'b1;
      if (tb_memscheduler.u_dut.u_csr.tel_snapshot && tb_memscheduler.u_dut.u_csr.tel_clear) begin
        snapshot_and_clear_seen <= 1'b1;
      end
      if (tb_memscheduler.u_dut.u_csr.held_snap_q || tb_memscheduler.u_dut.u_csr.held_clr_q) begin
        command_held_seen <= 1'b1;
      end
      if (tb_memscheduler.u_dut.u_csr.snap_pend_q && tb_memscheduler.u_dut.u_csr.tel_busy) begin
        read_held_seen <= 1'b1;
      end
      if (!tb_memscheduler.u_dut.u_core.idle
          && (!g.enable || !(&mgr_enables()))) drain_busy_seen <= 1'b1;
    end
  end

  function automatic logic [N-1:0] mgr_enables();
    logic [N-1:0] en;
    for (int unsigned i = 0; i < N; i++) en[i] = tb_memscheduler.u_dut.u_core.mgr_cfg[i].enable;
    return en;
  endfunction

endmodule
