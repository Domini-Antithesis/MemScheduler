// Copyright (c) 2026 The MemScheduler authors
//
// msch_pass_inc: the pass increment of one head request, cost × stride,
// with a stride of 0 behaving as 1. The head's beat count, AxLEN
// + 1, comes with it from the queue. A byte cost is beats ×
// 2^size, so every unit needs only the 9 × 8-bit product beats × stride (or
// the stride alone), shifted left by AxSIZE for byte cost.
//
// Written for the ECP5 and for resource sharing:
//   - no `*` and no shift by a variable: the product is eight constant-shift
//     partial products, and the AxSIZE shift a choice among constant shifts.
//     Each manager's increment is used only when it is granted, so a sharing
//     pass would otherwise merge the managers' operators behind the grant;
//   - the partial sums are kept as separate adders, a balanced tree three
//     deep, so that each maps to a carry chain. Left to itself, synthesis
//     merges the sum into one multi-operand adder built from LUTs, which on
//     the ECP5 costs about twice the area.
// Requirements: FR-15, FR-17

module msch_pass_inc
  import msch_pkg::*;
#(
  parameter int unsigned DATA_BYTES = 16,
  localparam int unsigned SIZE_MAX = $clog2(DATA_BYTES),
  localparam int unsigned INC_W    = pass_width(DATA_BYTES) - 1
) (
  input  logic [1:0]            unit,     // CTRL.RD_COST or CTRL.WR_COST
  input  logic [7:0]            stride,   // MGR_STRIDE.STRIDE
  input  logic [BEATS_W-1:0]    beats,    // AxLEN + 1
  input  logic [AXI_SIZE_W-1:0] size,
  output logic [INC_W-1:0]      inc
);

  logic [7:0]         stride_eff;
  logic [BEATS_W-1:0] base;
  logic [16:0]        partial [8];
  (* keep *) logic [16:0] sum01, sum23, sum45, sum67, sum03, sum47;
  logic [16:0]        product;

  assign stride_eff = (stride == '0) ? 8'd1 : stride;
  assign base       = (unit == COST_REQUEST) ? BEATS_W'(1) : beats;

  always_comb begin
    for (int unsigned b = 0; b < 8; b++) begin
      partial[b] = stride_eff[b] ? 17'(base) << b : 17'd0;
    end
  end

  assign sum01   = partial[0] + partial[1];
  assign sum23   = partial[2] + partial[3];
  assign sum45   = partial[4] + partial[5];
  assign sum67   = partial[6] + partial[7];
  assign sum03   = sum01 + sum23;
  assign sum47   = sum45 + sum67;
  assign product = sum03 + sum47;

  // product << min(size, SIZE_MAX) for byte cost. The product is below
  // 2^16 and INC_W = 16 + SIZE_MAX, so nothing is lost.
  always_comb begin
    inc = INC_W'(product);
    if (unit == COST_BYTE) begin
      for (int unsigned k = 1; k <= SIZE_MAX; k++) begin
        if (32'(size) >= k) inc = INC_W'(product) << k;
      end
    end
  end

endmodule
