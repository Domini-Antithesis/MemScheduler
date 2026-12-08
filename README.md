# MemScheduler

**A configurable AXI4 memory traffic scheduler and regulator for FPGAs and SoCs.**

MemScheduler is a synthesizable SystemVerilog IP block that sits between several AXI4 bus managers (CPUs, accelerators, DMA engines, streaming peripherals) and a single AXI4 memory port. It decides the **order** and the **rate** at which their requests reach the memory controller, returns every response to the manager that asked for it, and records in hardware why each manager waited.

It is a correct N:1 AXI4 fan-in out of reset, with no software needed. Through an AXI4-Lite register interface it adds four priority levels, weighted fair sharing charged by requests, beats or bytes, outstanding-transaction caps, token-bucket bandwidth caps, write-data gating, isolation of the shared response channels, and telemetry counters with exact snapshot semantics.

The design comes with a complete verification environment: cocotb testbenches on Verilator, independent reference models, protocol checkers, a fan-in scoreboard, constrained-random regression, functional and code coverage, and formal proofs with SymbiYosys. It also has a fully open-source synthesis flow for Lattice ECP5.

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
10. [Performance characteristics](#10-performance-characteristics)
11. [Integration guide](#11-integration-guide)
12. [Repository layout](#12-repository-layout)
13. [Getting started](#13-getting-started)
14. [Verification](#14-verification)
15. [Implementation results](#15-implementation-results)
16. [Engineering practices](#16-engineering-practices)
17. [Dependencies and third-party tools](#17-dependencies-and-third-party-tools)
18. [Known limitations](#18-known-limitations)
19. [Roadmap](#19-roadmap)
20. [Copyright](#20-copyright)

---

## 1. Why MemScheduler

In most FPGA and SoC designs several managers share one memory port, and each wants something different. A CPU wants low latency for small cache-line requests. Accelerators and DMA engines want long bursts and as much bandwidth as they can get. A video or network stream wants a steady rate.

A conventional round-robin AXI interconnect is correct and cheap, but it leaves the system designer with four problems:

| Problem | Consequence | What MemScheduler does |
| --- | --- | --- |
| **Round robin counts requests, not bytes** | A manager issuing 256-beat bursts receives many times the bandwidth of one issuing 4-beat bursts, though both "get a turn" equally often | Weighted fair sharing in virtual time, charged per request, per beat or per byte |
| **No caps** | One aggressive manager can fill the memory controller's queues and raise everyone's latency | Per-manager outstanding caps and token-bucket bandwidth caps |
| **Shared return channels** | One manager that is slow to accept read data or write responses stalls those channels for everyone | Buffered write responses, reserved read-data buffers and write-data gating |
| **No visibility** | When a client misses a deadline, nothing records whether it was starved, throttled by its own limits or waiting on memory | Per-manager request, byte, occupancy, queueing and stall-cause counters |

MemScheduler works at the **transaction level**. It does not issue DRAM commands (ACT, PRE, refresh) and does not replace a memory controller. It sits in front of one and decides which AXI4 transaction goes next.

---

## 2. Features

### Datapath and protocol

- **N:1 AXI4 fan-in**: 2 to 16 upstream AXI4 subordinate ports and one downstream AXI4 manager port, on one clock.
- **Full AXI4**: FIXED, INCR and WRAP bursts of 1 to 256 beats, narrow transfers, and exclusive access. AxCACHE, AxPROT and AxQOS are forwarded.
- **ID extension by prefix**: the downstream ID is `{manager index, upstream ID}`, so responses are routed without lookup tables and per-ID ordering is preserved.
- **Write path**: write data is accepted before, with or after its address. It is forwarded in downstream AW commit order, one whole burst at a time, never interleaved. WVALID never waits for AWREADY.
- **WLAST regeneration**: the downstream WLAST comes from the committed AWLEN. An upstream WLAST that disagrees is reported and cannot corrupt the downstream protocol.
- **Read path**: either buffered, with per-manager read-data buffers whose space is reserved at commit, or cut-through when `R_BUF_DEPTH = 0`.

### Scheduling policy

- **Independent read and write arbiters**, each with its own state.
- **Four strict priority levels** per manager.
- **Virtual-time weighted fair sharing** within a level. Each manager has an 8-bit stride, so its share is proportional to 1/stride. Ties are broken round-robin. A catch-up clamp stops a manager that was idle from banking credit.
- **Selectable cost unit** per direction: request, beat or byte.
- **Work-conserving**: if any request is eligible and the issue stage can accept it, a request commits in that cycle.
- **Single-cycle decision**, committed directly into an issue register. All accounting happens on that edge.

### Regulation and isolation

- **Outstanding caps** per manager and direction, from 0 (blocked) up to the hardware maximum.
- **Token-bucket bandwidth caps** per manager and direction: rate, capacity and a shared refill period.
- **Admission enable with drain**, per manager and global. New requests are back-pressured while accepted work completes, and an idle status bit reports when draining has finished.
- **Write-data gating**: a write address becomes eligible only when its data is already buffered, so a manager that withholds write data cannot stall the shared W channel.
- **Response-path isolation**: buffered write responses, plus read-data space reserved at commit. Downstream RREADY and BREADY never depend on one manager's behaviour.
- **QoS override**: a per-manager programmable AxQOS value.

### Control, observability and software

- **AXI4-Lite control port**. The register block is generated from a single SystemRDL source.
- **Discovery registers**: identifier, version, source revision and every hardware parameter software needs.
- **Telemetry**: per manager and direction, committed requests and bytes, occupancy and queue accumulators (for exact mean latencies by Little's law), four or five stall-cause counters and the longest head wait. Global cycle and write head-of-line stall counters. Snapshot and clear commands give gapless, consistent measurement intervals.
- **Error detection**: invalid response ID prefixes, unexpected responses and WLAST mismatches. Errors set sticky write-1-to-clear flags, record first-error details and can raise a level interrupt.
- **Software support**: a generated C header, a generated Python register model, and a Python helper library that turns weights and bandwidth caps into register values.

### Engineering

- **Parameter checking at elaboration**: an illegal parameter value stops elaboration with a message that names it.
- **Out-of-reset defaults that work**: equal shares, beat cost, one priority level, every manager enabled, gating on, no bandwidth caps, caps at their maxima.
- **Portable, synthesizable SystemVerilog**, lint-clean under Verilator `-Wall`.
- **Fully open-source flows** for simulation, formal verification and FPGA synthesis, with a pinned, checksum-verified toolchain.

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
  tel["Telemetry"]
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
  tel -. counters .-> csr
```

### 3.3 Design principles

1. **Correctness before policy.** The datapath is a correct AXI4 fan-in in every configuration. The policy only decides which eligible request goes next, so it can never create an illegal sequence.
2. **Regulation is separate from arbitration.** Regulators decide whether a manager *may* issue: caps, data availability, buffer space. The arbiter decides who goes *first* among those that may. Each can be reasoned about, verified and extended on its own.
3. **The decision is the commit.** A request is chosen by loading it into the issue register, and AXI forbids withdrawing a VALID. Every counter moves on that one edge, so a decision and its accounting can never disagree.
4. **Shared channels never depend on one manager.** Downstream R and B never wait for an upstream READY. With gating on, downstream W waits only for data that is already buffered.
5. **Measure exactly what is cheap to measure.** Event counters and occupancy accumulators give exact means. Distributions and percentiles are left to the testbench.

### 3.4 Transaction flow

**Read.** The manager's AR handshake places the request in its AR queue, with its cost and pass increment precomputed. When the request reaches the head of the queue and its regulator reports it eligible, the read arbiter may select it. The request commits into the AR issue register: its pass, token bucket, outstanding count and read-buffer credits are charged. The downstream ARID carries the manager prefix. Returning R beats are steered by that prefix into the manager's read buffer, with RREADY held high, and are delivered upstream with the original ID restored.

**Write.** W beats may arrive before their AW. The write arbiter selects among eligible AW heads; with gating on, eligibility also requires the burst's data to be buffered. On commit, the owner and beat count are pushed into the write-order FIFO in the same cycle. The W mux then forwards exactly that burst's beats downstream, regenerates WLAST from the beat count, and moves on to the next owner with no idle cycle between bursts. The downstream B response is routed by its ID prefix into the manager's B buffer.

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
| `msch_csr` | `rtl/csr/msch_csr.sv` | Glue between the generated register block and the core: discovery values, absent-manager windows, error capture, interrupt |
| `msch_regs`, `msch_regs_pkg` | `rtl/csr/generated/` | AXI4-Lite register block generated from `regs/memscheduler.rdl` |
| `msch_core` | `rtl/core/msch_core.sv` | Connects every datapath and control block |
| `msch_ingress` | `rtl/core/msch_ingress.sv` | Per-manager AR/AW queues with admission control and descriptor preparation |
| `msch_wdata_buf` | `rtl/core/msch_wdata_buf.sv` | Per-manager write-data FIFO with the counters write-data gating needs |
| `msch_regulator` | `rtl/core/msch_regulator.sv` | Outstanding count, token bucket, response space, eligibility and stall cause |
| `msch_pass_inc` | `rtl/core/msch_pass_inc.sv` | Pass increment (cost × stride) of a head request |
| `msch_arbiter` | `rtl/core/msch_arbiter.sv` | Priority and virtual-time selection, with the state update |
| `msch_issue` | `rtl/core/msch_issue.sv` | Issue register: ID prefix, QoS override, downstream AxVALID |
| `msch_wmux` | `rtl/core/msch_wmux.sv` | Write-order FIFO, burst lock, WLAST generation and mismatch detection |
| `msch_rresp` | `rtl/core/msch_rresp.sv` | Read-response routing, buffered or cut-through, with error detection |
| `msch_bresp` | `rtl/core/msch_bresp.sv` | Write-response routing and buffering, with error detection |
| `msch_telemetry` | `rtl/core/msch_telemetry.sv` | Live counters, snapshot and clear |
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

The `s_`/`m_` prefixes give the role MemScheduler plays on that interface. They also match the naming convention vendor tools use to infer AXI interfaces.

### 4.1 Upstream ports (packed per manager)

Each upstream signal is one flat vector holding all N managers. Manager *i* occupies slice `[(i+1)·W−1 : i·W]`, where W is the signal's width per manager. Flat vectors behave the same in every simulator, synthesis tool and IP packager.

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

The downstream port has the same channels and widths with the directions reversed. Its IDs (`m_axi_awid`, `m_axi_bid`, `m_axi_arid`, `m_axi_rid`) are `M_ID_WIDTH = S_ID_WIDTH + ⌈log2 NUM_MANAGERS⌉` bits wide, at most 12 bits.

### 4.3 Control port

`s_axil_awaddr` (13), `awprot` (3), `awvalid`, `awready`, `wdata` (32), `wstrb` (4), `wvalid`, `wready`, `bresp` (2), `bvalid`, `bready`, `araddr` (13), `arprot` (3), `arvalid`, `arready`, `rdata` (32), `rresp` (2), `rvalid`, `rready`.

The port decodes an 8 KiB window. The integrator's address decoder handles the upper address bits.

### 4.4 Clock, reset and interrupt

| Port | Direction | Meaning |
| --- | --- | --- |
| `aclk` | in | The single clock for every interface. There are no internal clock gates or generated clocks. |
| `aresetn` | in | Active-low reset, sampled synchronously; hold it low for at least 2 cycles. |
| `irq` | out | Level interrupt, active high, registered. |

While reset is applied, every VALID output and `irq` are low from the first edge at which reset is sampled, and every READY output is low. Reset MemScheduler together with every manager and the downstream subordinate: a reset during traffic aborts the whole system, and no transaction survives it. Synchronise an asynchronous system reset outside MemScheduler.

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
| Read interleaving and reordering | Accepted downstream across IDs and passed through per manager |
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

**Elaboration checks:** any value outside its legal set stops elaboration with an `$error` that names the parameter. This covers depths that must be powers of two and data widths that are not.

### Named configurations

The verification and synthesis flows use four named parameter sets, defined in `verif/configs.py`:

| Configuration | Purpose | Settings (differences from the defaults) |
| --- | --- | --- |
| **CFG-DEF** | The default configuration | None |
| **CFG-MIN** | Smallest legal design | N = 2, 32-bit data, 1-bit IDs, depth-2 queues and FIFO, cut-through reads, 1 outstanding each way, no telemetry |
| **CFG-NPOT** | A manager count that is not a power of two (so an invalid ID prefix exists) | N = 5, 3-bit IDs, 8-beat read buffers, 4-beat W FIFOs |
| **CFG-MAX** | The largest values | N = 16, 64-bit addresses, 512-bit data, 8-bit IDs, depth-16 queues, 256-beat FIFOs and buffers, 32 outstanding, 64-bit counters |

---

## 6. Register map

All registers are 32 bits and word-aligned, and WSTRB byte lanes are honoured. Unmapped addresses read zero, ignore writes and respond OKAY. The address map is the same in every configuration: the windows of managers that do not exist read zero and ignore writes.

The single source of truth is [`regs/memscheduler.rdl`](regs/memscheduler.rdl) (SystemRDL). `make regs` generates the RTL register block, the C header and the Python register model from it, and `make regs-check` fails if any generated file is out of date.

**Access types:** RO read-only · RW read-write · W1C write 1 to clear · WP write pulse (self-clearing, reads 0).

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
| `0x004` | `VERSION` | RO | `MAJOR` [31:24], `MINOR` [23:16], `PATCH` [15:0]. The current release reports 0.4.0. |
| `0x008` | `HW_CFG0` | RO | `NUM_MANAGERS` [4:0], `S_ID_WIDTH` [11:8], `DATA_BYTES_LOG2` [14:12], `ADDR_WIDTH` [23:16], `TELEMETRY` [24], `COUNTER_WIDTH` [31:25] (0 without telemetry) |
| `0x00C` | `HW_CFG1` | RO | log2 of `AR_QUEUE_DEPTH` [3:0], `AW_QUEUE_DEPTH` [7:4], `W_FIFO_DEPTH` [11:8] and `R_BUF_DEPTH` [15:12] (0 means cut-through); `MAX_RD_OUTSTANDING` [23:16]; `MAX_WR_OUTSTANDING` [31:24] |
| `0x010` | `SOURCE_REV` | RO | The `SOURCE_REV` parameter |
| `0x020` | `CTRL` | RW | `ENABLE` [0] (reset 1): global admission enable. `RD_COST` [5:4] and `WR_COST` [7:6] (reset 1): cost unit, where 0 = request, 1 = beat, 2 = byte, 3 = beat. |
| `0x024` | `STATUS` | RO | `IDLE` [0]: every queue, FIFO and buffer is empty and nothing is outstanding. `IRQ` [1]: the current value of `irq`. |
| `0x028` | `CMD` | WP | `SNAPSHOT` [0]: copy every live counter into its snapshot register. `CLEAR` [1]: zero every live counter. Written together, the snapshot takes the values before the clear. |
| `0x02C` | `REG_PERIOD` | RW | `PERIOD` [15:0] (reset 1000): cycles between token-bucket refills, shared by every bucket. 0 behaves as 1. |
| `0x030` | `ERR_STATUS` | W1C | Sticky error flags: `R_ID_INVALID` [0], `R_UNEXPECTED` [1], `B_ID_INVALID` [2], `B_UNEXPECTED` [3], `WLAST_MISMATCH` [4] |
| `0x034` | `ERR_INFO` | RO | The first error seen while `ERR_STATUS` was zero: `ERR_TYPE` [2:0] (bit index in `ERR_STATUS`), `MGR` [11:8], `DN_ID` [27:16], `VALID` [31] |
| `0x038` | `IRQ_EN` | RW | Interrupt enables, bit for bit with `ERR_STATUS` (reset 0) |
| `0x040` / `0x044` | `CYCLES_LO` / `_HI` | RO | Snapshot of the global cycle counter |
| `0x048` / `0x04C` | `W_HOL_STALL_LO` / `_HI` | RO | Snapshot of the write head-of-line stall counter |

### 6.3 Manager window (base `0x100 + i × 0x100`)

| Offset | Register | Access | Fields and meaning |
| --- | --- | --- | --- |
| `0x00` | `MGR_CTRL` | RW | `ENABLE` [0] (reset 1): admission enable. `PRIO` [5:4] (reset 0): priority level, 3 highest. `RD_TB_EN` [8], `WR_TB_EN` [9] (reset 0): token-bucket enables; a bucket starts full. `WGATE_EN` [12] (reset 1): write-data gating. `QOS_OVR_EN` [16], `QOS_OVR_VALUE` [23:20]: AxQOS override. |
| `0x04` | `MGR_STRIDE` | RW | `STRIDE` [7:0] (reset 16). The share within a level is proportional to 1/stride. 0 behaves as 1. |
| `0x08` | `MGR_LIMIT` | RW | `RD_LIMIT` [7:0], `WR_LIMIT` [15:8] (reset 255): outstanding caps. Values above the hardware maximum behave as the maximum; 0 blocks issue. |
| `0x10` / `0x14` | `RD_TB_RATE` / `RD_TB_CAP` | RW | Read bucket: `RATE` [15:0] bytes per refill period; `CAP` [23:0] bytes |
| `0x18` / `0x1C` | `WR_TB_RATE` / `WR_TB_CAP` | RW | Write bucket, encoded as the read bucket |
| `0x20` | `MGR_STATUS0` | RO | Live levels: `AR_LEVEL` [4:0], `AW_LEVEL` [12:8], `W_LEVEL` [24:16] (beats) |
| `0x24` | `MGR_STATUS1` | RO | `RD_OUTSTANDING` [7:0], `WR_OUTSTANDING` [15:8], `IDLE` [31] (nothing queued, buffered or outstanding) |
| `0x28` / `0x2C` | `RD_TB_LEVEL` / `WR_TB_LEVEL` | RO | Live token-bucket level in bytes, signed and sign-extended |
| `0x40` – `0x80` | Read telemetry block | RO | See [Telemetry](#8-telemetry) |
| `0xA0` – `0xE8` | Write telemetry block | RO | See [Telemetry](#8-telemetry) |

Configuration writes take effect at the next arbitration decision and never alter committed or in-flight transactions. Every field value is either legal by construction or documented as an alias, so no configuration can produce an illegal AXI sequence.

---

## 7. Programming guide

Every step below is optional. Out of reset MemScheduler forwards traffic with fair arbitration: equal strides, beat cost, one priority level, every manager enabled, write-data gating on, no bandwidth caps, and outstanding caps at their hardware maxima.

**Discover.** Read `ID` (expect `0x4D534348`), `VERSION`, `HW_CFG0` and `HW_CFG1`. Stop if `ID` is wrong or the major version is not supported.

**Weighted shares.** For weights *wᵢ*, set `STRIDEᵢ = max(1, round(255 × w_min / wᵢ))`, rounding halves up. The new strides apply from the next decision. Choose the cost unit in `CTRL`: per request, per beat (the default) or per byte.

**Priority.** Write `MGR_CTRL.PRIO`. If lower levels must not starve, also give each higher-level manager a token-bucket cap.

**Outstanding caps.** Write `MGR_LIMIT.RD_LIMIT` and `WR_LIMIT`. Lowering a cap below the current outstanding count cancels nothing: new commits wait until the count falls.

**Bandwidth cap of B bytes/s at clock f.** The cap per cycle is r = B / f.

1. Choose `REG_PERIOD` (shared by every bucket) as the smallest period with r × `REG_PERIOD` ≥ 50 for the smallest cap in use. Then set `RATE = round(r × REG_PERIOD)` for each cap. This keeps the rounding error of every cap within 1 %.
2. Set `CAP` to at least `RATE` plus the largest burst in bytes. Larger values allow longer bursts above the rate.
3. Write `RATE` and `CAP`, then set `RD_TB_EN` or `WR_TB_EN`.

**Measure an interval.** Write `CMD = 0x3` (snapshot and clear) to start. After the interval, write `CMD = 0x3` again: the snapshot registers now hold exactly that interval's counts.

**Drain a manager.** Clear `MGR_CTRL.ENABLE` and poll `MGR_STATUS1.IDLE`. New requests are back-pressured while queued and outstanding work completes. Write data for already-accepted addresses is still taken. If the manager has already sent data ahead of its next AW, that one AW is still accepted, so its data can drain. Set `ENABLE` again to resume.

**Quiesce everything.** Clear `CTRL.ENABLE` and poll `STATUS.IDLE`. Configuration changes do not need quiescing; this is for system-level needs such as power-down.

**Handle an error.** Read `ERR_INFO` (the first error) and `ERR_STATUS` (every error seen), then write the same bits back to `ERR_STATUS` to clear them. MemScheduler has already contained the fault; the error tells you that a connected component broke the protocol.

### 7.1 Python helpers

`sw/python/memscheduler/` contains the generated register model (`regs`) and a helper library (`helpers`). The helpers use exact rational arithmetic, so results do not depend on floating-point rounding.

```python
from memscheduler import helpers, regs

# Weighted shares 4 : 2 : 1 : 1 -> MGR_STRIDE.STRIDE per manager
strides = helpers.strides([4, 2, 1, 1])            # [64, 128, 255, 255]

# Bandwidth caps of 400 MB/s and 100 MB/s at 200 MHz, 256-byte bursts
plan = helpers.buckets([400e6, 100e6], clock_hz=200e6, max_burst_bytes=256)
plan.reg_period                                    # REG_PERIOD.PERIOD
plan.buckets[0].rate, plan.buckets[0].cap          # *_TB_RATE.RATE, *_TB_CAP.CAP
plan.bandwidth(0, 200e6)                           # bandwidth the settings allow

# Addresses and field encoding from the generated model
addr = regs.manager_address(2, "mgr_stride")       # 0x304
word = regs.MANAGER["mgr_ctrl"].field("prio").put(3)
```

`helpers.buckets` raises `ValueError` if the caps are too far apart to share one refill period, or if a value does not fit its register.

### 7.2 C header

`sw/c/memscheduler_regs.h` is generated by PeakRDL-cheader. It provides a packed register-layout structure (`memscheduler_t`) and, for every field, its bit mask (`_bm`), bit position (`_bp`), width (`_bw`) and reset value (`_reset`):

```c
#include "memscheduler_regs.h"

#define MEMSCHEDULER_BASE 0x40000000u   /* example: the control window's base address */

volatile memscheduler_t *ms = (volatile memscheduler_t *)MEMSCHEDULER_BASE;

uint32_t ctrl = MEMSCHEDULER__CTRL__ENABLE_bm
              | (2u << MEMSCHEDULER__CTRL__RD_COST_bp);   /* reads charged per byte */
```

---

## 8. Telemetry

When `TELEMETRY_EN = 1`, each manager has a read and a write counter block, and there are two global counters. Live counters are never read directly. `CMD.SNAPSHOT` copies all of them into snapshot registers in the same cycle, so every value read belongs to one consistent instant. `CMD.CLEAR` restarts them, and the two together start a gapless new interval. A counter of `COUNTER_WIDTH` bits occupies a `_LO`/`_HI` register pair; its unused upper bits read zero.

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

Each waiting cycle is charged to exactly one cause, in priority order: external causes before self-inflicted ones. Global counters: `CYCLES`, and `W_HOL_STALL`, the cycles the downstream W channel waited for a burst's data.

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

Counters wrap. Compute differences modulo 2^`COUNTER_WIDTH`, and sample at least once per wrap period. At the default 48 bits, with a 16-byte bus at 200 MHz, `BYTES` wraps after about 24 hours at full rate. With 64-bit counters, wrapping is practically impossible.

---

## 9. Error handling and fault containment

| Fault | Containment | Reported as |
| --- | --- | --- |
| A manager stops accepting R | Its reserved read buffer fills, and its outstanding reads complete into it. Other managers' read data keeps flowing. | — |
| A manager stops accepting B | Its B buffer holds the responses. It runs out of write slots and stops issuing writes. Others are unaffected. | — |
| A manager withholds write data after its AW | With gating on, its AW is not eligible until the data is buffered, so the W channel never locks. With gating off, the W channel waits (a documented trade-off, counted by `W_HOL_STALL`). | — |
| A manager sends a wrong WLAST | Downstream WLAST comes from AWLEN, so the downstream protocol stays legal. | `WLAST_MISMATCH` |
| The downstream returns an ID with an invalid manager prefix | The response is accepted, discarded and never routed. | `R_ID_INVALID`, `B_ID_INVALID` |
| The downstream returns a response for a manager with nothing outstanding | The response is accepted, discarded and never routed. | `R_UNEXPECTED`, `B_UNEXPECTED` |
| Software writes an unusual configuration | Every field value is legal or a documented alias. No configuration can produce an illegal AXI sequence. | — |

`ERR_INFO` records the first error seen while `ERR_STATUS` was zero. If several errors occur in one cycle, it records the one with the lowest bit. `DN_ID` is the full downstream ID, or 0 for a WLAST mismatch because AXI4 write data carries no ID. `irq` is the OR of `ERR_STATUS & IRQ_EN`, registered.

---

## 10. Performance characteristics

These cycle-level properties are checked by directed tests on every named configuration, against a downstream that is always ready:

| Path | Latency | Throughput |
| --- | --- | --- |
| Upstream AR/AW handshake → downstream AxVALID (uncontended) | ≤ 2 cycles | 1 request per cycle per direction, sustained |
| Upstream W → downstream WVALID | Forwarded once its AW has committed | 1 beat per cycle, with no idle cycle between bursts of different managers |
| Downstream R handshake → upstream RVALID | ≤ 2 cycles buffered; 1 cycle cut-through | 1 beat per cycle |
| Downstream B handshake → upstream BVALID | ≤ 2 cycles | 1 response per cycle |

**Fairness bound.** Take two managers at the same level that are continuously eligible over an interval. Their normalised service (cost × stride) differs by at most the sum of the largest single pass increment each incurs. This is proved formally on the arbiter (the pass-window invariant), checked on the reference model over 10⁶ random decisions per cost unit, and checked cycle by cycle against the running design.

**Regulation bound.** Over any interval of T cycles, a manager with its bucket enabled commits at most `CAP + max_request_bytes + RATE × ⌈T / PERIOD⌉` bytes. This is proved formally on the regulator for windows of any length. In simulation, the long-run rate under sustained demand is within 1 % of `RATE / PERIOD`.

---

## 11. Integration guide

1. **IDs**: the downstream subordinate must accept IDs of `M_ID_WIDTH` bits and return them unchanged.
2. **Protocol support**: the downstream must support the burst types, sizes and exclusive accesses the managers use.
3. **Outstanding transactions**: the downstream must accept as many outstanding transactions as the sum of the caps allows, or back-pressure correctly.
4. **Clocking**: every port runs on one clock and one reset. Put clock-domain crossing and width conversion in dedicated IP outside MemScheduler.
5. **Read isolation**: set `R_BUF_DEPTH` to at least the longest read burst of any manager whose read isolation matters. Longer bursts still work but are flow-controlled through the buffer.
6. **Address map**: the 8 KiB control window must not overlap other peripherals.
7. **Source files**: `rtl/filelist.f` lists every RTL source in compile order, for Verilator, Yosys (with the slang frontend) and commercial tools. Give the generated-code waivers in `rtl/lint_waivers.vlt` to Verilator alongside it.
8. **Instantiation**:

```systemverilog
memscheduler #(
  .NUM_MANAGERS (4),
  .ADDR_WIDTH   (32),
  .DATA_WIDTH   (128),
  .S_ID_WIDTH   (4),
  .R_BUF_DEPTH  (32),
  .SOURCE_REV   (32'h0)
) u_memscheduler (
  .aclk    (clk),
  .aresetn (rst_n),
  .irq     (memsched_irq),
  // .s_axil_* : control port from the system interconnect
  // .s_axi_*  : N upstream ports, packed (manager i in slice [(i+1)*W-1 : i*W])
  // .m_axi_*  : downstream port to the memory controller
  ...
);
```

---

## 12. Repository layout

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
│   ├── c/                    Generated C header
│   └── python/memscheduler/  Generated register model and helper library
├── syn/
│   ├── ecp5/                 Lattice ECP5 synthesis script (Yosys + nextpnr)
│   ├── generic/              Technology-independent synthesis script
│   └── checks/               Structural check: no combinational VALID → READY paths
├── verif/
│   ├── configs.py            Named parameter sets shared by tests and synthesis
│   ├── assertions/           AXI4 and AXI4-Lite protocol checker (simulation and formal)
│   ├── formal/               SymbiYosys proofs and their harnesses
│   ├── tb/                   cocotb testbench: agents, models, monitors, scoreboard,
│   │                         coverage, telemetry reference, HDL wrappers
│   └── tests/
│       ├── unit/             Block-level tests and testbench self-tests
│       └── top/              Top-level tests
├── tools/                    Environment set-up, register generation, synthesis,
│                             formal runner, coverage reports, dependency locking
└── requirements/             Python dependencies: direct (dev.in) and hash-locked (dev.txt)
```

Generated outputs go to `build/` (simulation models, formal work directories, synthesis results, test reports) and to `reports/` (coverage reports). Both are ignored by Git.

---

## 13. Getting started

### 13.1 Prerequisites

The flows run on Linux, or on Windows through WSL 2 with Ubuntu. Everything else is installed inside the project folder.

| Requirement | Notes |
| --- | --- |
| Linux x86-64 or WSL 2 (Ubuntu 24.04 or later) | The toolchain is the Linux x64 build |
| Python 3.12 with `venv` | `sudo apt install python3.12-venv` |
| `curl`, `sha256sum`, `tar`, `g++`, `make` | Standard system packages (`build-essential`) |
| About 3 GB of disk space | Toolchain, Python environment and build outputs |

### 13.2 Set-up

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

`source tools/env.sh` puts the project's Python environment and toolchain first on `PATH`, keeps every cache inside `.cache/`, and turns off update checks and telemetry in the tools. It changes nothing outside the current shell.

### 13.3 Make targets

| Target | What it does |
| --- | --- |
| `make setup` | Build the contained environment (toolchain and `.venv`) |
| `make regs` | Regenerate the register block, C header and Python model from `regs/memscheduler.rdl` |
| `make regs-check` | Fail if any generated file is out of date |
| `make lint` | Verilator `-Wall` on every module over a range of parameter sets, then `ruff check` and `ruff format --check` |
| `make test-unit` | Unit tests (quick tier) |
| `make test-top` | Top-level tests (quick tier, CFG-DEF, one random seed) |
| `make check` | Quick tier: lint, then every unit and top-level quick test |
| `make formal` | Every formal proof and cover task |
| `make test` | Full tier: lint, every formal proof, and every test on every configuration and seed |
| `make synth` | ECP5 and generic synthesis of every named configuration, with a summary in `build/syn/` |
| `make coverage` | Line and toggle coverage of the RTL over the top-level tests; writes `reports/rtl-coverage.md` |
| `make coverage-report` | Functional coverage of the latest runs, per configuration; writes `reports/coverage.md` |
| `make clean` | Remove `build/` |

### 13.4 Running tests

```bash
make check                                   # quick tier
make test                                    # full tier
JOBS=1 make test-unit                        # one test process instead of eight
MSCH_SEED=12345 make test-top                # another regression seed
pytest -q verif/tests/top/test_routing.py    # one file
pytest -q -k NPOT verif/tests/top/test_routing.py   # one configuration
```

Tests run in parallel (`JOBS`, default 8) through pytest-xdist. Each simulation model is built once per configuration and cached in `build/sim/`. A test's node ID names its configuration and any seed of its own, and each session writes `build/reports/run-manifest.json`, so any failure can be rerun exactly.

| Variable | Effect |
| --- | --- |
| `JOBS` | Number of parallel test processes (make) |
| `MSCH_SEED` | Regression seed; a fixed default otherwise |
| `MSCH_RND_TRANSACTIONS` | Transactions per seed in the constrained-random tests (default 20 000) |
| `MSCH_COVERAGE=1` | Build separate models with Verilator line and toggle coverage (used by `make coverage`) |

---

## 14. Verification

### 14.1 Approach

Verification combines simulation against independent models with formal proofs of each block's invariants:

- **Testbench**: cocotb 2.1 on Verilator, driven from pytest. A SystemVerilog wrapper gives each manager's slice of the flat ports a name.
- **Independent reference models** in Python, written from the specification rather than the RTL: the arbitration policy, the regulator, and the telemetry reference (`tb_telemetry_ref`, which counts every event in the cycle it happens with 64-bit totals).
- **Protocol checkers** (`msch_axi_checker`) on every AXI4 and AXI4-Lite port in every test. The same checker serves as assumptions and assertions in the formal proofs.
- **Fan-in scoreboard**: every transaction is checked for address mapping, ID prefix, W ownership, response routing and per-ID order.
- **Configurable traffic models**: upstream managers with READY patterns and early or late write data, and a downstream memory model with latency, jitter, back-pressure, outstanding limits, reordering, read interleaving, AWREADY after WVALID, error responses and exclusive access.
- **Self-tests of the infrastructure**: the checker, scoreboard and traffic models each have their own tests, including deliberately broken traffic that must be caught.
- **Mutation checks**: planted faults in the RTL must be caught by the tests and proofs, which shows that they can see what they claim to see.

### 14.2 Test catalogue

| ID | Scope |
| --- | --- |
| T-U-1 | `msch_fifo` against a Python deque, cycle by cycle |
| T-U-2 | `msch_arbiter` against the reference model, cycle by cycle: grants, passes and virtual times, 10⁶ decisions per cost unit |
| T-U-3 | `msch_regulator` against the reference model: outstanding counts, B slots, read credits, token bucket, stall cause |
| T-POL-1 | Property tests of the arbitration policy on the reference model, including the fairness bound |
| T-CHK-1 | Self-test of the protocol checker: legal traffic never flags, and every rule fires on its violation |
| T-SB-1 | Self-test of the scoreboard: each check is broken in turn and must report it |
| T-UM-1, T-DM-1, T-DM-2 | Self-tests of the upstream and downstream traffic models |
| T-SW-1 | The software helper library against worked cases and its documented guarantees |
| T-CFG-1 | Every named configuration elaborates lint-clean, and every illegal parameter is rejected with its name |
| T-SMK-1 | Out of reset with no software: every manager writes, reads back and matches |
| T-RT-1 … 4 | Routing: concurrent traffic, shared IDs, response reordering and interleaving, error and EXOKAY responses |
| T-W-1 … 7 | Write path: data before, with and after the address; concurrent writers; AWREADY held until WVALID; wrong upstream WLASTs; a manager that withholds write data, with gating on and off |
| T-ARB-1 … 4 | Arbitration under traffic, checked against the reference model every cycle: priority, shares, cost units, configuration changes |
| T-REG-1, T-REG-2 | Outstanding caps and token buckets under saturation, including the regulation bound |
| T-ISO-1 … 3 | Isolation: a manager that holds BREADY or RREADY low does not stall the others; read bursts longer than the read buffer are flow-controlled correctly |
| T-CTL-1 … 4 | Register reset values and access types, unmapped addresses and discovery values; draining one manager and quiescing all; random live reconfiguration under traffic; QoS override |
| T-ERR-1 … 4 | Invalid prefixes and unexpected responses are dropped and reported, the interrupt follows its enables, `ERR_INFO` keeps the first error, error responses pass through |
| T-TEL-1, T-TEL-2 | Telemetry: every counter equals the independent reference count exactly, across random snapshots and clears |
| T-RST-1, T-RST-2 | Reset while idle, and reset of the whole system at random points during heavy traffic |
| T-PERF-LAT, T-PERF-TP | Latency and throughput bounds of [§10](#10-performance-characteristics) |
| T-RND-1, T-RND-2 | Constrained-random traffic, configuration and downstream behaviour over many seeds, with injected protocol faults |
| T-REP-1 | Reproducibility: the same seed gives the same result, cycle for cycle |

The quick tier (`make check`) runs each test on its main configuration with one seed. The full tier (`make test`) runs every test on every configuration it applies to (CFG-DEF, CFG-MIN, CFG-NPOT, CFG-MAX) and many random seeds, together with every formal proof.

### 14.3 Formal verification

The proofs use SymbiYosys with the yosys-slang frontend and Bitwuzla, by k-induction. Every proof also has cover tasks that show the properties are not vacuous.

| Proof | Design | Properties |
| --- | --- | --- |
| F-FIFO | `msch_fifo` at depths 1, 3 and 4 | Ordering, occupancy, full and empty, no loss or duplication |
| F-ARB | `msch_arbiter` for N = 4 and N = 3 | The grant equals a literal statement of the selection rule; the state update; the pass-window invariant behind the fairness bound |
| F-REG | `msch_regulator` (buffered reads, cut-through reads, writes) and `msch_wdata_buf` | Outstanding counts and caps, read credits, B slots, the token-bucket bound over windows of any length, stall-cause consistency |
| F-WMUX | `msch_wmux` for 3 and 2 managers | Burst ordering, no interleaving, WLAST generation, mismatch detection |
| F-RSP | `msch_rresp` (buffered and cut-through) and `msch_bresp`, with and without regulators | Routing by prefix, ID restoration, discard and reporting of invalid and unexpected responses, isolation |

### 14.4 Coverage

- **Functional coverage**: bins seen on the ports are counted from the port monitors. Bins that need internal state (queue levels, outstanding counts, stall causes, cost unit × level mixes, token-bucket levels, error types, telemetry commands, drain) come from sticky bits in a SystemVerilog coverage module. `make coverage-report` merges them per configuration.
- **Code coverage**: `make coverage` builds instrumented models and reports line coverage of the hand-written RTL, with every unreached line listed, and toggle coverage per module.

### 14.5 Reproducibility

Every random choice is derived from the regression seed, or from a test's own seed where it has one. The run manifest records the commit and whether the tree was dirty, the arguments, the seed, the tool versions and every test's outcome. T-REP-1 checks that the same seed gives the same simulation.

---

## 15. Implementation results

Out-of-context synthesis for the Lattice **LFE5U-85F**, speed grade 8 (CABGA381), with Yosys and nextpnr-ecp5. Fmax is the median over five placement seeds:

| Configuration | LUT4 | FF | LUTRAM | BRAM | DSP | Fmax (MHz), min–max |
| --- | --- | --- | --- | --- | --- | --- |
| CFG-DEF | 17 510 (21 %) | 1 707 (2 %) | 666 (6 %) | 0 | 0 | 54.6 (53.8–57.9) |
| CFG-MIN | 6 099 (7 %) | 882 (1 %) | 130 (1 %) | 0 | 0 | 73.2 (72.2–74.4) |

- These figures were measured without the telemetry block, which adds counters and snapshot registers when `TELEMETRY_EN = 1`.
- The critical path runs from an ingress queue's read index, through selection, to the write-order FIFO.
- The design targets 125 MHz for the default configuration on this device; see the [Roadmap](#19-roadmap).
- Neither configuration has a combinational path from a VALID input to its own READY output, and Yosys reports no warnings.
- The flow also synthesises a technology-independent netlist.

Run `make synth` to reproduce the results. The summary is written to `build/syn/summary.md`.

---

## 16. Engineering practices

- **RTL style**: synthesizable SystemVerilog in a portable subset that builds with Verilator, Yosys (slang frontend) and commercial tools. There is one clock and a synchronous active-low reset. Each module has a header stating its purpose and the requirements it serves.
- **Lint**: Verilator `-Wall -Wpedantic` is clean on every module across the parameter extremes. Each waiver is narrow, sits next to the code it covers, and states its reason:
  - `UNUSEDPARAM` on the shared package, because each module uses only some of its items.
  - `PINCONNECTEMPTY` on FIFO `level` outputs that nothing needs.
  - `UNUSEDSIGNAL` on the generated register interface in the glue.
  - Three waivers in the protocol checker, which is verification-only.
  - Waivers for the generated register block, confined to those files.
- **Structural checks**: a Yosys pass proves that no port has a combinational path from its VALID to its own READY, in every configuration.
- **Generated code**: register files are never edited by hand. `make regs-check`, which `make lint` runs, fails if they drift from the SystemRDL source.
- **Python**: ruff for lint and formatting, with a 100-character line limit, targeting Python 3.12.
- **Requirements traceability**: RTL headers and tests cite the functional (`FR-`) and non-functional (`NFR-`) requirement IDs they implement or provide evidence for, and pytest marks carry the same IDs.

---

## 17. Dependencies and third-party tools

### 17.1 Supply-chain policy

- **Toolchain**: a single pinned [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build) release, downloaded from its official GitHub release and verified against the SHA-256 in `tools/toolchain.lock`. An upgrade is a deliberate change to that file, followed by a full regression.
- **Python packages**: the direct dependencies, each with its reason, are in `requirements/dev.in`. `requirements/dev.txt` locks every package, including transitive ones, to an exact version and SHA-256 hash. Installation uses `pip install --require-hashes --only-binary :all: --no-deps`: no source builds, and nothing unlocked.
- **Locking**: `tools/lock_requirements.py` regenerates the lock file. It skips releases younger than 14 days, so a newly published compromised version is not picked up.
- **Containment**: everything lives in `.cache/` and `.venv/` inside the project. The tools' telemetry and update checks are turned off.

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
| systemrdl-compiler | 1.33.0 | SystemRDL compiler | MIT |
| PeakRDL-regblock | 1.3.1 | Register-block generator | LGPL-3.0 |
| PeakRDL-cheader | 1.2.0 | C header generator | LGPL-3.0 |

Further transitive Python packages are listed, with versions and hashes, in `requirements/dev.txt`. `scapy` is installed only as a declared dependency of cocotbext-axi and is never imported.

---

## 18. Known limitations

- **Timing and area.** The default configuration currently closes at about 55 MHz on ECP5 against a 125 MHz goal, and uses more LUTs than its area budget of 15 000 LUT4. Selection is a single-cycle combinational decision from the queue heads into the issue register.
- **Read isolation and burst length.** Read-data isolation is guaranteed only for bursts of at most `R_BUF_DEPTH` beats. Longer bursts are flow-controlled through the buffer, and `R_BUF_DEPTH = 0` gives no read isolation.
- **Write-data gating off.** With gating off, a manager that withholds write data after its AW stalls the shared W channel. This is a documented trade-off, measured by `W_HOL_STALL`.
- **No ID remapping.** The downstream ID is wider than the upstream ID by ⌈log2 N⌉ bits, and the downstream must support that width.
- **One downstream target, one clock.** There is no address decode, clock-domain crossing or width conversion.
- **Disabled managers are back-pressured.** They are not answered with error responses.
- **Software-configured priority.** Incoming AxQOS does not drive priority; it is forwarded or overridden.
- **Latency bounds depend on downstream.** Latency guarantees hold only relative to the memory controller's own behaviour.
- **No percentiles in hardware.** Telemetry gives exact means and stall breakdowns, not distributions.
- **Verified in simulation and formal only.** The design has not yet run on an FPGA board.

---

## 19. Roadmap

Planned and under development:

- **Timing closure at 125 MHz** on the ECP5 for the default configuration. The plan is a registered pre-selection stage inside the arbiter, which keeps external behaviour the same except for one cycle of latency, together with a shorter path from the queue heads to the write-order FIFO.
- **Area reduction** to within the default configuration's budget, starting with the arbiters' ranking logic.
- **Telemetry cost characterisation**: area of every configuration with and without telemetry.
- **Whole-design formal checking**: a bounded proof of the complete top level against the protocol checkers on every port, in addition to the block-level proofs.
- **Coverage closure**: complete functional coverage on every named configuration, and line coverage of the hand-written RTL of at least 95 % with every unreached line reviewed.
- **Multi-configuration regression sign-off**: the full tier on every configuration and seed, with a verification report generated from the results.
- **Performance characterisation**: scripted workloads (mixed latency-critical and bulk traffic, bandwidth caps, isolation scenarios) with latency distributions and bandwidth shares, reported per configuration.
- **Faster regression**: shorter model builds and better parallelism.
- **Hardware validation** on an ECP5 FPGA board, with a demonstration design and software.
- **Integration guide**: worked examples of connecting MemScheduler to common memory controllers, with vendor IP packaging.
- **Feature candidates**: ID remapping to a narrower downstream ID, error responses for disabled managers, optional AxQOS-driven priority, and new regulators (for example latency targets or per-region budgets).

---

## 20. Copyright

Copyright © 2026 The MemScheduler authors. All rights reserved.

No licence is granted. The source code is published for reference. You may not use, copy, modify or distribute it without prior written permission from the copyright holder.
