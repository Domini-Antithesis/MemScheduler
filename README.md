# MemScheduler

**A configurable AXI4 memory traffic scheduler and regulator for FPGAs and SoCs.**

MemScheduler is a synthesizable SystemVerilog IP block. It sits between several AXI4 bus managers (CPUs, accelerators, DMA engines, streaming peripherals) and a single AXI4 memory port. It decides the **order** and the **rate** at which their requests reach the memory controller, returns every response to the manager that asked for it, and records in hardware why each manager waited.

Out of reset it is a correct N:1 AXI4 fan-in and needs no software. Through an AXI4-Lite register interface it adds:

- four priority levels;
- weighted fair sharing, charged by requests, beats or bytes;
- outstanding-transaction caps and token-bucket bandwidth caps;
- write-data gating and isolation of the shared response channels;
- telemetry counters with exact snapshot semantics.

The repository also contains:

- **Verification**: cocotb testbenches on Verilator, independent reference models, protocol checkers and a fan-in scoreboard; constrained-random regression; functional and code coverage; and formal proofs with SymbiYosys.
- **Performance**: a harness that measures shares, caps, latency and isolation under nine workloads.
- **Synthesis**: a fully open-source flow for the Lattice ECP5.
- **Software**: a Python driver, and worked examples in Python and C.

**Version 1.0.0.** The default configuration (4 managers, 128-bit data, telemetry on) uses 23 157 LUT4 and meets 75 MHz on a Lattice LFE5U-85F, speed grade 8.

---

## Contents

1. [Why MemScheduler](#1-why-memscheduler)
2. [Features](#2-features)
3. [Architecture](#3-architecture)
4. [Interfaces](#4-interfaces)
5. [Parameters](#5-parameters)
6. [Register map](#6-register-map)
7. [Programming guide](#7-programming-guide)
8. [Telemetry](#8-telemetry)
9. [Error handling and fault containment](#9-error-handling-and-fault-containment)
10. [Performance](#10-performance)
11. [Integration guide](#11-integration-guide)
12. [Implementation results](#12-implementation-results)
13. [Repository layout](#13-repository-layout)
14. [Getting started](#14-getting-started)
15. [Verification](#15-verification)
16. [Engineering practices](#16-engineering-practices)
17. [Dependencies and third-party tools](#17-dependencies-and-third-party-tools)
18. [Known limitations](#18-known-limitations)
19. [Copyright](#19-copyright)

---

## 1. Why MemScheduler

In most FPGA and SoC designs several managers share one memory port, and each wants something different:

- A CPU wants low latency for small cache-line requests.
- Accelerators and DMA engines want long bursts and as much bandwidth as they can get.
- A video or network stream wants a steady rate.

A conventional round-robin AXI interconnect is correct and cheap. It leaves the system designer with four problems:

| Problem | Consequence | What MemScheduler does |
| --- | --- | --- |
| **Round robin counts requests, not bytes** | A manager issuing 256-beat bursts gets many times the bandwidth of one issuing 4-beat bursts, though both "get a turn" equally often | Weighted fair sharing in virtual time, charged per request, per beat or per byte |
| **No caps** | One aggressive manager can fill the memory controller's queues and raise everyone's latency | Per-manager outstanding caps and token-bucket bandwidth caps |
| **Shared return channels** | One manager that is slow to accept read data or write responses stalls those channels for everyone | Buffered write responses, reserved read-data buffers and write-data gating |
| **No visibility** | When a client misses a deadline, nothing records whether it was starved, throttled by its own limits or waiting on memory | Per-manager request, byte, occupancy, queueing and stall-cause counters |

MemScheduler works at the **transaction level**. It does not issue DRAM commands (ACT, PRE, refresh) and does not replace a memory controller. It sits in front of one and decides which AXI4 transaction goes next.

---

## 2. Features

### Datapath and protocol

- **N:1 AXI4 fan-in**: 2 to 16 upstream AXI4 subordinate ports and one downstream AXI4 manager port, on one clock.
- **Full AXI4**: FIXED, INCR and WRAP bursts of 1 to 256 beats, narrow transfers and exclusive access. AxCACHE, AxPROT and AxQOS are forwarded.
- **ID extension by prefix**: the downstream ID is `{manager index, upstream ID}`. Responses are routed without lookup tables, and per-ID ordering is preserved.
- **Write path**:
  - Write data is accepted before, with or after its address.
  - It is forwarded in downstream AW commit order, one whole burst at a time, never interleaved.
  - WVALID never waits for AWREADY.
- **WLAST regeneration**: the downstream WLAST comes from the committed AWLEN. An upstream WLAST that disagrees is reported and cannot corrupt the downstream protocol.
- **Read path**: buffered, with a read-data buffer per manager whose space is reserved at commit; or cut-through, when `R_BUF_DEPTH = 0`.

### Scheduling policy

- **Independent read and write arbiters**, each with its own state.
- **Four strict priority levels** per manager.
- **Virtual-time weighted fair sharing** within a level:
  - Each manager has an 8-bit stride, and its share is proportional to 1/stride.
  - Ties are broken round-robin.
  - A catch-up clamp stops a manager that was idle from banking credit.
- **Selectable cost unit** per direction: request, beat or byte.
- **Work-conserving**: if any request is eligible and the issue stage can accept it, a request commits in that cycle.
- **Single-cycle decision**, committed directly into an issue register. All accounting happens on that edge.

### Regulation and isolation

- **Outstanding caps** per manager and direction, from 0 (blocked) up to the hardware maximum.
- **Token-bucket bandwidth caps** per manager and direction: a rate and a capacity, with a refill period shared by every bucket.
- **Admission enable with drain**, per manager and global:
  - New requests are back-pressured while accepted work completes.
  - An idle status bit reports when draining has finished.
- **Write-data gating**: a write address becomes eligible only once its data is buffered. A manager that withholds write data therefore cannot stall the shared W channel.
- **Response-path isolation**: buffered write responses, plus read-data space reserved at commit. Downstream RREADY and BREADY never depend on one manager's behaviour.
- **QoS override**: a programmable AxQOS value per manager.

### Control, observability and software

- **AXI4-Lite control port**, with a register block generated from a single SystemRDL source.
- **Discovery registers**: the identifier, the version, the source revision and every hardware parameter software needs.
- **Telemetry**, per manager and direction:
  - committed requests and bytes;
  - occupancy and queue accumulators, which give exact mean latencies by Little's law;
  - four or five stall-cause counters;
  - the longest head wait.

  Two global counters count cycles and write head-of-line stalls. Snapshot and clear commands give gapless, consistent measurement intervals. The per-manager counters are held in block RAM.
- **Error detection**: invalid response ID prefixes, unexpected responses and WLAST mismatches.
  - Errors set sticky write-1-to-clear flags.
  - The first error's details are recorded.
  - Errors can raise a level interrupt.
- **Software**:
  - a generated C header and a generated Python register model;
  - a Python helper library that turns weights and bandwidth caps into register values;
  - a Python driver that works over any 32-bit register bus;
  - worked examples in Python and C.

### Engineering

- **Parameter checking at elaboration**: an illegal parameter value stops elaboration with a message that names it.
- **Out-of-reset defaults that work**: equal shares, beat cost, one priority level, every manager enabled, gating on, no bandwidth caps, outstanding caps at their maxima.
- **Portable, synthesizable SystemVerilog**, lint-clean under Verilator `-Wall`. It uses no vendor primitives and no `initial` blocks; memories are inferred from plain arrays.
- **Fully open-source flows** for simulation, formal verification, performance measurement and FPGA synthesis, with a pinned, checksum-verified toolchain.

---

## 3. Architecture

### 3.1 System context

```mermaid
flowchart LR
  subgraph managers["Upstream AXI4 managers"]
    cpu["CPU"]
    acc["Accelerator"]
    dma["DMA"]
    vid["Stream"]
  end
  cfg["Control CPU<br/>(AXI4-Lite)"]
  ms["MemScheduler"]
  mc["Memory controller<br/>(AXI4 subordinate)"]
  dram[("DRAM")]
  cpu --> ms
  acc --> ms
  dma --> ms
  vid --> ms
  cfg -. registers, interrupt .-> ms
  ms --> mc --> dram
```

MemScheduler is the only path from the managers to the memory controller. The controller remains responsible for DRAM commands, timing, refresh and the PHY.

### 3.2 Block diagram

```mermaid
flowchart LR
  subgraph per_mgr["Per manager i (× N)"]
    arq["AR queue"]
    awq["AW queue"]
    wf["W FIFO"]
    reg["Regulators<br/>outstanding · token bucket<br/>response space · W gating"]
    rbuf["R buffer<br/>(reserved)"]
    bbuf["B buffer"]
  end
  rarb["Read arbiter<br/>priority + virtual time"]
  warb["Write arbiter<br/>priority + virtual time"]
  rissue["AR issue register<br/>ID prefix · QoS"]
  wissue["AW issue register<br/>ID prefix · QoS"]
  word["Write-order FIFO<br/>(owner, beats)"]
  wmux["W mux<br/>burst lock · WLAST generation"]
  rroute["R router<br/>by ID prefix"]
  broute["B router<br/>by ID prefix"]
  csr["Register block<br/>(SystemRDL)"]
  tel["Telemetry<br/>(block RAM)"]
  down["Downstream AXI4 port"]

  arq --> rarb
  awq --> warb
  reg -. eligible .-> rarb
  reg -. eligible .-> warb
  rarb --> rissue --> down
  warb --> wissue --> down
  wissue -- "push on commit" --> word
  word --> wmux
  wf --> wmux --> down
  down --> rroute --> rbuf
  down --> broute --> bbuf
  csr -. config .-> reg
  csr -. config .-> rarb
  csr -. config .-> warb
  tel -. snapshots .-> csr
```

### 3.3 Design principles

1. **Correctness before policy.** The datapath is a correct AXI4 fan-in in every configuration. The policy only decides which eligible request goes next, so it can never create an illegal sequence.
2. **Regulation is separate from arbitration.**
   - Regulators decide whether a manager *may* issue: caps, data availability, buffer space.
   - The arbiter decides who goes *first* among those that may.
   - Each can be reasoned about, verified and extended on its own.
3. **The decision is the commit.** A request is chosen by loading it into the issue register, and AXI forbids withdrawing a VALID. Every counter moves on that one edge, so a decision and its accounting can never disagree.
4. **Shared channels never depend on one manager.** Downstream R and B never wait for an upstream READY. With gating on, downstream W waits only for data that is already buffered.
5. **Measure exactly what is cheap to measure.** Event counters and occupancy accumulators give exact means. Distributions and percentiles are left to the testbench.

### 3.4 Transaction flow

**Read:**

1. The manager's AR handshake places the request in its AR queue, with its cost and pass increment precomputed.
2. At the head of the queue, once its regulator reports it eligible, the read arbiter may select it.
3. The request commits into the AR issue register. Its pass, token bucket, outstanding count and read-buffer credits are charged on that edge.
4. The downstream ARID carries the manager prefix.
5. Returning R beats are steered by that prefix into the manager's read buffer, with RREADY held high.
6. They are delivered upstream with the original ID restored.

**Write:**

1. W beats may arrive before their AW.
2. The write arbiter selects among eligible AW heads. With gating on, eligibility also requires the burst's data to be buffered.
3. On commit, the owner and beat count are pushed into the write-order FIFO in the same cycle.
4. The W mux forwards exactly that burst's beats downstream and regenerates WLAST from the beat count. It moves on to the next owner with no idle cycle between bursts.
5. The downstream B response is routed by its ID prefix into the manager's B buffer.

### 3.5 Where each mechanism acts

| Point | Mechanism | Effect |
| --- | --- | --- |
| Upstream AR/AW handshake | Queue space, admission enable | Bounds the work held inside the block; enables draining |
| Upstream W handshake | W FIFO space | Bounds buffered write data |
| Eligibility | Outstanding cap, token bucket, read credits or B slots, write-data gating | **Regulation**: who *may* issue |
| Selection | Priority level, then virtual-time pass, then round robin | **Arbitration**: who issues *first* |
| Commit | Accounting edge | The one place where every counter moves |
| Downstream R and B | Buffers with reserved space | Isolation from slow managers |
| Downstream W | Write-order FIFO, burst lock, WLAST generation | AXI4 ordering; containment of a bad WLAST |

### 3.6 RTL modules

| Module | File | Role |
| --- | --- | --- |
| `memscheduler` | `rtl/top/memscheduler.sv` | Top level: flat AXI ports, parameter checks, register block and core |
| `msch_csr` | `rtl/csr/msch_csr.sv` | Glue between the generated register block and the core: discovery values, absent-manager windows, telemetry reads, error capture, interrupt |
| `msch_regs`, `msch_regs_pkg` | `rtl/csr/generated/` | AXI4-Lite register block generated from `regs/memscheduler.rdl` |
| `msch_core` | `rtl/core/msch_core.sv` | Connects every datapath and control block |
| `msch_ingress` | `rtl/core/msch_ingress.sv` | Per-manager AR/AW queues with admission control and descriptor preparation |
| `msch_wdata_buf` | `rtl/core/msch_wdata_buf.sv` | Per-manager write-data FIFO, with the counters write-data gating needs |
| `msch_regulator` | `rtl/core/msch_regulator.sv` | Outstanding count, token bucket, response space, eligibility and stall cause |
| `msch_pass_inc` | `rtl/core/msch_pass_inc.sv` | Pass increment (cost × stride) of a head request |
| `msch_arbiter` | `rtl/core/msch_arbiter.sv` | Priority and virtual-time selection, with the state update |
| `msch_issue` | `rtl/core/msch_issue.sv` | Issue register: ID prefix, QoS override, downstream AxVALID |
| `msch_wmux` | `rtl/core/msch_wmux.sv` | Write-order FIFO, burst lock, WLAST generation and mismatch detection |
| `msch_rresp` | `rtl/core/msch_rresp.sv` | Read-response routing, buffered or cut-through, with error detection |
| `msch_bresp` | `rtl/core/msch_bresp.sv` | Write-response routing and buffering, with error detection |
| `msch_telemetry` | `rtl/core/msch_telemetry.sv` | Counters in block RAM, fed by narrow accumulators, with snapshot and clear |
| `msch_fifo` | `rtl/common/msch_fifo.sv` | Parameterised synchronous FIFO used throughout |
| `msch_pkg` | `rtl/pkg/msch_pkg.sv` | Shared constants, types and parameter-derivation functions |

---

## 4. Interfaces

| Interface | Role of MemScheduler | Signal prefix | Protocol |
| --- | --- | --- | --- |
| Upstream ports 0 … N−1 | Subordinate | `s_axi_` | AXI4 |
| Downstream port | Manager | `m_axi_` | AXI4 |
| Control port | Subordinate | `s_axil_` | AXI4-Lite, 32-bit data, 13-bit address |
| Clock, reset, interrupt | — | `aclk`, `aresetn`, `irq` | — |

The `s_`/`m_` prefixes give the role MemScheduler plays on that interface. They also follow the naming convention vendor tools use to infer AXI interfaces.

### 4.1 Upstream ports (packed per manager)

Each upstream signal is one flat vector holding all N managers. Manager *i* occupies slice `[(i+1)·W−1 : i·W]`, where W is the signal's width per manager, so in a concatenation manager 0 comes last. Flat vectors behave the same in every simulator, synthesis tool and IP packager.

| Channel | Signals (width per manager) | Direction |
| --- | --- | --- |
| AW | `awid` (S_ID_WIDTH), `awaddr` (ADDR_WIDTH), `awlen` (8), `awsize` (3), `awburst` (2), `awlock` (1), `awcache` (4), `awprot` (3), `awqos` (4), `awvalid` | in |
| | `awready` | out |
| W | `wdata` (DATA_WIDTH), `wstrb` (DATA_WIDTH/8), `wlast`, `wvalid` | in |
| | `wready` | out |
| B | `bid` (S_ID_WIDTH), `bresp` (2), `bvalid` | out |
| | `bready` | in |
| AR | `arid`, `araddr`, `arlen`, `arsize`, `arburst`, `arlock`, `arcache`, `arprot`, `arqos`, `arvalid` (widths as AW) | in |
| | `arready` | out |
| R | `rid` (S_ID_WIDTH), `rdata` (DATA_WIDTH), `rresp` (2), `rlast`, `rvalid` | out |
| | `rready` | in |

### 4.2 Downstream port

The downstream port has the same channels and widths, with the directions reversed. Its IDs (`m_axi_awid`, `m_axi_bid`, `m_axi_arid`, `m_axi_rid`) are `M_ID_WIDTH = S_ID_WIDTH + ⌈log2 NUM_MANAGERS⌉` bits wide, at most 12 bits.

### 4.3 Control port

`s_axil_awaddr` (13), `awprot` (3), `awvalid`, `awready`, `wdata` (32), `wstrb` (4), `wvalid`, `wready`, `bresp` (2), `bvalid`, `bready`, `araddr` (13), `arprot` (3), `arvalid`, `arready`, `rdata` (32), `rresp` (2), `rvalid`, `rready`.

The port decodes an 8 KiB window. The integrator's address decoder handles the upper address bits.

### 4.4 Clock, reset and interrupt

| Port | Direction | Meaning |
| --- | --- | --- |
| `aclk` | in | The single clock for every interface. There are no internal clock gates or generated clocks. |
| `aresetn` | in | Active-low reset, sampled synchronously; hold it low for at least 2 cycles |
| `irq` | out | Level interrupt, active high, registered |

While reset is applied:

- every VALID output and `irq` are low from the first edge at which reset is sampled;
- every READY output is low.

Reset MemScheduler together with every manager and the downstream subordinate. A reset during traffic aborts the whole system, and no transaction survives it. Synchronise an asynchronous system reset outside MemScheduler.

### 4.5 AXI4 profile

| Aspect | Behaviour |
| --- | --- |
| Burst types | FIXED, INCR and WRAP, forwarded unchanged |
| Lengths and sizes | 1–256 beats and any size up to the data width. Narrow transfers are forwarded. |
| Exclusive access | Forwarded. ID prefixing keeps each manager's exclusive pairs distinct, and EXOKAY responses are returned unchanged. |
| AxCACHE, AxPROT | Forwarded unchanged |
| AxQOS | Forwarded, or replaced per manager when the override is enabled |
| 4 KiB boundary | The managers' responsibility. Bursts are never split, so MemScheduler cannot create a violation. |
| Write-data interleaving | Never produced downstream (AXI4 forbids it) |
| Write data before address | Accepted upstream, within W FIFO space |
| Read interleaving and reordering | Accepted downstream across IDs, and passed through per manager |
| Not present | AxREGION, USER signals, the low-power interface, AXI5 extensions. Tie AxREGION to 0 if the downstream needs it. |

---

## 5. Parameters

| Parameter | Default | Legal values | Meaning |
| --- | --- | --- | --- |
| `NUM_MANAGERS` | 4 | 2 – 16 | Number of upstream ports (N) |
| `ADDR_WIDTH` | 32 | 32 – 64 | Address width of every port |
| `DATA_WIDTH` | 128 | 32, 64, 128, 256, 512 | Data width of every port |
| `S_ID_WIDTH` | 4 | 1 – 8 | Upstream ID width |
| `AR_QUEUE_DEPTH` | 4 | 2, 4, 8, 16 | Read-address queue entries per manager |
| `AW_QUEUE_DEPTH` | 4 | 2, 4, 8, 16 | Write-address queue entries per manager |
| `W_FIFO_DEPTH` | 16 | 2, 4, …, 256 | Write-data FIFO per manager, in beats |
| `R_BUF_DEPTH` | 32 | 0, or 2, 4, …, 256 | Read-data buffer per manager, in beats. 0 selects cut-through: smaller, with no read isolation. |
| `MAX_RD_OUTSTANDING` | 8 | 1 – 255 | Hardware maximum of each read outstanding cap |
| `MAX_WR_OUTSTANDING` | 8 | 1 – 255 | Hardware maximum of each write outstanding cap. It also sizes the B buffers and the write-order FIFO. |
| `TELEMETRY_EN` | 1 | 0, 1 | Include the telemetry counters and snapshot registers |
| `COUNTER_WIDTH` | 48 | 32 – 64 | Telemetry counter width |
| `SOURCE_REV` | 0 | Any 32-bit value | Source revision reported in the `SOURCE_REV` register, for example a commit hash |

**Derived:** `M_ID_WIDTH = S_ID_WIDTH + ⌈log2 NUM_MANAGERS⌉`.

**Elaboration checks:** any value outside its legal set stops elaboration with an `$error` that names the parameter. This includes depths that must be powers of two and data widths that are not.

How to choose each value for a system is in the [integration guide](#113-choosing-the-parameters).

### Named configurations

The verification, performance and synthesis flows use four named parameter sets, defined in `verif/configs.py`:

| Configuration | Purpose | Settings (differences from the defaults) |
| --- | --- | --- |
| **CFG-DEF** | The default configuration | None |
| **CFG-MIN** | Smallest legal design | N = 2, 32-bit data, 1-bit IDs, depth-2 queues and FIFO, cut-through reads, 1 outstanding each way, no telemetry |
| **CFG-NPOT** | A manager count that is not a power of two (so an invalid ID prefix exists) | N = 5, 3-bit IDs, 8-beat read buffers, 4-beat W FIFOs |
| **CFG-MAX** | The largest values | N = 16, 64-bit addresses, 512-bit data, 8-bit IDs, depth-16 queues, 256-beat FIFOs and buffers, 32 outstanding, 64-bit counters |

---

## 6. Register map

All registers are 32 bits and word-aligned, and WSTRB byte lanes are honoured. Unmapped addresses read zero, ignore writes and respond OKAY. The address map is the same in every configuration: the windows of managers that do not exist read zero and ignore writes.

The single source of truth is [`regs/memscheduler.rdl`](regs/memscheduler.rdl) (SystemRDL):

- `make regs` generates the RTL register block, the C header and the Python register model from it.
- `make regs-check` fails if any generated file is out of date.

**Access types:**

| Type | Meaning |
| --- | --- |
| RO | Read-only |
| RW | Read-write |
| W1C | Write 1 to clear |
| WP | Write pulse: self-clearing, reads 0 |

### 6.1 Address map

| Range | Content |
| --- | --- |
| `0x000` – `0x04C` | Global registers |
| `0x100 + i × 0x100` | Window of manager *i* (i = 0 … 15) |
| Anything else | Reads zero, writes ignored |

### 6.2 Global registers

| Offset | Register | Access | Fields and meaning |
| --- | --- | --- | --- |
| `0x000` | `ID` | RO | `VALUE` = `0x4D534348` ("MSCH") |
| `0x004` | `VERSION` | RO | `MAJOR` [31:24], `MINOR` [23:16], `PATCH` [15:0], semantic versioning. This release reports 1.0.0. |
| `0x008` | `HW_CFG0` | RO | `NUM_MANAGERS` [4:0], `S_ID_WIDTH` [11:8], `DATA_BYTES_LOG2` [14:12], `ADDR_WIDTH` [23:16], `TELEMETRY` [24], `COUNTER_WIDTH` [31:25] (0 without telemetry) |
| `0x00C` | `HW_CFG1` | RO | log2 of `AR_QUEUE_DEPTH` [3:0], `AW_QUEUE_DEPTH` [7:4], `W_FIFO_DEPTH` [11:8] and `R_BUF_DEPTH` [15:12] (0 means cut-through); `MAX_RD_OUTSTANDING` [23:16]; `MAX_WR_OUTSTANDING` [31:24] |
| `0x010` | `SOURCE_REV` | RO | The `SOURCE_REV` parameter |
| `0x020` | `CTRL` | RW | `ENABLE` [0] (reset 1): global admission enable. `RD_COST` [5:4] and `WR_COST` [7:6] (reset 1): cost unit, where 0 = request, 1 = beat, 2 = byte, 3 = beat. |
| `0x024` | `STATUS` | RO | `IDLE` [0]: every queue, FIFO and buffer is empty and nothing is outstanding. `IRQ` [1]: the current value of `irq`. |
| `0x028` | `CMD` | WP | `SNAPSHOT` [0]: copy every live counter into its snapshot register. `CLEAR` [1]: zero every live counter. Written together, the snapshot takes the values before the clear. |
| `0x02C` | `REG_PERIOD` | RW | `PERIOD` [15:0] (reset 1000): cycles between token-bucket refills, shared by every bucket. 0 behaves as 1. |
| `0x030` | `ERR_STATUS` | W1C | Sticky error flags: `R_ID_INVALID` [0], `R_UNEXPECTED` [1], `B_ID_INVALID` [2], `B_UNEXPECTED` [3], `WLAST_MISMATCH` [4] |
| `0x034` | `ERR_INFO` | RO | The first error seen while `ERR_STATUS` was zero: `ERR_TYPE` [2:0] (its bit index in `ERR_STATUS`), `MGR` [11:8], `DN_ID` [27:16], `VALID` [31] |
| `0x038` | `IRQ_EN` | RW | Interrupt enables, bit for bit with `ERR_STATUS` (reset 0) |
| `0x040` / `0x044` | `CYCLES_LO` / `_HI` | RO | Snapshot of the global cycle counter |
| `0x048` / `0x04C` | `W_HOL_STALL_LO` / `_HI` | RO | Snapshot of the write head-of-line stall counter |

### 6.3 Manager window (base `0x100 + i × 0x100`)

| Offset | Register | Access | Fields and meaning |
| --- | --- | --- | --- |
| `0x00` | `MGR_CTRL` | RW | `ENABLE` [0] (reset 1): admission enable. `PRIO` [5:4] (reset 0): priority level, 3 highest. `RD_TB_EN` [8], `WR_TB_EN` [9] (reset 0): token-bucket enables; a bucket starts full. `WGATE_EN` [12] (reset 1): write-data gating. `QOS_OVR_EN` [16], `QOS_OVR_VALUE` [23:20]: AxQOS override. |
| `0x04` | `MGR_STRIDE` | RW | `STRIDE` [7:0] (reset 16). The share within a level is proportional to 1/stride. 0 behaves as 1. |
| `0x08` | `MGR_LIMIT` | RW | `RD_LIMIT` [7:0], `WR_LIMIT` [15:8] (reset 255): outstanding caps. Values above the hardware maximum behave as the maximum; 0 blocks issue. |
| `0x10` / `0x14` | `RD_TB_RATE` / `RD_TB_CAP` | RW | Read bucket: `RATE` [15:0], bytes per refill period; `CAP` [23:0], bytes |
| `0x18` / `0x1C` | `WR_TB_RATE` / `WR_TB_CAP` | RW | Write bucket, encoded as the read bucket |
| `0x20` | `MGR_STATUS0` | RO | Live levels: `AR_LEVEL` [4:0], `AW_LEVEL` [12:8], `W_LEVEL` [24:16] (beats) |
| `0x24` | `MGR_STATUS1` | RO | `RD_OUTSTANDING` [7:0], `WR_OUTSTANDING` [15:8], `IDLE` [31] (nothing queued, buffered or outstanding) |
| `0x28` / `0x2C` | `RD_TB_LEVEL` / `WR_TB_LEVEL` | RO | Live token-bucket level in bytes, signed and sign-extended |
| `0x40` – `0x80` | Read telemetry block | RO | See [Telemetry](#8-telemetry) |
| `0xA0` – `0xE8` | Write telemetry block | RO | See [Telemetry](#8-telemetry) |

Configuration writes take effect at the next arbitration decision, with traffic running; they never alter committed or in-flight transactions. Every field value is either legal by construction or documented as an alias, so no configuration can produce an illegal AXI sequence.

---

## 7. Programming guide

Software is optional. Out of reset MemScheduler forwards traffic with fair arbitration:

- equal strides and beat cost, at one priority level;
- every manager enabled, and write-data gating on;
- no bandwidth caps, and outstanding caps at their hardware maxima.

### 7.1 Register sequences

**Discover.** Read `ID` (expect `0x4D534348`), `VERSION`, `HW_CFG0` and `HW_CFG1`. Stop if `ID` is wrong or `VERSION.MAJOR` is not 1. `HW_CFG0` and `HW_CFG1` give the parameters the IP was built with, so one driver can serve every configuration.

**Weighted shares.**

1. For weights *wᵢ*, set `STRIDEᵢ = max(1, round(255 × w_min / wᵢ))`, rounding halves up. The new strides apply from the next decision.
2. Choose the cost unit in `CTRL`: per request, per beat (the default) or per byte.

**Priority.** Write `MGR_CTRL.PRIO`. A higher level always goes first, so a busy high-priority manager can starve the others. Give each higher-level manager a token-bucket cap first, so that it is never uncapped at the higher level.

**Outstanding caps.** Write `MGR_LIMIT.RD_LIMIT` and `WR_LIMIT`. Lowering a cap below the current outstanding count cancels nothing: new commits wait until the count falls.

**Bandwidth cap of B bytes/s at clock f.** The cap per cycle is r = B / f.

1. Choose `REG_PERIOD` (shared by every bucket) as the smallest period with r × `REG_PERIOD` ≥ 50 for the smallest cap in use. Then set `RATE = round(r × REG_PERIOD)` for each cap. This keeps the rounding error of every cap within 1 %.
2. Set `CAP` to at least `RATE` plus the largest burst in bytes. Larger values allow longer bursts above the rate after a quiet period.
3. Write `RATE` and `CAP`, then set `RD_TB_EN` or `WR_TB_EN`.

**Measure an interval.**

1. Write `CMD = 0x3` (snapshot and clear) to start.
2. After the interval, write `CMD = 0x3` again.
3. Read the snapshot registers: they now hold exactly that interval's counts.

No polling is needed (see [Telemetry](#8-telemetry)).

**Drain a manager.** Clear `MGR_CTRL.ENABLE` and poll `MGR_STATUS1.IDLE`.

- New requests are back-pressured while queued and outstanding work completes.
- Write data for already-accepted addresses is still taken.
- If the manager has already sent data ahead of its next AW, that one AW is still accepted, so its data can drain.

Set `ENABLE` again to resume.

**Quiesce everything.** Clear `CTRL.ENABLE` and poll `STATUS.IDLE`. Configuration changes do not need quiescing; this is for system-level needs such as power-down.

**Handle an error.**

1. Read `ERR_INFO` (the first error) and `ERR_STATUS` (every error seen).
2. Write the same bits back to `ERR_STATUS` to clear them.

MemScheduler has already contained the fault; the error tells you that a connected component broke the protocol.

### 7.2 Worked example

Four managers on a 128-bit port at 75 MHz, so each direction peaks at 16 B × 75 MHz = 1.2 GB/s:

| Manager | Need | Setting |
| --- | --- | --- |
| 0, CPU | Low latency; must not starve the others | Priority 1; read cap 600 MB/s, write cap 300 MB/s |
| 1, accelerator | Twice the DMA's share | Priority 0, weight 4 |
| 2, DMA | Background copies | Priority 0, weight 2; read cap 150 MB/s |
| 3, stream | Steady, small | Priority 0, weight 1 |

**Weights.** Weights 4 : 2 : 1 give strides 64, 128 and 255 for managers 1 to 3. The lightest gets the largest stride. Manager 0 is alone at level 1, so its stride does not matter.

**Caps.** The three caps, with largest bursts of 64 bytes (a cache line) for the CPU and 256 bytes for the DMA, give:

| Register | Value |
| --- | --- |
| `REG_PERIOD` | 25 cycles, shared by every bucket |
| Manager 0 `RD_TB_RATE`, `RD_TB_CAP` | 200, 264 bytes: 200 B per 25 cycles at 75 MHz is 600 MB/s |
| Manager 0 `WR_TB_RATE`, `WR_TB_CAP` | 100, 164 bytes: 300 MB/s |
| Manager 2 `RD_TB_RATE`, `RD_TB_CAP` | 50, 306 bytes: 150 MB/s |

Every cap here is exact.

**Order of writes:** caps first, then the CPU's priority.

### 7.3 Python driver

`sw/python/memscheduler/` contains:

| Module | Content |
| --- | --- |
| `regs` | The generated register model: offsets, fields, access types and reset values |
| `helpers` | Register values from weights and bandwidth caps, in exact rational arithmetic, so that results do not depend on floating-point rounding |
| `driver` | `MemScheduler`, which applies the sequences above over any object with `read(offset)` and `write(offset, value)` for 32-bit words of the control window |

The worked example with the driver:

```python
from memscheduler.driver import MemScheduler

ms = MemScheduler(bus)  # bus: read(offset) -> int, write(offset, value)
hw = ms.discover()  # checks ID and VERSION.MAJOR; returns every parameter
ms.set_caps(
    {(0, "rd"): 600e6, (0, "wr"): 300e6, (2, "rd"): 150e6},  # bytes per second
    75e6,  # clock
    {(0, "rd"): 64, (0, "wr"): 64, (2, "rd"): 256},  # largest burst, bytes
)
ms.set_weights({1: 4, 2: 2, 3: 1})
ms.set_priority(0, 1)

ms.start_interval()  # CMD = snapshot and clear
...  # let traffic run
interval = ms.end_interval()  # every counter of the interval
interval.bandwidth(2, "rd", 75e6)  # bytes per second
interval.latency(2, "rd")  # mean cycles, commit to completion
interval.queueing_delay(2, "rd")  # mean cycles, acceptance to commit
interval.stall_fraction(2, "rd", "budget")  # share of time waiting on the cap
```

The driver has a few behaviours to know:

- `set_caps` sets every bucket at once, because the buckets share `REG_PERIOD`. Buckets not named are disabled.
- `set_limits`, `set_enabled`, `idle`, `errors` and `clear_errors` cover the remaining sequences.
- `helpers.buckets` raises `ValueError` if the caps are too far apart to share one refill period, or if a value does not fit its register.

`sw/python/examples/worked_example.py` runs the whole example on a Linux system with the IP mapped at a physical address. It maps the window through `/dev/mem`, configures, measures an interval and prints a report per manager:

```bash
sudo PYTHONPATH=sw/python python3 sw/python/examples/worked_example.py \
    --base 0x40000000 --clock-hz 75e6 --seconds 1
```

### 7.4 C header and example

`sw/c/memscheduler_regs.h` is generated by PeakRDL-cheader. It provides:

- a packed register-layout structure, `memscheduler_t`;
- for every field, its bit mask (`_bm`), bit position (`_bp`), width (`_bw`) and reset value (`_reset`).

```c
#include "memscheduler_regs.h"

#define MEMSCHEDULER_BASE 0x40000000u   /* example: the control window's base address */

volatile memscheduler_t *ms = (volatile memscheduler_t *)MEMSCHEDULER_BASE;

uint32_t ctrl = MEMSCHEDULER__CTRL__ENABLE_bm
              | (2u << MEMSCHEDULER__CTRL__RD_COST_bp);   /* reads charged per byte */
```

`sw/c/examples/worked_example.c` is the same worked example in C on that header, with 32-bit volatile accesses only: discovery, configuration and one measured interval. It builds with `gcc -std=gnu11 -Wall -Wextra -Werror -I sw/c`. Its test compiles it and checks that it leaves exactly the register image the Python driver leaves.

---

## 8. Telemetry

When `TELEMETRY_EN = 1`, each manager has a read and a write counter block, and there are two global counters.

- Live counters are never read directly.
- `CMD.SNAPSHOT` copies all of them into snapshot registers as of the cycle of the command, so every value read belongs to one consistent instant.
- `CMD.CLEAR` restarts them, and the two together start a gapless new interval.
- A counter of `COUNTER_WIDTH` bits occupies a `_LO`/`_HI` register pair; its unused upper bits read zero.

| Read block | Write block | Counter | Counts |
| --- | --- | --- | --- |
| `0x40` | `0xA0` | `REQS` | Committed requests |
| `0x48` | `0xA8` | `BYTES` | Committed bytes |
| `0x50` | `0xB0` | `OCC_ACC` | Outstanding count, summed every cycle |
| `0x58` | `0xB8` | `QUEUE_ACC` | Ingress queue occupancy, summed every cycle |
| `0x60` | `0xC0` | `STALL_DOWN` | Cycles the head waited because the issue stage was full |
| `0x68` | `0xC8` | `STALL_LIMIT` | Cycles the head waited on its outstanding cap or response space |
| `0x70` | `0xD0` | `STALL_BUDGET` | Cycles the head waited on its token bucket |
| `0x78` | `0xD8` | `STALL_ARB` | Cycles the head was eligible but not selected |
| — | `0xE0` | `STALL_WDATA` | Cycles the head waited for write data (gating) |
| `0x80` | `0xE8` | `HEAD_WAIT_MAX` | Longest single head wait, in cycles (32-bit, saturating) |

Each waiting cycle is charged to exactly one cause, in priority order: external causes before self-inflicted ones. The two global counters are:

- `CYCLES`;
- `W_HOL_STALL`, the cycles the downstream W channel waited for a burst's data.

**Command timing.** The per-manager counters live in block RAM: each counter has a narrow accumulator in flip-flops, and the accumulators are added into the RAM in turn. A command is therefore applied over one sweep of the counters:

- 73 cycles in the default configuration, and at most 289 with 16 managers;
- a telemetry read that arrives during the sweep is answered when the sweep ends;
- a second command written during the sweep is applied after it.

Software never needs to poll: a read issued after the `CMD` write's response always returns the new snapshot.

### Derived metrics

Over an interval with counter differences Δ:

| Metric | Formula | Meaning |
| --- | --- | --- |
| Bandwidth | ΔBYTES / ΔCYCLES × f_clk | Committed bytes per second |
| Mean downstream latency | ΔOCC_ACC / ΔREQS | Mean cycles from commit to downstream completion: the latency the memory system imposes |
| Mean queueing delay | ΔQUEUE_ACC / ΔREQS | Mean cycles from upstream acceptance to commit: the delay the scheduling policy imposes |
| Stall breakdown | ΔSTALL_x / ΔCYCLES | Fraction of time spent waiting for each cause |
| Mean request size | ΔBYTES / ΔREQS | Bytes per request |

The latency figures follow from Little's law and are exact in steady state. At interval boundaries, requests still in flight cause an error of at most (outstanding at the end − outstanding at the start) / ΔREQS.

**Example, with illustrative values.** Over an interval of `CYCLES` = 750 000 (10 ms at 75 MHz), the DMA's read counters read:

| Counter | Value |
| --- | --- |
| `REQS` | 5 800 |
| `BYTES` | 1 484 800 |
| `OCC_ACC` | 243 600 |
| `QUEUE_ACC` | 2 204 000 |
| `STALL_BUDGET` | 600 000 |

From these:

- Its read bandwidth is 1 484 800 / 750 000 × 75 MHz = 148.5 MB/s, in requests of 256 bytes.
- Each read spent 42 cycles behind MemScheduler and 380 cycles waiting in it.
- For 80 % of the time its head request was waiting for its token bucket.

So the DMA wants more than its 150 MB/s cap and is held there. The cap is working as set, and the long wait in MemScheduler is the cap's doing, not the other managers'.

### What each stall cause means

| Counter grows | The head request waited for | Look at |
| --- | --- | --- |
| `STALL_DOWN` | The downstream port: the controller is not accepting | The controller's bandwidth; this is not MemScheduler's policy |
| `STALL_LIMIT` | The manager's outstanding cap, or space in its read buffer or B buffer | `MGR_LIMIT`; `R_BUF_DEPTH` ([§11.4](#114-the-memory-controller-behind-it)); a manager slow to take its responses |
| `STALL_BUDGET` | The token bucket | The cap: intended if the manager is capped |
| `STALL_ARB` | Other managers chosen first | The weights and priorities: this is the policy at work |
| `STALL_WDATA` (writes) | The manager's own write data, with gating on | The manager: it issues AW well before its data |

**Wrapping.** Counters wrap. Compute differences modulo 2^`COUNTER_WIDTH`, and sample at least once per wrap period. At the default 48 bits, with a 16-byte bus at 75 MHz, `BYTES` wraps after about 65 hours at full rate. With 64-bit counters, wrapping is practically impossible.

---

## 9. Error handling and fault containment

| Fault | Containment | Reported as |
| --- | --- | --- |
| A manager stops accepting R | Its reserved read buffer fills, and its outstanding reads complete into it. Other managers' read data keeps flowing. | — |
| A manager stops accepting B | Its B buffer holds the responses. It runs out of write slots and stops issuing writes. Others are unaffected. | — |
| A manager withholds write data after its AW | With gating on, its AW is not eligible until the data is buffered, so the W channel never locks. With gating off, the W channel waits: a documented trade-off, counted by `W_HOL_STALL`. | — |
| A manager sends a wrong WLAST | Downstream WLAST comes from AWLEN, so the downstream protocol stays legal | `WLAST_MISMATCH` |
| The downstream returns an ID with an invalid manager prefix | The response is accepted, discarded and never routed | `R_ID_INVALID`, `B_ID_INVALID` |
| The downstream returns a response for a manager with nothing outstanding | The response is accepted, discarded and never routed | `R_UNEXPECTED`, `B_UNEXPECTED` |
| Software writes an unusual configuration | Every field value is legal or a documented alias. No configuration can produce an illegal AXI sequence. | — |

Details of the error registers:

- Each error sets its bit in `ERR_STATUS` one cycle after the event.
- `ERR_INFO` records the first error seen while `ERR_STATUS` was zero. If several errors occur in one cycle, it records the one with the lowest bit.
- `DN_ID` is the full downstream ID, or 0 for a WLAST mismatch, because AXI4 write data carries no ID.
- `irq` is the OR of `ERR_STATUS & IRQ_EN`, registered.

---

## 10. Performance

### 10.1 Cycle-level guarantees

These properties are checked by directed tests on every named configuration, against a downstream that is always ready:

| Path | Latency | Throughput |
| --- | --- | --- |
| Upstream AR/AW handshake → downstream AxVALID (uncontended) | ≤ 2 cycles | 1 request per cycle per direction, sustained |
| Upstream W → downstream WVALID | Forwarded once its AW has committed | 1 beat per cycle, with no idle cycle between bursts of different managers |
| Downstream R handshake → upstream RVALID | ≤ 2 cycles | 1 beat per cycle |
| Downstream B handshake → upstream BVALID | ≤ 2 cycles | 1 response per cycle |

**Fairness bound.** Take two managers at the same level that are continuously eligible over an interval. Their normalised service (cost × stride) differs by at most the sum of the largest single pass increment each incurs. This is:

- proved formally on the arbiter (the pass-window invariant);
- checked on the reference model over 10⁶ random decisions per cost unit;
- checked cycle by cycle against the running design.

**Regulation bound.** Over any interval of T cycles, a manager with its bucket enabled commits at most `CAP + max_request_bytes + RATE × ⌈T / PERIOD⌉` bytes. This is proved formally on the regulator for windows of any length. In simulation, the long-run rate under sustained demand is within 1 % of `RATE / PERIOD`.

### 10.2 Measured behaviour

`make perf` runs nine workloads (P1–P9) on the default configuration. Each runs against a behavioural memory controller with read latency, turnarounds, blackouts and a request queue of configurable depth, and compares MemScheduler's settings with its own baselines, plain round robin among them. Every result below comes from that model, not from real DRAM.

| Workload | Question | Result |
| --- | --- | --- |
| P1 | Are equal managers treated equally? | Jain index 1.000; 2.61 to 2.67 B/cycle each; downstream at 88.0 % of its rate |
| P2 | Does per-beat cost protect a short-burst manager from 256-beat DMA bursts? | The CPU-like manager's p99 read latency falls from 5 042 to 2 011 cycles, and its bandwidth rises from 0.08 to 0.13 B/cycle |
| P3 | Do shares follow weights 8 : 4 : 2 : 1? | Exactly (53.3, 26.7, 13.3, 6.7 %) with cut-through reads; the heaviest manager gets 47.7 % with the default 32-beat read buffer (see [§11.4](#114-the-memory-controller-behind-it)) |
| P4 | Can strict priority starve, and does a cap prevent it? | Priority alone: level-0 p99 read latency up to 92 000 cycles. With a 25 % cap on the high-priority manager: at most 4 541. |
| P5 | Are caps exact? | Long-run rate within 0.02 % of `RATE / PERIOD` at 5, 20 and 50 %; no window of any length above the regulation bound |
| P6 | Does the read buffer isolate a slow consumer? | Yes: the others keep 2.74 to 2.77 B/cycle. With cut-through reads, everyone drops to about 1.5 B/cycle. |
| P7 | Does write-data gating remove W head-of-line blocking? | `W_HOL_STALL` falls from 3.65 % of cycles to 0, and the others' median write latency from 515–520 to 466–481 cycles |
| P8 | Does an idle manager bank credit? | No: its surge on return is the same as under round robin, and does not grow with idle time |
| P9 | Does telemetry tell the truth? | Bandwidth within 0.6 % of the bench's measurement everywhere. Latency within 1 % except where few requests wait long at the window's edges. |

The main lesson concerns the memory controller. MemScheduler's policy decides only among requests that wait in MemScheduler. Behind a controller with a deep request queue, the backlog moves into that queue and is served in the controller's order:

- Weights 8 : 4 : 2 : 1 gave four equal shares behind a 16-entry queue, and exact shares behind a 2-entry one.
- Token buckets are not affected: a cap holds whatever the queue depth.

`make perf-report` writes every number, with plots, to `reports/perf/results.md`.

---

## 11. Integration guide

### 11.1 Before you start

MemScheduler belongs where several AXI4 managers share one memory port and the share matters. Typical cases are a CPU whose latency suffers behind a DMA engine, an accelerator that must get a fixed fraction of the bandwidth, or a stream that must never starve. Each of these is a hard requirement of version 1:

| Question | Version 1 |
| --- | --- |
| One clock and one reset for every port? | Required. Cross clock domains outside MemScheduler. |
| Same data width for every manager and the controller? | Required. Put width converters in front of the upstream ports that differ. |
| Does the controller accept IDs of `S_ID_WIDTH + ⌈log₂ N⌉` bits and return them unchanged? | Required. There is no ID remapping. |
| Has address decoding already chosen this memory port? | Required. MemScheduler forwards every request downstream. |
| AXI4 on every port, with no AXI5 or USER signals? | Required |
| Clock at or below 75 MHz on an ECP5, speed grade 8? | Met by every placement seed of the default configuration. Other technologies are not characterised in this release. |

### 11.2 Adding the RTL and connecting it

**Source files.** `rtl/filelist.f` lists every source in compile order, with paths relative to the file itself.

- Pass it with `-F` to Verilator, or to Yosys with the slang frontend. For other tools, read the order from it.
- Give the generated-code waivers in `rtl/lint_waivers.vlt` to Verilator alongside it.
- The register block in `rtl/csr/generated/` is committed, so no generator is needed to build the IP.

The design has been built with Verilator 5.055, and with Yosys and nextpnr for the Lattice ECP5. Other simulators and vendor flows are not verified in this release.

**Source revision.** Set `SOURCE_REV` to the revision you build from, for example the commit's short hash. Software reads it back from the `SOURCE_REV` register and can tell which build it is talking to.

**Instantiation.** Every upstream signal is one flat vector, with manager i in slice `[i×W +: W]`. In a concatenation, manager 0 therefore comes last. For four managers with 4-bit IDs:

```systemverilog
memscheduler #(
  .NUM_MANAGERS (4),
  .DATA_WIDTH   (128),
  .S_ID_WIDTH   (4),
  .SOURCE_REV   (32'h0)                    // the build's revision
) u_memscheduler (
  .aclk, .aresetn,
  .irq            (memscheduler_irq),
  // Upstream: manager 0 is the CPU, 1 the accelerator, 2 the DMA, 3 the stream.
  .s_axi_awid     ({stream_awid,    dma_awid,    acc_awid,    cpu_awid}),
  .s_axi_awaddr   ({stream_awaddr,  dma_awaddr,  acc_awaddr,  cpu_awaddr}),
  .s_axi_awvalid  ({stream_awvalid, dma_awvalid, acc_awvalid, cpu_awvalid}),
  .s_axi_awready  ({stream_awready, dma_awready, acc_awready, cpu_awready}),
  // ... every other upstream signal in the same order ...
  // Downstream: the memory controller, IDs of 4 + 2 = 6 bits.
  .m_axi_awid     (ddr_awid),
  // ... every other downstream signal ...
  // Control: the low 13 bits of an AXI4-Lite window decoded by the interconnect.
  .s_axil_awaddr  (ctrl_awaddr[12:0]),
  // ... every other control signal ...
);
```

Connecting each interface:

- **Downstream.** Connect `m_axi_*` to the controller directly or through a register slice. The upper bits of each `M_ID_WIDTH`-bit ID name the manager, and the controller must return them unchanged.
- **Control.** The interconnect decodes the 8 KiB window's base and passes the low 13 bits. The window must not overlap other peripherals.
- **Interrupt.** `irq` is low out of reset, and stays low until software enables an error in `IRQ_EN`.
- **Reset.** Hold `aresetn` low for at least two cycles, synchronised to `aclk`. Reset MemScheduler together with the managers and the controller.
- **Unused ports.** Tie the VALID inputs of a port with no manager behind it low and its READY inputs high. It then never issues, but its logic is still built: set `NUM_MANAGERS` to the ports you use.

### 11.3 Choosing the parameters

| Parameter | Choose | Why |
| --- | --- | --- |
| `NUM_MANAGERS` | One port per manager, or group of managers, that needs its own policy | Managers that may share one policy can share a port behind an ordinary interconnect. Every port adds queues, buffers, two regulators and its counters. |
| `DATA_WIDTH` | The controller's data width | MemScheduler converts no widths |
| `S_ID_WIDTH` | The widest manager's ID width | Narrower managers pad their IDs with zeros |
| `AR_QUEUE_DEPTH`, `AW_QUEUE_DEPTH` | The default, 4 | The queues hold requests a manager has issued but MemScheduler has not yet committed. `QUEUE_ACC` measures the delay they wait there. |
| `W_FIFO_DEPTH` | At least the longest write burst, in beats, of any manager with write-data gating on | With gating on, a write commits once its whole burst is buffered, so the shared W channel never waits for that manager. A longer burst commits when the FIFO is full, and can then hold the W channel while the manager sends the rest. |
| `R_BUF_DEPTH` | At least the longest read burst, and enough for the heaviest reader's share (§11.4); or 0 | The read buffer keeps a slow reader from stalling the others. 0 removes the buffers: smaller, with exact shares, but no read isolation. |
| `MAX_RD_OUTSTANDING`, `MAX_WR_OUTSTANDING` | Enough for each manager's bandwidth at the controller's latency, and no more than the controller can hold | A manager that needs B bytes per cycle at a latency of L cycles, with bursts of S bytes, needs B × L / S transactions outstanding (Little's law) |
| `TELEMETRY_EN` | 1, unless area is tight | It costs 6 589 LUT4, 2 900 FF and 4 block RAMs of the default configuration. Without it the counters read zero, and only the live status registers remain. |
| `COUNTER_WIDTH` | 48 | Software that measures intervals never sees a wrap. 32 bits wrap in seconds at full bandwidth. |

### 11.4 The memory controller behind it

**Where the backlog waits.** Priorities and weights decide only among requests that are waiting in MemScheduler. If the controller accepts many requests into a deep queue of its own, it serves them in its own order ([§10.2](#102-measured-behaviour)). If shares or priorities matter, do one of these:

- give the controller a shallow request queue, if it is configurable;
- limit how much each manager may have outstanding (`MGR_LIMIT`), so that the controller's queue never holds more than a few requests in all.

Token buckets do not depend on this, because a cap decides when a manager may issue at all.

**Read buffer and shares.** In buffered read mode, a read commits only when its manager's read buffer has space reserved for every beat of the burst. A manager whose share needs more data in flight than its buffer holds is held back, below its share.

- The space it needs is about its read beats per cycle, times the cycles from commit until its beats have left MemScheduler: the controller's read latency plus the burst.
- Telemetry shows a buffer that is too small: `RD_STALL_LIMIT` grows while the manager's `MGR_LIMIT` is not reached.
- The remedy is a larger `R_BUF_DEPTH`, or 0 if no manager needs read isolation.

**Compatibility.**

| Rule | If broken |
| --- | --- |
| The controller returns IDs unchanged, `M_ID_WIDTH` bits | Responses go to the wrong manager, or are dropped and flagged as `R_ID_INVALID` or `B_ID_INVALID` |
| The controller supports the bursts and exclusive accesses the managers use | MemScheduler forwards every burst type, size and exclusive access unchanged, and splits nothing |
| The controller accepts what the caps allow, or back-pressures | It must not drop a request it cannot hold |
| One clock, one reset | Undefined behaviour |
| `R_BUF_DEPTH` ≥ the longest read burst of a manager whose isolation matters | A longer burst streams through the buffer, and a slow reader can then stall every manager's reads for that burst |
| The control window overlaps nothing else | Register writes reach the wrong device |
| Every manager obeys AXI4 | Wrong WLASTs and stray responses are contained and flagged; other violations are undefined. A manager must not wait for WREADY before raising AWVALID, or write-data gating can hold it forever. |

### 11.5 Verifying it in your system

- **Protocol checking.** `verif/assertions/msch_axi_checker.sv` checks one AXI4 or AXI4-Lite port against the rules MemScheduler relies on. Bind one to each manager port and to the controller port in your system simulation. A violation it reports is one MemScheduler's behaviour is not defined for.
- **Smoke test.** Out of reset, every manager's traffic should complete with its own IDs and data. Once traffic stops, `STATUS.IDLE` should read 1 and `ERR_STATUS` 0.
- **Policy test.** Program the policy, keep every manager busy, and measure an interval. Shares should follow the weights, and capped managers should sit at their caps, as long as the backlog waits in MemScheduler.

---

## 12. Implementation results

Out-of-context synthesis for the Lattice **LFE5U-85F**, speed grade 8 (CABGA381), with Yosys (slang frontend) and nextpnr-ecp5. Fmax is the median over five placement seeds, with the range in brackets:

| Configuration | LUT4 | FF | Block RAM | Fmax (MHz) |
| --- | --- | --- | --- | --- |
| CFG-DEF: 4 managers, 128-bit data, telemetry | 23 157 (28 %) | 5 538 | 4 | 77.4 (75.4–80.5) |
| CFG-DEF without telemetry | 16 568 | 2 638 | 0 | 79.4 (75.6–81.8) |
| CFG-DEF with cut-through reads | 20 580 | 5 426 | 4 | 74.97 (69.4–77.7) |
| CFG-MIN: 2 managers, 32-bit data, no telemetry | 4 991 | 1 600 | 0 | 99.2 (97.6–100.8) |
| CFG-NPOT: 5 managers | 26 793 | 6 606 | — | 71.4 (67.2–75.7) |

- **LUT4** counts every logic cell nextpnr places: logic, a carry cell as two, and the cells distributed RAM uses. In CFG-DEF that is 13 571 logic, 5 350 carry and 4 236 RAM cells; the RAM cells implement 706 distributed RAM blocks of 16 × 4 bits, which hold the queues and buffers.
- **Telemetry** costs 6 589 LUT4, 2 900 FF and the 4 block RAMs. Cut-through reads save 2 577 LUT4.
- **The critical paths** of CFG-DEF run through the read selection, which decides every cycle from every manager's state. Routing is 75 to 78 % of their delay, so Fmax moves by a few MHz between placement runs.
- **CFG-MAX** does not fit this device: it needs about 123 000 LUT4 and 517 block RAMs.
- **Structural checks:** no configuration has a combinational path from a VALID input to its own READY output.
- **Generic netlist:** the flow also synthesises a technology-independent netlist.

Run `make synth` to reproduce the results; the summary is written to `build/syn/summary.md`. `make ppa-report` turns it into `reports/ppa/results.md`.

---

## 13. Repository layout

```
.
├── Makefile                  Single entry point for every flow (make help)
├── pyproject.toml            Tool configuration: ruff, pytest markers
├── regs/
│   └── memscheduler.rdl      Register map: the single source of truth (SystemRDL)
├── rtl/
│   ├── filelist.f            Every RTL source, in compile order
│   ├── lint_waivers.vlt      Verilator waivers for generated code
│   ├── pkg/                  Shared package
│   ├── common/               Generic building blocks (FIFO)
│   ├── core/                 Datapath, regulation, arbitration, response paths, telemetry
│   ├── csr/                  Register-block glue; generated/ holds the generated block
│   └── top/                  Top level: memscheduler
├── sw/
│   ├── c/                    Generated C header; examples/ holds the C worked example
│   └── python/
│       ├── memscheduler/     Generated register model, helper library and driver
│       └── examples/         The Python worked example
├── syn/
│   ├── ecp5/                 Lattice ECP5 synthesis script (Yosys + nextpnr)
│   ├── generic/              Technology-independent synthesis script
│   └── checks/               Structural check: no combinational VALID → READY paths
├── perf/                     Performance harness: memory-controller model, workloads
│   └── workloads/            P1–P9, one file each
├── verif/
│   ├── configs.py            Named parameter sets shared by tests, performance and synthesis
│   ├── assertions/           AXI4 and AXI4-Lite protocol checker (simulation and formal)
│   ├── formal/               SymbiYosys proofs and their harnesses
│   ├── regressions/          Pinned random seeds
│   ├── tb/                   cocotb testbench: agents, models, monitors, scoreboard,
│   │                         coverage, telemetry reference, HDL wrappers
│   └── tests/
│       ├── unit/             Block-level tests, testbench and software self-tests
│       └── top/              Top-level tests
├── tools/                    Environment set-up, register generation, synthesis, formal
│                             runner, performance runner, reports, dependency locking
└── requirements/             Python dependencies: direct (dev.in) and hash-locked (dev.txt)
```

Generated outputs go to two places, both ignored by Git:

- `build/`: simulation models, formal work directories, synthesis and performance results, test reports;
- `reports/`: coverage, performance and synthesis reports.

---

## 14. Getting started

### 14.1 Prerequisites

The flows run on Linux, or on Windows through WSL 2 with Ubuntu. Everything else is installed inside the project folder.

| Requirement | Notes |
| --- | --- |
| Linux x86-64 or WSL 2 (Ubuntu 24.04 or later) | The toolchain is the Linux x64 build |
| Python 3.12 with `venv` | `sudo apt install python3.12-venv` |
| `curl`, `sha256sum`, `tar`, `g++`, `make` | Standard system packages (`build-essential`) |
| About 3 GB of disk space | Toolchain, Python environment and build outputs |

### 14.2 Set-up

```bash
git clone https://github.com/Domini-Antithesis/MemScheduler.git
cd MemScheduler
make setup              # pinned toolchain + Python environment, inside the project
source tools/env.sh     # once per shell
make help               # list every target
```

`make setup` is idempotent and writes nothing outside the project folder:

1. It downloads the pinned [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build) release named in `tools/toolchain.lock`, checks its SHA-256 against the lock file, and unpacks it into `.cache/toolchain/`.
2. It creates `.venv/` and installs the Python packages from the hash-locked `requirements/dev.txt`, as pre-built wheels only.

`source tools/env.sh` changes nothing outside the current shell. It:

- puts the project's Python environment and toolchain first on `PATH`;
- keeps every cache inside `.cache/`;
- turns off update checks and telemetry in the tools.

### 14.3 Make targets

| Target | What it does |
| --- | --- |
| `make setup` | Build the contained environment (toolchain and `.venv`) |
| `make regs` | Regenerate the register block, C header and Python model from `regs/memscheduler.rdl` |
| `make regs-check` | Fail if any generated file is out of date |
| `make lint` | Verilator `-Wall` on every module over a range of parameter sets, then `ruff check` and `ruff format --check` |
| `make test-unit` | Unit tests of the Quick tier |
| `make test-top` | Top-level tests of the Quick tier: CFG-DEF, one random seed |
| `make check` | Quick tier: lint, then every unit and top-level Quick test |
| `make formal` | Every formal proof and cover task |
| `make test` | Full tier: lint, every formal proof, and every test on every configuration and seed |
| `make regress` | Sign-off tier: every proof including the deep ones, every test with 504 more random seed-runs, then coverage |
| `make synth` | ECP5 and generic synthesis of every named configuration and variant; summary in `build/syn/` |
| `make ppa-report` | Area and timing report of the stored synthesis results: `reports/ppa/results.md` |
| `make perf` | Performance workloads P1–P9, every variant and seed; results in `build/perf/` |
| `make perf-report` | Performance report with plots: `reports/perf/results.md` |
| `make coverage` | Line and toggle coverage of the RTL over the top-level tests: `reports/rtl-coverage.md` |
| `make coverage-report` | Functional coverage of the latest runs, per configuration: `reports/coverage.md` |
| `make ci` | Full tier, synthesis and the functional coverage report |
| `make waves TEST="..."` | Re-run the selected tests with VCD waveforms |
| `make clean` | Remove `build/` |

### 14.4 Running tests

```bash
make check                                   # Quick tier
make test                                    # Full tier
JOBS=1 make test-unit                        # one test process instead of eight
MSCH_SEED=12345 make test-top                # another regression seed
pytest -q verif/tests/top/test_routing.py    # one file
pytest -q -k NPOT verif/tests/top/test_routing.py   # one configuration
make waves TEST="verif/tests/top/test_smoke.py -k CFG-DEF"
```

Tests run in parallel through pytest-xdist (`JOBS`, default 8).

- Each simulation model is built once per configuration and cached in `build/sim/`.
- A test's node ID names its configuration and any seed of its own.
- Each session writes `build/reports/run-manifest.json`, so any failure can be rerun exactly.

| Variable | Effect |
| --- | --- |
| `JOBS` | Number of parallel test processes (make) |
| `MSCH_SEED` | Regression seed; a fixed default otherwise |
| `MSCH_RND_TRANSACTIONS` | Transactions per seed in the constrained-random tests (default 20 000) |
| `MSCH_COVERAGE=1` | Build separate models with Verilator line and toggle coverage (used by `make coverage`) |
| `WAVES=1` | Build separate models with VCD tracing (used by `make waves`) |

---

## 15. Verification

### 15.1 Approach

Verification combines simulation against independent models with formal proofs of each block's invariants:

- **Testbench**: cocotb 2.1 on Verilator, driven from pytest. A SystemVerilog wrapper gives each manager's slice of the flat ports a name.
- **Independent reference models** in Python, written from the specification rather than the RTL: the arbitration policy, the regulator, and the telemetry reference (`tb_telemetry_ref`, which counts every event in the cycle it happens, with 64-bit totals).
- **Protocol checkers** (`msch_axi_checker`) on every AXI4 and AXI4-Lite port in every test. The same checker serves as assumptions and assertions in the formal proofs.
- **Fan-in scoreboard**: every transaction is checked for address mapping, ID prefix, W ownership, response routing and per-ID order.
- **Configurable traffic models**:
  - upstream managers with READY patterns and early or late write data;
  - a downstream memory model with latency, jitter, back-pressure, outstanding limits, reordering, read interleaving, AWREADY after WVALID, error responses and exclusive access.
- **Self-tests of the infrastructure**: the checker, the scoreboard, the traffic models and the performance controller model each have their own tests, including deliberately broken traffic that must be caught.
- **Mutation checks**: planted faults in the RTL must be caught by the tests and proofs, which shows that they can see what they claim to see.

### 15.2 Test catalogue

| ID | Scope |
| --- | --- |
| T-U-1 | `msch_fifo` against a Python deque, cycle by cycle |
| T-U-2 | `msch_arbiter` against the reference model, cycle by cycle: grants, passes and virtual times, 10⁶ decisions per cost unit |
| T-U-3 | `msch_regulator` against the reference model: outstanding counts, B slots, read credits, token bucket, stall cause |
| T-U-4 | `msch_wmux`: burst lock, generated WLAST, mismatch flag, no bubble, write-order FIFO bounds |
| T-U-5 | `msch_rresp` and `msch_bresp`: routing, buffering, unexpected responses, cut-through mode |
| T-POL-1 | Property tests of the arbitration policy on the reference model, including the fairness bound |
| T-CHK-1 | Self-test of the protocol checker: legal traffic never flags, and every rule fires on its violation |
| T-SB-1 | Self-test of the scoreboard: each check is broken in turn and must report it |
| T-UM-1, T-DM-1, T-DM-2 | Self-tests of the upstream and downstream traffic models |
| T-PS-1 | Self-test of the performance controller model: rate, latency, queue depth, blackouts and turnarounds |
| T-SW-1 | The helper library against worked cases and its documented guarantees |
| T-SW-2 | The driver and both worked examples on a register image. The C example is compiled with warnings as errors and must leave the same register image as the Python driver. |
| T-SW-3 | The driver over the control port of the running design, on the worked example. Its interval measurement must equal the bench's own count of every event, and each cap must keep the regulation bound. |
| T-CFG-1 | Every named configuration elaborates lint-clean, and every illegal parameter is rejected with its name |
| T-SMK-1 | Out of reset with no software: every manager writes, reads back and matches |
| T-RT-1 … 4 | Routing: concurrent traffic, shared IDs, response reordering and interleaving, error and EXOKAY responses |
| T-W-1 … 7 | Write path: data before, with and after the address; concurrent writers; AWREADY held until WVALID; wrong upstream WLASTs; a manager that withholds write data, with gating on and off |
| T-ARB-1 … 4 | Arbitration under traffic, checked against the reference model every cycle: priority, shares, cost units, configuration changes |
| T-REG-1, T-REG-2 | Outstanding caps and token buckets under saturation, including the regulation bound |
| T-ISO-1 … 3 | Isolation: a manager that holds BREADY or RREADY low does not stall the others; read bursts longer than the read buffer are flow-controlled correctly |
| T-CTL-1 … 4 | Register reset values and access types, unmapped addresses and discovery values; draining one manager and quiescing all; random live reconfiguration under traffic; QoS override |
| T-ERR-1 … 4 | Invalid prefixes and unexpected responses are dropped and reported; the interrupt follows its enables; `ERR_INFO` keeps the first error; error responses pass through |
| T-TEL-1, T-TEL-2 | Telemetry: every counter equals the independent reference count exactly, across random snapshots, clears and commands during a sweep |
| T-RST-1, T-RST-2 | Reset while idle, and reset of the whole system at random points during heavy traffic |
| T-PERF-LAT, T-PERF-TP | The latency and throughput guarantees of [§10.1](#101-cycle-level-guarantees) |
| T-RND-1, T-RND-2 | Constrained-random traffic, configuration and downstream behaviour over many seeds, with injected protocol faults |
| T-REP-1 | Reproducibility: the same seed gives the same result, cycle for cycle |

### 15.3 Test tiers

| Tier | Command | Content |
| --- | --- | --- |
| Quick | `make check` | Lint, then each test on its main configuration with one seed: 183 tests |
| Full | `make test` | Lint, every formal proof, and every test on every configuration it applies to (CFG-DEF, CFG-MIN, CFG-NPOT, CFG-MAX) and seed: 469 tests |
| Sign-off | `make regress` | Everything in the Full tier, the deep formal tasks, 504 more random seed-runs (973 tests in all), then line, toggle and functional coverage |

### 15.4 Formal verification

The proofs use SymbiYosys with the yosys-slang frontend and Bitwuzla. Every proof also has cover tasks that show its properties are not vacuous. There are 33 tasks in the Full tier, and 35 with the deep ones.

| Proof | Design | Method | Properties |
| --- | --- | --- | --- |
| F-FIFO | `msch_fifo` at depths 1, 3 and 4 | k-induction | Ordering, occupancy, full and empty, no loss or duplication |
| F-ARB | `msch_arbiter` for N = 4 and N = 3 | k-induction | The grant equals a literal statement of the selection rule; the state update; the pass-window invariant behind the fairness bound |
| F-REG | `msch_regulator` (buffered reads, cut-through reads, writes) and `msch_wdata_buf` | k-induction | Outstanding counts and caps, read credits, B slots, the token-bucket bound over windows of any length, stall-cause consistency |
| F-WMUX | `msch_wmux` for 3 and 2 managers | k-induction | Burst ordering, no interleaving, WLAST generation, mismatch detection |
| F-RSP | `msch_rresp` (buffered and cut-through) and `msch_bresp`, with and without regulators | k-induction | Routing by prefix, ID restoration, discard and reporting of invalid and unexpected responses, isolation |
| F-TOP | The whole `memscheduler`: 2 managers, 32-bit data, 1-bit IDs, depth 2, both read modes | Bounded, depth 14; depth 16 in the deep tasks | Every port obeys AXI4 whenever its environment does, and no reachable state stops all progress |

### 15.5 Coverage

- **Functional coverage.** Bins seen on the ports are counted from the port monitors. Bins that need internal state come from sticky bits in a SystemVerilog coverage module: queue levels, outstanding counts, stall causes, cost unit × level mixes, token-bucket levels, error types, telemetry commands and drain. `make coverage-report` merges them per configuration.
- **Code coverage.** `make coverage` builds instrumented models and reports line coverage of the hand-written RTL, with every unreached line listed, and toggle coverage per module.

### 15.6 Reproducibility

- Every random choice is derived from the regression seed, or from a test's own seed where it has one.
- The run manifest records the commit and whether the tree was dirty, the arguments, the seed, the tool versions and every test's outcome.
- T-REP-1 checks that the same seed gives the same simulation.
- A random seed that ever fails is pinned in `verif/regressions/seeds.toml`, and from then on runs in every Full tier.

---

## 16. Engineering practices

- **RTL style.** Synthesizable SystemVerilog in a portable subset that builds with Verilator, Yosys (slang frontend) and commercial tools. There is one clock and a synchronous active-low reset. Each module has a header stating its purpose and the requirements it serves.
- **Lint.** Verilator `-Wall -Wpedantic` is clean on every module across the parameter extremes. Each waiver is narrow, sits next to the code it covers, and states its reason.
- **Structural checks.** A Yosys pass proves that no port has a combinational path from its VALID to its own READY, in every configuration.
- **Timing reworks proved equivalent.** The reworks of the arbiter, the ingress head register, the token bucket and the register readback for clock speed were each proved equivalent to the previous version, with a miter, before they replaced it.
- **Generated code.** Register files are never edited by hand. `make regs-check`, which `make lint` runs, fails if they drift from the SystemRDL source.
- **Python.** ruff for lint and formatting, with a 100-character line limit, targeting Python 3.12.
- **Requirements traceability.** RTL headers and tests cite the functional (`FR-`) and non-functional (`NFR-`) requirement IDs they implement or provide evidence for. pytest marks carry the same IDs.

---

## 17. Dependencies and third-party tools

### 17.1 Supply-chain policy

- **Toolchain.** A single pinned [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build) release, downloaded from its official GitHub release and verified against the SHA-256 in `tools/toolchain.lock`. An upgrade is a deliberate change to that file, followed by a full regression.
- **Python packages.** The direct dependencies, each with its reason, are in `requirements/dev.in`.
  - `requirements/dev.txt` locks every package, including transitive ones, to an exact version and SHA-256 hash.
  - Installation uses `pip install --require-hashes --only-binary :all: --no-deps`: no source builds, and nothing unlocked.
- **Locking.** `tools/lock_requirements.py` regenerates the lock file. It skips releases younger than 14 days, so a newly published compromised version is not picked up.
- **Containment.** Everything lives in `.cache/` and `.venv/` inside the project. The tools' telemetry and update checks are turned off.

### 17.2 Tools and libraries

None of these are distributed with this repository. They are fetched by `make setup` under their own licences.

| Component | Version | Use | Licence |
| --- | --- | --- | --- |
| OSS CAD Suite | 2026-11-24 | Toolchain bundle | Per component |
| Verilator | 5.055 | Lint and simulation | LGPL-3.0 or Artistic-2.0 |
| Yosys | 0.71+101 | Synthesis and formal front end | ISC |
| yosys-slang | bundled | SystemVerilog frontend for Yosys | ISC |
| SymbiYosys (SBY) | bundled | Formal verification driver | ISC |
| Bitwuzla | bundled | SMT solver | MIT |
| nextpnr-ecp5, Project Trellis | bundled | ECP5 place and route, device database | ISC |
| cocotb | 2.1.0 | Python testbench framework | BSD-3-Clause |
| cocotbext-axi | 0.1.28 | AXI manager and memory models (checker self-test, model cross-checks) | MIT |
| cocotb-bus | 0.3.0 | Dependency of cocotbext-axi | BSD-3-Clause |
| pytest | 9.2.0 | Test runner | MIT |
| pytest-xdist | 3.8.0 | Parallel test execution | MIT |
| ruff | 0.17.6 | Python lint and formatting | MIT |
| matplotlib | 3.11.2 | Plots of the performance report | Matplotlib licence (PSF-based) |
| systemrdl-compiler | 1.33.0 | SystemRDL compiler | MIT |
| PeakRDL-regblock | 1.3.1 | Register-block generator | LGPL-3.0 |
| PeakRDL-cheader | 1.2.0 | C header generator | LGPL-3.0 |

Further transitive Python packages are listed, with versions and hashes, in `requirements/dev.txt`. `scapy` is installed only as a declared dependency of cocotbext-axi and is never imported.

---

## 18. Known limitations

- **Clock speed.** The default configuration meets 75 MHz on an ECP5, speed grade 8, below the original 125 MHz goal. The limit is the single-cycle selection, which decides every cycle from every manager's state. Reaching 125 MHz needs a registered pre-selection, at the cost of a cycle of latency. Other technologies are not characterised.
- **Policy acts only on its own backlog.** Behind a memory controller with a deep request queue, weights and priorities have little effect; token buckets still hold ([§11.4](#114-the-memory-controller-behind-it)).
- **Read isolation and burst length.** Read-data isolation holds only for bursts of at most `R_BUF_DEPTH` beats; longer bursts are flow-controlled through the buffer. `R_BUF_DEPTH = 0` gives no read isolation. An undersized read buffer also holds a heavy reader below its share.
- **Write-data gating off.** With gating off, a manager that withholds write data after its AW stalls the shared W channel. This is a documented trade-off, measured by `W_HOL_STALL`.
- **No ID remapping.** The downstream ID is wider than the upstream ID by ⌈log2 N⌉ bits, and the downstream must support that width.
- **One downstream target, one clock.** There is no address decode, clock-domain crossing or width conversion.
- **Disabled managers are back-pressured.** They are not answered with error responses.
- **Software-configured priority.** Incoming AxQOS does not drive priority; it is forwarded or overridden.
- **Latency bounds depend on the downstream.** Latency guarantees hold only relative to the memory controller's own behaviour.
- **No percentiles in hardware.** Telemetry gives exact means and stall breakdowns, not distributions. A telemetry read can wait for up to one counter sweep after a command.
- **Largest configuration.** CFG-MAX does not fit the LFE5U-85F.
- **Verified in simulation and formal only.** The design has not yet run on an FPGA board.

---

## 19. Copyright

Copyright © 2026 The MemScheduler authors. All rights reserved.

No licence is granted. The source code is published for reference. You may not use, copy, modify or distribute it without prior written permission from the copyright holder.
