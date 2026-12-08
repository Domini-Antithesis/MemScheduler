// Copyright (c) 2026 The MemScheduler authors
//
// tb_telemetry_ref: the test bench's own count of every telemetry event,
// for T-TEL-1 and T-TEL-2 (NFR-13). It watches the events where
// they happen, in the cycle they happen, and keeps 64-bit totals that never
// wrap; the tests compare MemScheduler's snapshot registers with these,
// modulo 2^COUNTER_WIDTH. A command (snapshot, clear) in cycle c divides the
// events as the telemetry specification states: those of cycles before c are in the snapshot,
// those of cycle c onwards in the new interval.
//
// Written from the counter definitions, not from
// msch_telemetry: no input register, no shared code.
// Requirements: FR-25, NFR-13

module tb_telemetry_ref
  import msch_pkg::*;
#(
  parameter int unsigned N       = 4,
  parameter int unsigned BYTES_W = 13
) (
  input  logic                                aclk,
  input  logic                                aresetn,
  input  logic [1:0][N-1:0]                   commit,
  input  logic [1:0][N-1:0][BYTES_W-1:0]      bytes,
  input  logic [1:0][N-1:0]                   head_valid,
  input  logic [1:0][N-1:0][7:0]              outstanding,
  input  logic [1:0][N-1:0][4:0]              queue_level,
  input  logic [1:0][N-1:0][$bits(stall_e)-1:0] stall,   // stall_e
  input  logic                                w_hol_stall,
  input  logic                                snapshot,
  input  logic                                clear
);

  // Set once a clear has divided the counts since reset; the tests then
  // compare REQS and BYTES with the ports only up to it.
  logic        cleared_q;
  logic [31:0] snapshots_q;   // snapshots since reset

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    for (genvar d = 0; d < 2; d++) begin : gen_dir
      // [counter], in the order TEL_REQS … TEL_STALL_WDATA.
      logic [TEL_COUNTERS-1:0][63:0] live_q, snap_q;
      logic [31:0]                   wait_q, wait_max_q, wait_max_snap_q;
      logic [TEL_COUNTERS-1:0][63:0] event_now;

      always_comb begin
        event_now                   = '0;
        event_now[TEL_REQS]         = 64'(commit[d][i]);
        event_now[TEL_BYTES]        = commit[d][i] ? 64'(bytes[d][i]) : 64'd0;
        event_now[TEL_OCC_ACC]      = 64'(outstanding[d][i]);
        event_now[TEL_QUEUE_ACC]    = 64'(queue_level[d][i]);
        // At most one cause per waiting head.
        case (stall_e'(stall[d][i]))
          STALL_DOWN:   event_now[TEL_STALL_DOWN]   = 64'd1;
          STALL_LIMIT:  event_now[TEL_STALL_LIMIT]  = 64'd1;
          STALL_BUDGET: event_now[TEL_STALL_BUDGET] = 64'd1;
          STALL_ARB:    event_now[TEL_STALL_ARB]    = 64'd1;
          STALL_WDATA:  if (d == DIR_WR) event_now[TEL_STALL_WDATA] = 64'd1;
          default: ;
        endcase
      end

      always_ff @(posedge aclk) begin
        if (!aresetn) begin
          live_q          <= '0;
          snap_q          <= '0;
          wait_q          <= '0;
          wait_max_q      <= '0;
          wait_max_snap_q <= '0;
        end else begin
          for (int unsigned k = 0; k < TEL_COUNTERS; k++) begin
            live_q[k] <= (clear ? 64'd0 : live_q[k]) + event_now[k];
          end
          if (snapshot) begin
            snap_q          <= live_q;
            wait_max_snap_q <= wait_max_q;
          end
          // The head's wait, and its largest value at a commit.
          if (commit[d][i] && wait_q > (clear ? 32'd0 : wait_max_q)) wait_max_q <= wait_q;
          else if (clear)                                             wait_max_q <= '0;
          if (commit[d][i] || !head_valid[d][i]) wait_q <= '0;
          else if (wait_q != '1)                 wait_q <= wait_q + 1;
        end
      end
    end
  end

  logic [63:0] cycles_q, w_hol_q, cycles_snap_q, w_hol_snap_q;

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      cycles_q      <= '0;
      w_hol_q       <= '0;
      cycles_snap_q <= '0;
      w_hol_snap_q  <= '0;
      cleared_q     <= 1'b0;
      snapshots_q   <= '0;
    end else begin
      cycles_q <= (clear ? 64'd0 : cycles_q) + 64'd1;
      w_hol_q  <= (clear ? 64'd0 : w_hol_q) + 64'(w_hol_stall);
      if (snapshot) begin
        cycles_snap_q <= cycles_q;
        w_hol_snap_q  <= w_hol_q;
        snapshots_q   <= snapshots_q + 1;
      end
      if (clear) cleared_q <= 1'b1;
    end
  end

endmodule
