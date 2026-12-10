// Copyright (c) 2026 The MemScheduler authors
//
// msch_ingress: one manager's address queue in one direction. It accepts
// requests while it has space and the manager is admitted, and presents the
// oldest one as the head until the head is committed. The descriptor is
// opaque here; msch_core defines its fields.
//
// The head is a register in front of a FIFO one entry shorter, so selection
// reads it straight from flip-flops rather than through the queue's RAM. The
// register takes the FIFO's oldest entry when it frees, or the incoming
// request when the FIFO is empty: a request still reaches the head in the
// cycle after its handshake (NFR-1), and the queue behaves at its ports as
// one first-word-fall-through FIFO of DEPTH entries.
// Requirements: FR-1, FR-11, NFR-1, NFR-10

module msch_ingress #(
  parameter int unsigned DEPTH  = 4,     // at least 2
  parameter int unsigned DESC_W = 64,
  localparam int unsigned LEVEL_W = msch_pkg::count_width(DEPTH)
) (
  input  logic               aclk,
  input  logic               aresetn,

  input  logic               enable,      // admission enable (FR-11), from a register

  input  logic               up_valid,
  output logic               up_ready,
  input  logic [DESC_W-1:0]  up_desc,

  output logic               head_valid,
  output logic [DESC_W-1:0]  head_desc,
  input  logic               commit,      // the head enters the issue register
  output logic [LEVEL_W-1:0] level        // occupancy, for the status registers
);

  if (DEPTH < 2) begin : gen_param_check
    $error("msch_ingress: DEPTH (%0d) must be at least 2", DEPTH);
  end

  localparam int unsigned          F_DEPTH = DEPTH - 1;
  localparam logic [LEVEL_W-1:0]   FULL    = LEVEL_W'(DEPTH);

  logic [LEVEL_W-1:0] level_q;
  logic               head_valid_q;
  logic [DESC_W-1:0]  head_q;
  logic               push, head_free, f_push, f_pop, f_valid, f_ready;
  logic [DESC_W-1:0]  f_data;

  // Both terms are registers, so AxREADY never depends on AxVALID (NFR-10).
  assign up_ready = (level_q != FULL) && enable;
  assign push     = up_valid && up_ready;

  // The head frees when it is empty or committed. It then takes the FIFO's
  // oldest entry, or else the incoming request; a request that does not go
  // straight to the head goes into the FIFO. Entries wait in the FIFO only
  // behind a valid head, so a push into it always finds room.
  assign head_free = !head_valid_q || commit;
  assign f_pop     = head_free && f_valid;
  assign f_push    = push && !(head_free && !f_valid);

  // The FIFO's level is not needed: the queue keeps its own.
  /* verilator lint_off PINCONNECTEMPTY */
  msch_fifo #(.WIDTH(DESC_W), .DEPTH(F_DEPTH)) u_queue (
    .aclk, .aresetn,
    .push_valid(f_push), .push_ready(f_ready), .push_data(up_desc),
    .pop_valid(f_valid), .pop_ready(f_pop),    .pop_data(f_data),
    .level()
  );
  /* verilator lint_on PINCONNECTEMPTY */

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      level_q      <= '0;
      head_valid_q <= 1'b0;
    end else begin
      if (push != commit) level_q <= push ? level_q + 1'b1 : level_q - 1'b1;
      if (head_free)      head_valid_q <= f_valid || push;
    end
  end

  // The head's payload is not reset.
  always_ff @(posedge aclk) begin
    if (head_free) head_q <= f_valid ? f_data : up_desc;
  end

  assign head_valid = head_valid_q;
  assign head_desc  = head_q;
  assign level      = level_q;

  // The FIFO's ready is only checked: a push into it always finds room.
  logic unused_f_ready;
  assign unused_f_ready = f_ready;

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_ingress_commit_head: assert (!commit || head_valid);
      a_ingress_head_level:  assert (head_valid_q == (level_q != '0));
      a_ingress_fifo_room:   assert (!f_push || f_ready);
      a_ingress_level_range: assert (32'(level_q) <= DEPTH);
    end
  end
`endif

endmodule
