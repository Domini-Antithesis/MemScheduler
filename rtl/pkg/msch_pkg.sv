// Copyright (c) 2026 The MemScheduler authors
//
// msch_pkg: shared constants, types and parameter-derivation functions.
// Requirements: NFR-12

// Each module uses only some of these items, so a module linted on its own
// would report the rest as unused (rtl/lint_waivers.md, W-1).
/* verilator lint_off UNUSEDPARAM */
package msch_pkg;

  // Width of an index into a structure of n entries. At least 1, so that a
  // one-entry structure still has a legal index that is always zero.
  function automatic int unsigned idx_width(input int unsigned n);
    return (n > 1) ? $clog2(n) : 1;
  endfunction

  // Width of a count of 0 … n. At least 1, so that an illegal n = 0 still
  // elaborates far enough for the module's own parameter check to report it.
  function automatic int unsigned count_width(input int unsigned n);
    return (n > 0) ? $clog2(n + 1) : 1;
  endfunction

  function automatic bit is_pow2(input int unsigned n);
    return n != 0 && (n & (n - 1)) == 0;
  endfunction

  // AXI4 field widths and encodings (AMBA AXI protocol specification, Arm IHI 0022).
  localparam int unsigned AXI_LEN_W   = 8;
  localparam int unsigned AXI_SIZE_W  = 3;
  localparam int unsigned AXI_BURST_W = 2;
  localparam int unsigned AXI_CACHE_W = 4;
  localparam int unsigned AXI_PROT_W  = 3;
  localparam int unsigned AXI_QOS_W   = 4;
  localparam int unsigned AXI_RESP_W  = 2;

  localparam logic [AXI_BURST_W-1:0] AXI_BURST_FIXED    = 2'b00;
  localparam logic [AXI_BURST_W-1:0] AXI_BURST_INCR     = 2'b01;
  localparam logic [AXI_BURST_W-1:0] AXI_BURST_WRAP     = 2'b10;
  localparam logic [AXI_BURST_W-1:0] AXI_BURST_RESERVED = 2'b11;
  localparam logic [AXI_RESP_W-1:0]  AXI_RESP_EXOKAY    = 2'b01;

  localparam int unsigned AXI_PAGE_BITS          = 12;   // bursts stay inside 4 KiB
  localparam int unsigned AXI_MAX_BEATS_FIXED    = 16;
  localparam int unsigned AXI_MAX_EXCL_BYTES     = 128;
  localparam int unsigned AXI_MAX_BEATS_EXCL     = 16;

  // ---------------------------------------------------------------------------
  // Regulation and the register interface

  localparam int unsigned BEATS_W = 9;    // beats per burst, 1 … 256
  localparam int unsigned TB_W    = 26;   // token-bucket level, signed

  // Arbitration: the largest cost is BYTES_MAX = 256 × DB bytes,
  // the largest increment INC_MAX = BYTES_MAX × 255, and passes have one
  // guard bit above it, so that every offset stays in half the modular range.
  function automatic int unsigned pass_width(input int unsigned data_bytes);
    return $clog2(256 * data_bytes * 255 + 1) + 1;
  endfunction

  // Cost unit encoding of CTRL.RD_COST and CTRL.WR_COST; 3 behaves as beat.
  localparam logic [1:0] COST_REQUEST = 2'd0;
  localparam logic [1:0] COST_BEAT    = 2'd1;
  localparam logic [1:0] COST_BYTE    = 2'd2;

  // Configuration of one regulator, from the manager window.
  typedef struct packed {
    logic [7:0]  limit;      // outstanding cap; above the maximum means the maximum
    logic        tb_en;
    logic [15:0] tb_rate;    // bytes per refill period
    logic [23:0] tb_cap;     // bytes
  } reg_cfg_t;

  // Configuration of one manager.
  typedef struct packed {
    logic        enable;          // admission (FR-11)
    logic [1:0]  prio;            // priority level, 3 highest
    logic [7:0]  stride;          // arbitration stride; 0 behaves as 1
    logic        wgate_en;        // write-data gating (FR-12)
    logic        qos_ovr_en;      // QoS override (FR-24)
    logic [AXI_QOS_W-1:0] qos_ovr_value;
    reg_cfg_t    rd;
    reg_cfg_t    wr;
  } mgr_cfg_t;

  // Global configuration.
  typedef struct packed {
    logic        enable;          // global admission (FR-11)
    logic [1:0]  rd_cost;         // cost units: COST_REQUEST, COST_BEAT, COST_BYTE
    logic [1:0]  wr_cost;
    logic [15:0] reg_period;      // refill period; 0 behaves as 1
  } glb_cfg_t;

  // Live status of one manager, at the widths of its register fields.
  // Narrower values are zero-extended; token-bucket levels are signed.
  typedef struct packed {
    logic [4:0]           ar_level;
    logic [4:0]           aw_level;
    logic [8:0]           w_level;
    logic [7:0]           rd_outstanding;
    logic [7:0]           wr_outstanding;
    logic                 idle;
    logic signed [TB_W-1:0] rd_tb_level;
    logic signed [TB_W-1:0] wr_tb_level;
  } mgr_status_t;

  // Error events of one cycle. IDs are at most 12 bits and manager
  // indices at most 4 with the legal parameters; narrower values are
  // zero-extended.
  typedef struct packed {
    logic        r_id_invalid;
    logic        r_unexpected;
    logic        b_id_invalid;
    logic        b_unexpected;
    logic        wlast_mismatch;
    logic [11:0] r_id;
    logic [11:0] b_id;
    logic [3:0]  wlast_mgr;
  } err_events_t;

  // Why a waiting head did not commit, in order of precedence.
  typedef enum logic [2:0] {
    STALL_NONE,     // no head, or it committed
    STALL_DOWN,     // the issue register is full: downstream back-pressure
    STALL_LIMIT,    // outstanding cap or response space
    STALL_BUDGET,   // token bucket
    STALL_WDATA,    // write-data gating
    STALL_ARB       // eligible, another manager was selected
  } stall_e;

  // Telemetry: directions, and the counters of one manager and
  // direction in the order of their registers. TEL_STALL_WDATA
  // exists for writes only.
  localparam int unsigned DIR_RD = 0;
  localparam int unsigned DIR_WR = 1;

  localparam int unsigned TEL_REQS         = 0;
  localparam int unsigned TEL_BYTES        = 1;
  localparam int unsigned TEL_OCC_ACC      = 2;
  localparam int unsigned TEL_QUEUE_ACC    = 3;
  localparam int unsigned TEL_STALL_DOWN   = 4;
  localparam int unsigned TEL_STALL_LIMIT  = 5;
  localparam int unsigned TEL_STALL_BUDGET = 6;
  localparam int unsigned TEL_STALL_ARB    = 7;
  localparam int unsigned TEL_STALL_WDATA  = 8;
  localparam int unsigned TEL_COUNTERS     = 9;

  // Width of a telemetry counter index, (i * 2 + d) * TEL_COUNTERS + c, for
  // n managers.
  function automatic int unsigned tel_index_width(input int unsigned n);
    return $clog2(n * 2 * TEL_COUNTERS);
  endfunction

  localparam int unsigned HEAD_WAIT_W = 32;   // HEAD_WAIT_MAX, saturating

endpackage
/* verilator lint_on UNUSEDPARAM */
