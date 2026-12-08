// Copyright (c) 2026 The MemScheduler authors
//
// msch_ingress: one manager's address queue in one direction. It accepts
// requests while it has space and the manager is admitted, and presents the
// oldest one as the head until the head is committed. The descriptor is
// opaque here; msch_core defines its fields.
// Requirements: FR-1, FR-11, NFR-1, NFR-10

module msch_ingress #(
  parameter int unsigned DEPTH  = 4,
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

  logic space;

  msch_fifo #(.WIDTH(DESC_W), .DEPTH(DEPTH)) u_queue (
    .aclk, .aresetn,
    .push_valid(up_valid && enable), .push_ready(space),   .push_data(up_desc),
    .pop_valid(head_valid),          .pop_ready(commit),   .pop_data(head_desc),
    .level
  );

  // Both terms are registers, so AxREADY never depends on AxVALID (NFR-10).
  assign up_ready = space && enable;

`ifdef MSCH_ASSERTIONS
  always_ff @(posedge aclk) begin
    if (aresetn) begin
      a_ingress_commit_head: assert (!commit || head_valid);
    end
  end
`endif

endmodule
