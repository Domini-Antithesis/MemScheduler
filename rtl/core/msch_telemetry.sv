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
// own cycle onwards in the new interval. The commit is applied after the
// register, to the bytes and to the stall cause, so that the commit's path
// ends at one flip-flop per manager and direction.
//
// The per-manager counters are held in block RAM, not flip-flops: each
// counter has a narrow accumulator in flip-flops, and one
// counter a cycle, in turn, adds its accumulator to its value in the live
// RAM. A command moves every accumulator aside at once, as the part of the
// count that belongs before the command, and the next K cycles, one sweep,
// apply it counter by counter: the snapshot RAM takes the value before the
// command, the live RAM the value after it. `busy` is high until the sweep
// is over; the CSR glue holds commands and snapshot reads until then.
// Requirements: FR-25, NFR-8, NFR-13

module msch_telemetry
  import msch_pkg::*;
#(
  parameter int unsigned N             = 4,
  parameter int unsigned COUNTER_WIDTH = 48,
  parameter int unsigned BYTES_W       = 13,   // request size in bytes
  parameter int unsigned OUT_W         = 8,    // outstanding count
  parameter int unsigned LEVEL_W       = 5,    // ingress queue occupancy
  localparam int unsigned CW = COUNTER_WIDTH,
  localparam int unsigned SW = $bits(stall_e),
  localparam int unsigned K  = N * 2 * TEL_COUNTERS,   // counters in RAM
  localparam int unsigned KW = tel_index_width(N)
) (
  input  logic                                       aclk,
  input  logic                                       aresetn,

  // Events of the cycle, indexed [direction][manager] (DIR_RD, DIR_WR).
  input  logic [1:0][N-1:0]                          commit,
  input  logic [1:0][N-1:0][BYTES_W-1:0]             bytes,        // of the head
  input  logic [1:0][N-1:0]                          head_valid,
  input  logic [1:0][N-1:0][OUT_W-1:0]               outstanding,
  input  logic [1:0][N-1:0][LEVEL_W-1:0]             queue_level,
  input  logic [1:0][N-1:0][SW-1:0]                  wait_cause,   // stall_e, if no commit
  input  logic                                       w_hol_stall,

  // Commands (CMD): one-cycle pulses, never while busy.
  input  logic                                       snapshot,
  input  logic                                       clear,
  output logic                                       busy,

  // Snapshot of counter (manager i, direction d, counter c, TEL_*) at index
  // (i * 2 + d) * TEL_COUNTERS + c: rd_data holds it in the cycle after rd_en.
  input  logic                                       rd_en,
  input  logic [KW-1:0]                              rd_index,
  output logic [CW-1:0]                              rd_data,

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
      stall_q       <= wait_cause;
      bytes_q       <= bytes;
      w_hol_q       <= w_hol_stall;
      snapshot_q    <= snapshot;
      clear_q       <= clear;
    end
  end

  // A command, in the cycle that divides the events.
  logic cmd;
  assign cmd = snapshot_q || clear_q;

  // -------------------------------------------------------------------------
  // The sweep. In every cycle one counter, `slot_q`, is flushed: its value
  // is read from the live RAM in that cycle (synchronous read), and written
  // back in the next with its accumulator added. A sweep applies a command to
  // the K slots after it, each counter once. The first sweep, out of reset,
  // starts every counter at zero and every snapshot reads zero.

  logic [KW-1:0] slot_q, slot_d;
  logic [KW:0]   left_q;                 // slots of the sweep still to come
  logic          sweep;                  // this slot belongs to a sweep
  logic          sweep_s1_q;             // the slot written this cycle did
  logic          snap_q, clr_q, init_q;  // what the sweep applies

  assign slot_d = (32'(slot_q) == K - 1) ? '0 : slot_q + 1'b1;
  assign sweep  = (left_q != '0);
  assign busy   = sweep || sweep_s1_q || cmd;   // until the last write

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      slot_q <= '0;
      left_q <= (KW + 1)'(K);
      snap_q <= 1'b1;
      clr_q  <= 1'b1;
      init_q <= 1'b1;
    end else begin
      slot_q <= slot_d;
      if (cmd) begin
        left_q <= (KW + 1)'(K);
        snap_q <= snapshot_q;
        clr_q  <= clear_q;
        init_q <= 1'b0;
      end else if (sweep) begin
        left_q <= left_q - 1'b1;
      end
    end
  end

  // -------------------------------------------------------------------------
  // Accumulators, one per counter: `acc` counts the events since the
  // counter's last flush or the last command; `held`, at a command, takes
  // what `acc` had not yet flushed, until the sweep applies it. A
  // counter's accumulation lasts at most K cycles, which sets its width.

  function automatic int unsigned max_inc(input int unsigned c);
    case (c)
      TEL_BYTES:     return (1 << BYTES_W) - 1;
      TEL_OCC_ACC:   return (1 << OUT_W) - 1;
      TEL_QUEUE_ACC: return (1 << LEVEL_W) - 1;
      default:       return 1;
    endcase
  endfunction

  // The widest accumulator, for the slot multiplexer.
  function automatic int unsigned widest();
    int unsigned most = 1;
    for (int unsigned c = 0; c < TEL_COUNTERS; c++) begin
      if (max_inc(c) > most) most = max_inc(c);
    end
    return $clog2(K * most + 1);
  endfunction

  localparam int unsigned AW_MAX = widest();

  logic [K-1:0][AW_MAX-1:0] acc_flat, held_flat;   // zero-extended, for the slot mux

  for (genvar i = 0; i < N; i++) begin : gen_mgr
    for (genvar d = 0; d < 2; d++) begin : gen_dir
      logic [SW-1:0] stall;   // the cause, now that the commit is known
      assign stall = commit_q[d][i] ? SW'(STALL_NONE) : stall_q[d][i];

      for (genvar c = 0; c < TEL_COUNTERS; c++) begin : gen_cnt
        localparam int unsigned IDX = (i * 2 + d) * TEL_COUNTERS + c;
        // Reads have no write-data stall: that counter stays zero.
        localparam int unsigned MAX = (d == DIR_RD && c == TEL_STALL_WDATA) ? 0 : max_inc(c);
        localparam int unsigned AW  = $clog2(K * MAX + 1) > 0 ? $clog2(K * MAX + 1) : 1;

        logic [AW-1:0] inc, acc_q, held_q;
        logic          flush;

        always_comb begin
          case (c)
            TEL_REQS:         inc = AW'(commit_q[d][i]);
            TEL_BYTES:        inc = commit_q[d][i] ? AW'(bytes_q[d][i]) : '0;
            TEL_OCC_ACC:      inc = AW'(outstanding_q[d][i]);
            TEL_QUEUE_ACC:    inc = AW'(level_q[d][i]);
            TEL_STALL_DOWN:   inc = AW'(stall == SW'(STALL_DOWN));
            TEL_STALL_LIMIT:  inc = AW'(stall == SW'(STALL_LIMIT));
            TEL_STALL_BUDGET: inc = AW'(stall == SW'(STALL_BUDGET));
            TEL_STALL_ARB:    inc = AW'(stall == SW'(STALL_ARB));
            default:          inc = (MAX == 0) ? '0 : AW'(stall == SW'(STALL_WDATA));
          endcase
        end

        assign flush = (32'(slot_q) == IDX);

        always_ff @(posedge aclk) begin
          if (!aresetn) begin
            acc_q  <= '0;
            held_q <= '0;
          end else begin
            // The cycle's increment always starts the new count.
            acc_q <= ((flush || cmd) ? '0 : acc_q) + inc;
            if (cmd)        held_q <= flush ? '0 : acc_q;
            else if (flush) held_q <= '0;
          end
        end

        assign acc_flat[IDX]  = AW_MAX'(acc_q);
        assign held_flat[IDX] = AW_MAX'(held_q);
      end
    end
  end

  // -------------------------------------------------------------------------
  // The RAMs and the flush of the slot, in two stages, for timing. Stage 1,
  // in the flush's cycle: the slot's accumulator and held part are selected
  // and registered, with their sum, the slot's live word read from the RAM,
  // and what the sweep applies to the slot. Stage 2, in the next cycle: the
  // live and snapshot words are written, the two sums side by side. A slot
  // is read again only K cycles after it is written, so the stages never
  // touch the same word.

  (* ram_style = "block" *) logic [CW-1:0] live_mem [K];
  (* ram_style = "block" *) logic [CW-1:0] snap_mem [K];
  logic [CW-1:0]     live_rd_q, val_before, val_after;
  logic [AW_MAX-1:0] acc_s1_q, held_s1_q;
  logic [AW_MAX:0]   sum_s1_q;               // held + acc
  logic [KW-1:0]     slot_s1_q;
  logic              snap_s1_q, zero_s1_q, init_s1_q;

  always_ff @(posedge aclk) begin
    acc_s1_q  <= acc_flat[slot_q];
    held_s1_q <= held_flat[slot_q];
    sum_s1_q  <= (AW_MAX + 1)'(acc_flat[slot_q]) + (AW_MAX + 1)'(held_flat[slot_q]);
    slot_s1_q <= slot_q;
    live_rd_q <= live_mem[slot_q];
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      sweep_s1_q <= 1'b0;
      snap_s1_q  <= 1'b0;
      zero_s1_q  <= 1'b0;
      init_s1_q  <= 1'b0;
    end else begin
      sweep_s1_q <= sweep;
      snap_s1_q  <= sweep && snap_q;
      zero_s1_q  <= sweep && (clr_q || init_q);
      init_s1_q  <= init_q;
    end
  end

  // The value before the command, and the live value after this slot.
  assign val_before = live_rd_q + CW'(held_s1_q);
  assign val_after  = zero_s1_q ? CW'(acc_s1_q) : live_rd_q + CW'(sum_s1_q);

  always_ff @(posedge aclk) begin
    live_mem[slot_s1_q] <= val_after;
    if (snap_s1_q) snap_mem[slot_s1_q] <= init_s1_q ? '0 : val_before;
  end

  always_ff @(posedge aclk) begin
    if (rd_en) rd_data <= snap_mem[rd_index];
  end

  // -------------------------------------------------------------------------
  // Head-wait timers: the cycles the current head has waited,
  // saturating. HEAD_WAIT_MAX is its largest value at a commit.

  for (genvar i = 0; i < N; i++) begin : gen_wait
    for (genvar d = 0; d < 2; d++) begin : gen_dir
      logic [HEAD_WAIT_W-1:0] wait_q, wait_max_q, wait_max_base, wait_max_snap_q;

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
      cycles_q    <= (clear_q ? '0 : cycles_q) + CW'(run_q);
      w_hol_cnt_q <= (clear_q ? '0 : w_hol_cnt_q) + CW'(w_hol_q);
      if (snapshot_q) begin
        cycles_snap_q <= cycles_q;
        w_hol_snap_q  <= w_hol_cnt_q;
      end
    end
  end

  assign snap_cycles = cycles_snap_q;
  assign snap_w_hol  = w_hol_snap_q;

`ifdef MSCH_ASSERTIONS
  // The glue holds commands while a sweep runs.
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_tel_cmd_idle: assert (!((snapshot || clear) && busy));
    end
  end
`endif

endmodule
