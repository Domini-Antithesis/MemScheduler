// Copyright (c) 2026 The MemScheduler authors
//
// msch_fifo: synchronous first-word-fall-through FIFO of any depth, with
// registered flow control on both sides.
// Requirements: NFR-10, NFR-15

module msch_fifo #(
  parameter int unsigned WIDTH = 8,
  parameter int unsigned DEPTH = 4,
  localparam int unsigned IDX_W = msch_pkg::idx_width(DEPTH),
  localparam int unsigned LEVEL_W = msch_pkg::count_width(DEPTH)
) (
  input  logic               aclk,
  input  logic               aresetn,

  input  logic               push_valid,
  output logic               push_ready,
  input  logic [WIDTH-1:0]   push_data,

  output logic               pop_valid,
  input  logic               pop_ready,
  output logic [WIDTH-1:0]   pop_data,

  output logic [LEVEL_W-1:0] level
);

  if (WIDTH < 1 || DEPTH < 1) begin : gen_param_check
    $error("msch_fifo: WIDTH (%0d) and DEPTH (%0d) must each be at least 1", WIDTH, DEPTH);
  end

  localparam logic [IDX_W-1:0]   LAST_IDX = IDX_W'(DEPTH - 1);
  localparam logic [LEVEL_W-1:0] FULL     = LEVEL_W'(DEPTH);

  logic [WIDTH-1:0]   mem_q [DEPTH];
  logic [IDX_W-1:0]   rd_idx_q, rd_idx_d;
  logic [IDX_W-1:0]   wr_idx_q, wr_idx_d;
  logic [LEVEL_W-1:0] level_q, level_d;
  logic               push, pop;

  // Indices wrap at DEPTH, which need not be a power of two.
  function automatic logic [IDX_W-1:0] next_idx(input logic [IDX_W-1:0] idx);
    return (idx == LAST_IDX) ? '0 : idx + 1'b1;
  endfunction

  // Both handshake outputs come from the level register only (NFR-10).
  assign push_ready = (level_q != FULL);
  assign pop_valid  = (level_q != '0);
  assign pop_data   = mem_q[rd_idx_q];
  assign level      = level_q;

  assign push = push_valid && push_ready;
  assign pop  = pop_valid && pop_ready;

  always_comb begin
    rd_idx_d = pop  ? next_idx(rd_idx_q) : rd_idx_q;
    wr_idx_d = push ? next_idx(wr_idx_q) : wr_idx_q;
    unique case ({push, pop})
      2'b10:   level_d = level_q + 1'b1;
      2'b01:   level_d = level_q - 1'b1;
      default: level_d = level_q;
    endcase
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      rd_idx_q <= '0;
      wr_idx_q <= '0;
      level_q  <= '0;
    end else begin
      rd_idx_q <= rd_idx_d;
      wr_idx_q <= wr_idx_d;
      level_q  <= level_d;
    end
  end

  // Storage is payload and is not reset.
  always_ff @(posedge aclk) begin
    if (push) begin
      mem_q[wr_idx_q] <= push_data;
    end
  end

`ifdef MSCH_ASSERTIONS
  // Invariants FIFO-1 to FIFO-3 of the specification. Compared at 32 bits so
  // that DEPTH itself is representable when it is a power of two.
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_fifo1_level_range: assert (32'(level_q) <= DEPTH);
      a_fifo2_index_range: assert (32'(rd_idx_q) < DEPTH && 32'(wr_idx_q) < DEPTH);
      a_fifo3_index_level: assert ((32'(wr_idx_q) + DEPTH - 32'(rd_idx_q)) % DEPTH
                                   == 32'(level_q) % DEPTH);
    end
  end
`endif

endmodule
