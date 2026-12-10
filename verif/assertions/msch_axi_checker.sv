// Copyright (c) 2026 The MemScheduler authors
//
// msch_axi_checker: AXI4 protocol checker for one port. Verification only.
// Every rule drives its own v_* flag (read by the self-test) and has its own
// labelled assertion, or assumption in formal for environment-driven rules.
// AXI4-Lite ports use it with the missing fields tied to their implied values.
// Requirements: NFR-10

module msch_axi_checker
  import msch_pkg::*;
#(
  parameter int unsigned ADDR_WIDTH      = 32,
  parameter int unsigned DATA_WIDTH      = 32,
  parameter int unsigned ID_WIDTH        = 1,
  // Capacity for outstanding reads, outstanding writes and write bursts that
  // are waiting for their address. Exceeding it raises CHK-1.
  parameter int unsigned MAX_OUTSTANDING = 16,
  // 1 if the design under test drives the manager side of this port. Used
  // only by the assertions, so unused in the self-test build (W-3).
  /* verilator lint_off UNUSEDPARAM */
  parameter bit          DUT_IS_MANAGER  = 1'b0
  /* verilator lint_on UNUSEDPARAM */
) (
  input logic                   aclk,
  input logic                   aresetn,

  input logic [ID_WIDTH-1:0]    awid,
  input logic [ADDR_WIDTH-1:0]  awaddr,
  input logic [AXI_LEN_W-1:0]   awlen,
  input logic [AXI_SIZE_W-1:0]  awsize,
  input logic [AXI_BURST_W-1:0] awburst,
  input logic                   awlock,
  input logic [AXI_CACHE_W-1:0] awcache,
  input logic [AXI_PROT_W-1:0]  awprot,
  input logic [AXI_QOS_W-1:0]   awqos,
  input logic                   awvalid,
  input logic                   awready,

  input logic [DATA_WIDTH-1:0]  wdata,
  input logic [DATA_WIDTH/8-1:0] wstrb,
  input logic                   wlast,
  input logic                   wvalid,
  input logic                   wready,

  input logic [ID_WIDTH-1:0]    bid,
  input logic [AXI_RESP_W-1:0]  bresp,
  input logic                   bvalid,
  input logic                   bready,

  input logic [ID_WIDTH-1:0]    arid,
  input logic [ADDR_WIDTH-1:0]  araddr,
  input logic [AXI_LEN_W-1:0]   arlen,
  input logic [AXI_SIZE_W-1:0]  arsize,
  input logic [AXI_BURST_W-1:0] arburst,
  input logic                   arlock,
  input logic [AXI_CACHE_W-1:0] arcache,
  input logic [AXI_PROT_W-1:0]  arprot,
  input logic [AXI_QOS_W-1:0]   arqos,
  input logic                   arvalid,
  input logic                   arready,

  input logic [ID_WIDTH-1:0]    rid,
  input logic [DATA_WIDTH-1:0]  rdata,
  input logic [AXI_RESP_W-1:0]  rresp,
  input logic                   rlast,
  input logic                   rvalid,
  input logic                   rready
);

  if (ADDR_WIDTH <= AXI_PAGE_BITS || DATA_WIDTH < 8 || (DATA_WIDTH & (DATA_WIDTH - 1)) != 0
      || ID_WIDTH < 1 || MAX_OUTSTANDING < 1) begin : gen_param_check
    $error("msch_axi_checker: illegal parameters (ADDR_WIDTH %0d, DATA_WIDTH %0d, ID_WIDTH %0d, MAX_OUTSTANDING %0d)",
           ADDR_WIDTH, DATA_WIDTH, ID_WIDTH, MAX_OUTSTANDING);
  end

  localparam int unsigned MAX_SIZE = $clog2(DATA_WIDTH / 8);
  localparam int unsigned IDX_W    = idx_width(MAX_OUTSTANDING);
  localparam int unsigned CNT_W    = count_width(MAX_OUTSTANDING);
  // Bytes in one burst: up to 256 beats of 128 bytes.
  localparam int unsigned TOTAL_W  = AXI_LEN_W + 1 + 7 + 1;

  // Rule flags, one per rule of the specification. High = violated this cycle.
  logic v_rst_1, v_rst_2;
  logic v_hs_1, v_hs_2, v_hs_3, v_hs_4;
  logic v_addr_1, v_addr_2, v_addr_3, v_addr_4, v_addr_5, v_addr_6, v_addr_7;
  logic v_w_1, v_r_1, v_r_2, v_b_1, v_resp_1, v_chk_1;

  logic aw_hs, w_hs, b_hs, ar_hs, r_hs;
  assign aw_hs = awvalid && awready;
  assign w_hs  = wvalid  && wready;
  assign b_hs  = bvalid  && bready;
  assign ar_hs = arvalid && arready;
  assign r_hs  = rvalid  && rready;

  // ---------------------------------------------------------------------------
  // Reset (AXI-RST-1, AXI-RST-2)

  // VALID must be low in every cycle that follows a rising edge at which
  // aresetn was sampled low (AMBA AXI A3.1.2). The cycle before that
  // edge is not covered: reset may arrive while VALID is legally high.
  // started_q keeps the unknown aresetn_q of the very first edge out of it.
  // Only an initial value can say that no edge has passed yet; the checker is
  // never synthesised into the design, so it may have one.
  logic aresetn_q;   // aresetn at the previous edge
  /* verilator lint_off PROCASSINIT */
  logic started_q = 1'b0;
  /* verilator lint_on PROCASSINIT */
  always_ff @(posedge aclk) begin
    aresetn_q <= aresetn;
    started_q <= 1'b1;
  end

  logic in_reset;
  assign in_reset = started_q && !aresetn_q;
  assign v_rst_1  = in_reset && (awvalid || wvalid || arvalid);
  assign v_rst_2  = in_reset && (rvalid || bvalid);

  // ---------------------------------------------------------------------------
  // Handshake stability (AXI-HS-1 to AXI-HS-4)

  typedef logic [ID_WIDTH + ADDR_WIDTH + AXI_LEN_W + AXI_SIZE_W + AXI_BURST_W + 1
                 + AXI_CACHE_W + AXI_PROT_W + AXI_QOS_W - 1:0] addr_payload_t;
  typedef logic [DATA_WIDTH + DATA_WIDTH / 8:0] w_payload_t;
  typedef logic [ID_WIDTH + DATA_WIDTH + AXI_RESP_W:0] r_payload_t;
  typedef logic [ID_WIDTH + AXI_RESP_W - 1:0] b_payload_t;

  addr_payload_t aw_pl, ar_pl, aw_pl_q, ar_pl_q;
  w_payload_t    w_pl, w_pl_q;
  r_payload_t    r_pl, r_pl_q;
  b_payload_t    b_pl, b_pl_q;
  assign aw_pl = {awid, awaddr, awlen, awsize, awburst, awlock, awcache, awprot, awqos};
  assign ar_pl = {arid, araddr, arlen, arsize, arburst, arlock, arcache, arprot, arqos};
  assign w_pl  = {wdata, wstrb, wlast};
  assign r_pl  = {rid, rdata, rresp, rlast};
  assign b_pl  = {bid, bresp};

  // *_wait_q: VALID was high without READY at the previous edge.
  logic aw_wait_q, w_wait_q, ar_wait_q, r_wait_q, b_wait_q;
  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      aw_wait_q <= 1'b0;
      w_wait_q  <= 1'b0;
      ar_wait_q <= 1'b0;
      r_wait_q  <= 1'b0;
      b_wait_q  <= 1'b0;
    end else begin
      aw_wait_q <= awvalid && !awready;
      w_wait_q  <= wvalid  && !wready;
      ar_wait_q <= arvalid && !arready;
      r_wait_q  <= rvalid  && !rready;
      b_wait_q  <= bvalid  && !bready;
    end
  end

  always_ff @(posedge aclk) begin
    aw_pl_q <= aw_pl;
    w_pl_q  <= w_pl;
    ar_pl_q <= ar_pl;
    r_pl_q  <= r_pl;
    b_pl_q  <= b_pl;
  end

  assign v_hs_1 = aresetn && ((aw_wait_q && !awvalid) || (w_wait_q && !wvalid)
                              || (ar_wait_q && !arvalid));
  assign v_hs_2 = aresetn && ((aw_wait_q && aw_pl != aw_pl_q) || (w_wait_q && w_pl != w_pl_q)
                              || (ar_wait_q && ar_pl != ar_pl_q));
  assign v_hs_3 = aresetn && ((r_wait_q && !rvalid) || (b_wait_q && !bvalid));
  assign v_hs_4 = aresetn && ((r_wait_q && r_pl != r_pl_q) || (b_wait_q && b_pl != b_pl_q));

  // ---------------------------------------------------------------------------
  // Address legality (AXI-ADDR-1 to AXI-ADDR-7)

  // Bit k-1 is set when the request breaks AXI-ADDR-k.
  function automatic logic [6:0] addr_faults(
    input logic [ADDR_WIDTH-1:0]  addr,
    input logic [AXI_LEN_W-1:0]   len,
    input logic [AXI_SIZE_W-1:0]  size,
    input logic [AXI_BURST_W-1:0] burst,
    input logic                   lock,
    input logic [AXI_CACHE_W-1:1] cache   // bit 0 (bufferable) has no rule
  );
    logic [TOTAL_W-1:0]  beat_bytes, total;
    logic [ADDR_WIDTH:0] first, last;
    logic [6:0]          f;
    beat_bytes = TOTAL_W'(1) << size;
    total      = TOTAL_W'({1'b0, len} + 1'b1) << size;
    first      = {1'b0, addr} & ~((ADDR_WIDTH + 1)'(beat_bytes) - 1'b1);
    last       = first + (ADDR_WIDTH + 1)'(total) - 1'b1;
    f[0] = burst == AXI_BURST_RESERVED;
    f[1] = 32'(size) > MAX_SIZE;
    f[2] = burst == AXI_BURST_WRAP
           && (!(len inside {8'd1, 8'd3, 8'd7, 8'd15}) || (addr & ADDR_WIDTH'(beat_bytes - 1'b1)) != '0);
    f[3] = burst == AXI_BURST_FIXED && 32'(len) >= AXI_MAX_BEATS_FIXED;
    f[4] = burst == AXI_BURST_INCR
           && (first >> AXI_PAGE_BITS) != (last >> AXI_PAGE_BITS);
    f[5] = lock && (32'(len) >= AXI_MAX_BEATS_EXCL || 32'(total) > AXI_MAX_EXCL_BYTES
                    || (total & (total - 1'b1)) != '0
                    || (addr & ADDR_WIDTH'(total - 1'b1)) != '0);
    f[6] = !cache[1] && cache[3:2] != 2'b00;
    return f;
  endfunction

  logic [6:0] aw_faults, ar_faults, addr_bad;
  assign aw_faults = addr_faults(awaddr, awlen, awsize, awburst, awlock, awcache[AXI_CACHE_W-1:1]);
  assign ar_faults = addr_faults(araddr, arlen, arsize, arburst, arlock, arcache[AXI_CACHE_W-1:1]);
  assign addr_bad  = {7{aresetn && awvalid}} & aw_faults | {7{aresetn && arvalid}} & ar_faults;
  assign {v_addr_7, v_addr_6, v_addr_5, v_addr_4, v_addr_3, v_addr_2, v_addr_1} = addr_bad;

  // ---------------------------------------------------------------------------
  // Write data against write addresses (AXI-W-1)
  //
  // The n-th W burst belongs to the n-th AW. u_awlen holds the lengths of
  // addresses whose data has not finished; u_early holds the lengths of data
  // bursts that finished before their address arrived. At most one of the two
  // is non-empty while the port is legal.

  logic                 aw_pending, early_pending;
  logic [AXI_LEN_W-1:0] aw_head_len, early_head_len;
  logic                 awlen_push, awlen_pop, awlen_push_ready;
  logic                 early_push, early_pop, early_push_ready;
  logic [AXI_LEN_W:0]   w_beat_q;     // index of the next W beat in its burst
  logic                 w_len_known;  // the address of the W burst in progress is known
  logic [AXI_LEN_W-1:0] w_len;
  logic                 w_burst_done; // a W burst ends this cycle and its address is known

  assign w_len_known  = aw_pending || (aw_hs && !early_pending);
  assign w_len        = aw_pending ? aw_head_len : awlen;
  assign w_burst_done = w_hs && wlast && w_len_known;

  assign awlen_push  = aw_hs && !early_pending && !(w_burst_done && !aw_pending);
  assign awlen_pop   = w_hs && wlast && aw_pending;
  assign early_push  = w_hs && wlast && !w_len_known;
  assign early_pop   = aw_hs && early_pending;

  // The FIFO levels are not needed: the checker only asks whether each is empty.
  /* verilator lint_off PINCONNECTEMPTY */
  msch_fifo #(.WIDTH(AXI_LEN_W), .DEPTH(MAX_OUTSTANDING)) u_awlen (
    .aclk, .aresetn,
    .push_valid(awlen_push), .push_ready(awlen_push_ready), .push_data(awlen),
    .pop_valid(aw_pending),  .pop_ready(awlen_pop),         .pop_data(aw_head_len),
    .level()
  );

  msch_fifo #(.WIDTH(AXI_LEN_W), .DEPTH(MAX_OUTSTANDING)) u_early (
    .aclk, .aresetn,
    .push_valid(early_push),   .push_ready(early_push_ready), .push_data(w_beat_q[AXI_LEN_W-1:0]),
    .pop_valid(early_pending), .pop_ready(early_pop),         .pop_data(early_head_len),
    .level()
  );
  /* verilator lint_on PINCONNECTEMPTY */

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      w_beat_q <= '0;
    end else if (w_hs) begin
      w_beat_q <= wlast ? '0 : w_beat_q + 1'b1;
    end
  end

  assign v_w_1 = aresetn && (
      (w_hs && w_len_known && (wlast != (w_beat_q == {1'b0, w_len})))
      // A burst begun before its address that is already longer than it:
      // its beats are past the end, where WLAST low no longer stands out.
      || (w_hs && w_len_known && w_beat_q > {1'b0, w_len})
      // A burst longer than any AXI4 burst, before its address is known.
      || (w_hs && !w_len_known && !wlast && w_beat_q == (AXI_LEN_W + 1)'(255))
      || (aw_hs && early_pending && early_head_len != awlen));

  // ---------------------------------------------------------------------------
  // Outstanding transactions and responses (AXI-R-1, AXI-R-2, AXI-B-1, AXI-RESP-1)
  //
  // Each table is a list in request order with no gaps. A response belongs to
  // the oldest entry with its ID, because AXI completes same-ID transactions
  // in order.

  typedef struct packed {
    logic [ID_WIDTH-1:0]  id;
    logic [AXI_LEN_W-1:0] len;
    logic [AXI_LEN_W-1:0] beat;   // R beats already transferred
    logic                 lock;
  } rd_entry_t;

  typedef struct packed {
    logic [ID_WIDTH-1:0] id;
    logic                lock;
    logic                data_done;  // the last W beat has been transferred
  } wr_entry_t;

  rd_entry_t        rd_q [MAX_OUTSTANDING];
  rd_entry_t        rd_d [MAX_OUTSTANDING];
  logic [CNT_W-1:0] rd_count_q, rd_count_d;
  wr_entry_t        wr_q [MAX_OUTSTANDING];
  wr_entry_t        wr_d [MAX_OUTSTANDING];
  logic [CNT_W-1:0] wr_count_q, wr_count_d;

  logic             rd_hit, b_hit, wr_open_hit;
  logic [IDX_W-1:0] rd_idx, b_idx, wr_open_idx;
  logic             rd_full, wr_full;

  always_comb begin
    rd_hit = 1'b0;
    rd_idx = '0;
    b_hit  = 1'b0;
    b_idx  = '0;
    wr_open_hit = 1'b0;
    wr_open_idx = '0;
    for (int unsigned i = 0; i < MAX_OUTSTANDING; i++) begin
      if (!rd_hit && i < 32'(rd_count_q) && rd_q[i].id == rid) begin
        rd_hit = 1'b1;
        rd_idx = IDX_W'(i);
      end
      if (!b_hit && i < 32'(wr_count_q) && wr_q[i].id == bid) begin
        b_hit = 1'b1;
        b_idx = IDX_W'(i);
      end
      if (!wr_open_hit && i < 32'(wr_count_q) && !wr_q[i].data_done) begin
        wr_open_hit = 1'b1;
        wr_open_idx = IDX_W'(i);
      end
    end
  end

  // Reads: count beats, remove on RLAST, then append a new address.
  always_comb begin
    rd_d       = rd_q;
    rd_count_d = rd_count_q;
    if (r_hs && rd_hit) begin
      if (rlast) begin
        for (int unsigned i = 0; i + 1 < MAX_OUTSTANDING; i++) begin
          if (i >= 32'(rd_idx)) rd_d[i] = rd_q[i + 1];
        end
        rd_count_d = rd_count_q - 1'b1;
      end else begin
        rd_d[rd_idx].beat = rd_q[rd_idx].beat + 1'b1;
      end
    end
    rd_full = 32'(rd_count_d) == MAX_OUTSTANDING;
    if (ar_hs && !rd_full) begin
      rd_d[IDX_W'(rd_count_d)] = '{id: arid, len: arlen, beat: '0, lock: arlock};
      rd_count_d = rd_count_d + 1'b1;
    end
  end

  // Writes: mark finished data, remove on B, then append a new address.
  always_comb begin
    wr_d       = wr_q;
    wr_count_d = wr_count_q;
    if (w_burst_done && aw_pending && wr_open_hit) begin
      wr_d[wr_open_idx].data_done = 1'b1;
    end
    if (b_hs && b_hit) begin
      for (int unsigned i = 0; i + 1 < MAX_OUTSTANDING; i++) begin
        if (i >= 32'(b_idx)) wr_d[i] = wr_d[i + 1];
      end
      wr_count_d = wr_count_q - 1'b1;
    end
    wr_full = 32'(wr_count_d) == MAX_OUTSTANDING;
    if (aw_hs && !wr_full) begin
      wr_d[IDX_W'(wr_count_d)] = '{id: awid, lock: awlock,
                                   data_done: early_pending || (w_burst_done && !aw_pending)};
      wr_count_d = wr_count_d + 1'b1;
    end
  end

  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      rd_count_q <= '0;
      wr_count_q <= '0;
    end else begin
      rd_count_q <= rd_count_d;
      wr_count_q <= wr_count_d;
    end
  end

  // Table contents are qualified by the counts and need no reset.
  always_ff @(posedge aclk) begin
    rd_q <= rd_d;
    wr_q <= wr_d;
  end

  assign v_r_1    = aresetn && rvalid && !rd_hit;
  assign v_r_2    = aresetn && rvalid && rd_hit && (rlast != (rd_q[rd_idx].beat == rd_q[rd_idx].len));
  assign v_b_1    = aresetn && bvalid && !(b_hit && wr_q[b_idx].data_done);
  assign v_resp_1 = aresetn && ((rvalid && rd_hit && rresp == AXI_RESP_EXOKAY && !rd_q[rd_idx].lock)
                                || (bvalid && b_hit && bresp == AXI_RESP_EXOKAY && !wr_q[b_idx].lock));
  assign v_chk_1  = aresetn && ((awlen_push && !awlen_push_ready) || (early_push && !early_push_ready)
                                || (ar_hs && rd_full) || (aw_hs && wr_full));

  // ---------------------------------------------------------------------------
  // Assertions. In formal, rules on signals the environment drives are assumed.

`ifdef MSCH_ASSERTIONS
  // Which side's rules the design under test is responsible for.
  localparam bit DUT_DRIVES_MGR = DUT_IS_MANAGER;
  localparam bit DUT_DRIVES_SUB = !DUT_IS_MANAGER;

`ifdef MSCH_FORMAL
  `define MSCH_CHK_RULE(name, rule, flag, dut_drives) \
    if (dut_drives) begin \
      a_``name: assert (!(flag)); \
    end else begin \
      m_``name: assume (!(flag)); \
    end
`else
  `define MSCH_CHK_RULE(name, rule, flag, dut_drives) \
    a_``name: assert (!(flag)) \
      else $error("%m: %s broken by the %s", rule, (dut_drives) ? "design under test" : "testbench");
`endif

  always_ff @(posedge aclk) begin
    `MSCH_CHK_RULE(axi_rst_1,   "AXI-RST-1",   v_rst_1,   DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_rst_2,   "AXI-RST-2",   v_rst_2,   DUT_DRIVES_SUB)
    `MSCH_CHK_RULE(axi_hs_1,    "AXI-HS-1",    v_hs_1,    DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_hs_2,    "AXI-HS-2",    v_hs_2,    DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_hs_3,    "AXI-HS-3",    v_hs_3,    DUT_DRIVES_SUB)
    `MSCH_CHK_RULE(axi_hs_4,    "AXI-HS-4",    v_hs_4,    DUT_DRIVES_SUB)
    `MSCH_CHK_RULE(axi_addr_1,  "AXI-ADDR-1",  v_addr_1,  DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_addr_2,  "AXI-ADDR-2",  v_addr_2,  DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_addr_3,  "AXI-ADDR-3",  v_addr_3,  DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_addr_4,  "AXI-ADDR-4",  v_addr_4,  DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_addr_5,  "AXI-ADDR-5",  v_addr_5,  DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_addr_6,  "AXI-ADDR-6",  v_addr_6,  DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_addr_7,  "AXI-ADDR-7",  v_addr_7,  DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_w_1,     "AXI-W-1",     v_w_1,     DUT_DRIVES_MGR)
    `MSCH_CHK_RULE(axi_r_1,     "AXI-R-1",     v_r_1,     DUT_DRIVES_SUB)
    `MSCH_CHK_RULE(axi_r_2,     "AXI-R-2",     v_r_2,     DUT_DRIVES_SUB)
    `MSCH_CHK_RULE(axi_b_1,     "AXI-B-1",     v_b_1,     DUT_DRIVES_SUB)
    `MSCH_CHK_RULE(axi_resp_1,  "AXI-RESP-1",  v_resp_1,  DUT_DRIVES_SUB)
    a_chk_1: assert (!v_chk_1)
      else $error("%m: CHK-1 checker capacity MAX_OUTSTANDING (%0d) exceeded", MAX_OUTSTANDING);
  end

  `undef MSCH_CHK_RULE
`endif

endmodule
