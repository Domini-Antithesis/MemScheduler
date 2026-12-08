// Copyright (c) 2026 The MemScheduler authors
//
// msch_telemetry: the telemetry counters, with snapshot and
// clear. Per manager and direction: committed requests and bytes,
// the outstanding and queue occupancy accumulated every cycle, the cycles a
// waiting head spent on each stall cause, and the longest head wait. Global:
// cycles and write head-of-line stall cycles.
//
// Every input, the commands included, passes through one register first.
// This keeps the counters' adders off the selection path, and because the
// commands are delayed with the events, a command still divides the events
// exactly: those of the cycles before it are in the snapshot, those of its
// own cycle onwards in the new interval.
// Requirements: FR-25, NFR-13

module msch_telemetry
  import msch_pkg::*;
#(
  parameter int unsigned N             = 4,
  parameter int unsigned COUNTER_WIDTH = 48,
  parameter int unsigned BYTES_W       = 13,   // request size in bytes
  parameter int unsigned OUT_W         = 8,    // outstanding count
  parameter int unsigned LEVEL_W       = 5,    // ingress queue occupancy
  localparam int unsigned CW = COUNTER_WIDTH,
  localparam int unsigned SW = $bits(stall_e)
) (
  input  logic                                       aclk,
  input  logic                                       aresetn,

  // Events of the cycle, indexed [direction][manager] (DIR_RD, DIR_WR).
  input  logic [1:0][N-1:0]                          commit,
  input  logic [1:0][N-1:0][BYTES_W-1:0]             bytes,        // of the head
  input  logic [1:0][N-1:0]                          head_valid,
  input  logic [1:0][N-1:0][OUT_W-1:0]               outstanding,
  input  logic [1:0][N-1:0][LEVEL_W-1:0]             queue_level,
  input  logic [1:0][N-1:0][SW-1:0]                  stall,        // stall_e
  input  logic                                       w_hol_stall,

  // Commands (CMD): one-cycle pulses.
  input  logic                                       snapshot,
  input  logic                                       clear,

  // Snapshot registers, indexed [manager][direction][counter] (TEL_*).
  output logic [N-1:0][1:0][TEL_COUNTERS-1:0][CW-1:0] snap_cnt,
  output logic [N-1:0][1:0][HEAD_WAIT_W-1:0]          snap_wait_max,
  output logic [CW-1:0]                               snap_cycles,
  output logic [CW-1:0]                               snap_w_hol
);

  // -------------------------------------------------------------------------
  // The input register

  logic [1:0][N-1:0]               commit_q, head_valid_q;
  logic [1:0][N-1:0][BYTES_W-1:0]  bytes_q;
  logic [1:0][N-1:0][OUT_W-1:0]    outstanding_q;
  logic [1:0][N-1:0][LEVEL_W-1:0]  level_q;
  logic [1:0][N-1:0][SW-1:0]       stall_q;
  logic                            w_hol_q, snapshot_q, clear_q;
  logic                            run_q;   // the register holds a cycle out of reset

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      commit_q      <= '0;
      head_valid_q  <= '0;
      bytes_q       <= '0;
      outstanding_q <= '0;
      level_q       <= '0;
      stall_q       <= '0;
      w_hol_q       <= 1'b0;
      snapshot_q    <= 1'b0;
      clear_q       <= 1'b0;
      run_q         <= 1'b0;
    end else begin
      run_q         <= 1'b1;
      commit_q      <= commit;
      head_valid_q  <= head_valid;
      outstanding_q <= outstanding;
      level_q       <= queue_level;
      stall_q       <= stall;
      w_hol_q       <= w_hol_stall;
      snapshot_q    <= snapshot;
      clear_q       <= clear;
      for (int unsigned d = 0; d < 2; d++) begin
        for (int unsigned i = 0; i < N; i++) begin
          bytes_q[d][i] <= commit[d][i] ? bytes[d][i] : '0;
        end
      end
    end
  end

  // -------------------------------------------------------------------------
  // One counter: live value and snapshot. A clear starts the new interval
  // with this cycle's increment; a snapshot takes the value before it.

  function automatic logic [CW-1:0] next_live(input logic [CW-1:0] live,
                                              input logic [CW-1:0] inc);
    return (clear_q ? '0 : live) + inc;
  endfunction

  // -------------------------------------------------------------------------
  // Per manager and direction

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    for (genvar d = 0; d < 2; d++) begin : gen_dir
      logic [TEL_COUNTERS-1:0][CW-1:0] inc, live_q, snap_q;
      logic [HEAD_WAIT_W-1:0]          wait_q, wait_max_q, wait_max_base, wait_max_snap_q;

      always_comb begin
        inc                   = '0;
        inc[TEL_REQS]         = CW'(commit_q[d][i]);
        inc[TEL_BYTES]        = CW'(bytes_q[d][i]);
        inc[TEL_OCC_ACC]      = CW'(outstanding_q[d][i]);
        inc[TEL_QUEUE_ACC]    = CW'(level_q[d][i]);
        inc[TEL_STALL_DOWN]   = CW'(stall_q[d][i] == SW'(STALL_DOWN));
        inc[TEL_STALL_LIMIT]  = CW'(stall_q[d][i] == SW'(STALL_LIMIT));
        inc[TEL_STALL_BUDGET] = CW'(stall_q[d][i] == SW'(STALL_BUDGET));
        inc[TEL_STALL_ARB]    = CW'(stall_q[d][i] == SW'(STALL_ARB));
        if (d == DIR_WR) begin
          inc[TEL_STALL_WDATA] = CW'(stall_q[d][i] == SW'(STALL_WDATA));
        end
      end

      // Reads have no write-data stall: its counter and snapshot stay zero
      // and synthesis removes them.
      always_ff @(posedge aclk) begin
        if (!aresetn) begin
          live_q <= '0;
          snap_q <= '0;
        end else begin
          for (int unsigned k = 0; k < TEL_COUNTERS; k++) begin
            live_q[k] <= next_live(live_q[k], inc[k]);
          end
          if (snapshot_q) snap_q <= live_q;
        end
      end

      // Head-wait timer: the cycles the current head has waited,
      // saturating. HEAD_WAIT_MAX is its largest value at a commit.
      assign wait_max_base = clear_q ? '0 : wait_max_q;

      always_ff @(posedge aclk) begin
        if (!aresetn) begin
          wait_q          <= '0;
          wait_max_q      <= '0;
          wait_max_snap_q <= '0;
        end else begin
          if (commit_q[d][i] || !head_valid_q[d][i]) wait_q <= '0;
          else if (wait_q != '1)                     wait_q <= wait_q + 1'b1;
          wait_max_q <= (commit_q[d][i] && wait_q > wait_max_base) ? wait_q : wait_max_base;
          if (snapshot_q) wait_max_snap_q <= wait_max_q;
        end
      end

      assign snap_cnt[i][d]      = snap_q;
      assign snap_wait_max[i][d] = wait_max_snap_q;
    end
  end

  // -------------------------------------------------------------------------
  // Global

  logic [CW-1:0] cycles_q, w_hol_cnt_q, cycles_snap_q, w_hol_snap_q;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      cycles_q      <= '0;
      w_hol_cnt_q   <= '0;
      cycles_snap_q <= '0;
      w_hol_snap_q  <= '0;
    end else begin
      cycles_q    <= next_live(cycles_q, CW'(run_q));
      w_hol_cnt_q <= next_live(w_hol_cnt_q, CW'(w_hol_q));
      if (snapshot_q) begin
        cycles_snap_q <= cycles_q;
        w_hol_snap_q  <= w_hol_cnt_q;
      end
    end
  end

  assign snap_cycles = cycles_snap_q;
  assign snap_w_hol  = w_hol_snap_q;

endmodule
