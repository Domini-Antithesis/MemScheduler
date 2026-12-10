// Copyright (c) 2026 The MemScheduler authors
//
// The worked example of the README's programming guide, in C
// on the generated header: discover, then four managers on a 128-bit port
// at 75 MHz, the CPU (0) at priority 1 with read and write
// caps, weights 4 : 2 : 1 for the accelerator (1), the DMA (2) and the
// stream (3), a read cap on the DMA; then one measured interval.
//
// Registers are reached with 32-bit volatile accesses at their offsets.
// The header's register structure is packed, and a compiler may split an
// access through a packed structure into byte accesses on some processors,
// so it is used here only for offsets (offsetof).
//
// The register values were computed with the Python helpers
// (sw/python/memscheduler/helpers.py: strides and buckets), as the guide shows;
// T-SW-2 checks that this program writes what the Python driver writes.
//
// Build on Linux, with the control window at a physical address:
//   cc -O2 -I sw/c -o worked_example sw/c/examples/worked_example.c
//   sudo ./worked_example 0x43C00000

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

#include "memscheduler_regs.h"

#define MSCH_ID 0x4D534348u
#define MSCH_SUPPORTED_MAJOR 1u
#define MSCH_WINDOW 0x2000u

#define GLOBAL(reg) offsetof(memscheduler_t, reg)
#define MGR(i, reg) (offsetof(memscheduler_t, mgr) + (size_t)(i) * sizeof(memscheduler__mgr_rf__stride100_t) \
                     + offsetof(memscheduler__mgr_rf__stride100_t, reg))
#define FIELD(word, reg, f) (((word) & MEMSCHEDULER__##reg##__##f##_bm) >> MEMSCHEDULER__##reg##__##f##_bp)
#define PUT(reg, f, value) (((uint32_t)(value) << MEMSCHEDULER__##reg##__##f##_bp) & MEMSCHEDULER__##reg##__##f##_bm)

static uint32_t rd32(volatile void *base, size_t offset)
{
    return *(volatile uint32_t *)((volatile uint8_t *)base + offset);
}

static void wr32(volatile void *base, size_t offset, uint32_t value)
{
    *(volatile uint32_t *)((volatile uint8_t *)base + offset) = value;
}

// Read-modify-write of one field group: clear `mask`, set `bits`.
static void update32(volatile void *base, size_t offset, uint32_t mask, uint32_t bits)
{
    wr32(base, offset, (rd32(base, offset) & ~mask) | bits);
}

// 0 if this is a supported MemScheduler; its manager count in *managers.
int msch_discover(volatile void *base, unsigned *managers)
{
    if (rd32(base, GLOBAL(id)) != MSCH_ID)
        return -1;
    if (FIELD(rd32(base, GLOBAL(version)), VERSION, MAJOR) != MSCH_SUPPORTED_MAJOR)
        return -2;
    *managers = FIELD(rd32(base, GLOBAL(hw_cfg0)), HW_CFG0, NUM_MANAGERS);
    return 0;
}

enum { CPU = 0, ACCELERATOR = 1, DMA = 2, STREAM = 3 };

#define TB_RATE_MASK MEMSCHEDULER__MGR_RF__TB_RATE_R__RATE_bm
#define TB_CAP_MASK MEMSCHEDULER__MGR_RF__TB_CAP_R__CAP_bm
#define TB_EN_MASK (MEMSCHEDULER__MGR_RF__MGR_CTRL__RD_TB_EN_bm | MEMSCHEDULER__MGR_RF__MGR_CTRL__WR_TB_EN_bm)

// The guide's policy. Caps first, then the priority, so that the CPU is
// never uncapped at the higher level.
int msch_configure(volatile void *base)
{
    unsigned managers;
    int status = msch_discover(base, &managers);
    if (status != 0)
        return status;
    if (managers < 4)
        return -3;

    // Caps of 600 and 300 MB/s (CPU) and 150 MB/s (DMA reads) at 75 MHz:
    // helpers.buckets([600e6, 300e6, 150e6], 75e6, [64, 64, 256]).
    for (unsigned m = 0; m < managers; m++)
        update32(base, MGR(m, mgr_ctrl), TB_EN_MASK, 0);
    update32(base, GLOBAL(reg_period), MEMSCHEDULER__REG_PERIOD__PERIOD_bm, PUT(REG_PERIOD, PERIOD, 25));
    update32(base, MGR(CPU, rd_tb_rate), TB_RATE_MASK, 200);
    update32(base, MGR(CPU, rd_tb_cap), TB_CAP_MASK, 264);
    update32(base, MGR(CPU, wr_tb_rate), TB_RATE_MASK, 100);
    update32(base, MGR(CPU, wr_tb_cap), TB_CAP_MASK, 164);
    update32(base, MGR(DMA, rd_tb_rate), TB_RATE_MASK, 50);
    update32(base, MGR(DMA, rd_tb_cap), TB_CAP_MASK, 306);
    update32(base, MGR(CPU, mgr_ctrl), TB_EN_MASK,
             PUT(MGR_RF__MGR_CTRL, RD_TB_EN, 1) | PUT(MGR_RF__MGR_CTRL, WR_TB_EN, 1));
    update32(base, MGR(DMA, mgr_ctrl), TB_EN_MASK, PUT(MGR_RF__MGR_CTRL, RD_TB_EN, 1));

    // Weights 4 : 2 : 1: helpers.strides([4, 2, 1]).
    static const struct { unsigned manager, stride; } strides[] = {
        {ACCELERATOR, 64}, {DMA, 128}, {STREAM, 255},
    };
    for (size_t i = 0; i < sizeof strides / sizeof strides[0]; i++)
        update32(base, MGR(strides[i].manager, mgr_stride), MEMSCHEDULER__MGR_RF__MGR_STRIDE__STRIDE_bm,
                 PUT(MGR_RF__MGR_STRIDE, STRIDE, strides[i].stride));

    update32(base, MGR(CPU, mgr_ctrl), MEMSCHEDULER__MGR_RF__MGR_CTRL__PRIO_bm, PUT(MGR_RF__MGR_CTRL, PRIO, 1));
    return 0;
}

static uint64_t rd64(volatile void *base, size_t lo, size_t hi)
{
    uint32_t low = rd32(base, lo);
    return (uint64_t)rd32(base, hi) << 32 | low;
}

#define CMD_SNAPSHOT_CLEAR (PUT(CMD, SNAPSHOT, 1) | PUT(CMD, CLEAR, 1))

// Start an interval: snapshot and clear.
void msch_start_interval(volatile void *base)
{
    wr32(base, GLOBAL(cmd), CMD_SNAPSHOT_CLEAR);
}

// End it and print each manager's reads: bandwidth, latency behind
// MemScheduler and delay inside it. No polling: a read that arrives while
// telemetry applies the command waits for it.
void msch_end_interval(volatile void *base, unsigned managers, double clock_hz)
{
    wr32(base, GLOBAL(cmd), CMD_SNAPSHOT_CLEAR);
    uint64_t cycles = rd64(base, GLOBAL(cycles_lo), GLOBAL(cycles_hi));
    printf("interval %llu cycles\n", (unsigned long long)cycles);
    for (unsigned m = 0; m < managers && cycles; m++) {
        uint64_t reqs = rd64(base, MGR(m, rd_reqs_lo), MGR(m, rd_reqs_hi));
        uint64_t bytes = rd64(base, MGR(m, rd_bytes_lo), MGR(m, rd_bytes_hi));
        uint64_t occ = rd64(base, MGR(m, rd_occ_acc_lo), MGR(m, rd_occ_acc_hi));
        uint64_t queue = rd64(base, MGR(m, rd_queue_acc_lo), MGR(m, rd_queue_acc_hi));
        if (!reqs)
            continue;
        printf("manager %u rd: %.3f MB/s, latency %.3f cycles, queueing %.3f cycles\n", m,
               (double)bytes / (double)cycles * clock_hz / 1e6, (double)occ / (double)reqs,
               (double)queue / (double)reqs);
    }
}

#ifndef MSCH_EXAMPLE_NO_MAIN
#include <fcntl.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

int main(int argc, char **argv)
{
    if (argc != 2) {
        fprintf(stderr, "usage: %s <physical address of the control window>\n", argv[0]);
        return 2;
    }
    off_t phys = (off_t)strtoull(argv[1], NULL, 0);
    long page = sysconf(_SC_PAGESIZE);
    off_t skew = phys % page;
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (fd < 0) {
        perror("/dev/mem");
        return 1;
    }
    void *map = mmap(NULL, MSCH_WINDOW + (size_t)skew, PROT_READ | PROT_WRITE, MAP_SHARED, fd, phys - skew);
    close(fd);
    if (map == MAP_FAILED) {
        perror("mmap");
        return 1;
    }
    volatile void *base = (volatile uint8_t *)map + skew;

    int status = msch_configure(base);
    if (status != 0) {
        fprintf(stderr, "not a supported MemScheduler with 4 managers (%d)\n", status);
        return 1;
    }
    unsigned managers;
    msch_discover(base, &managers);
    msch_start_interval(base);
    sleep(1);
    msch_end_interval(base, managers, 75e6);
    munmap(map, MSCH_WINDOW + (size_t)skew);
    return 0;
}
#endif
