#pragma once

// Debug build only (-DZX_BUS_ANOMALY=ON): checks every bus request against
// what tests/bus_soak.py's soak program may legally do, after the reply is
// written so bus timing is unchanged. The host enables it over SWD and reads
// the log back (tests/bus_anomaly.py).
//
// - Address check: page-0 data reads (the ROM sums) must step 0, 1, 2, ...;
//   all other accesses must fall in the program's own ranges. Violations are
//   logged as raw request words.
// - Data check: the RP sums the ROM bytes it actually served over each
//   0x0000..0x3FFF sweep, so a correct RP sum with a wrong Z80 sum means the
//   bytes were corrupted on the way to the CPU.

#include <cstdint>
#include "z80_pio_bus.hpp"
#ifdef Z80_BUS_CAPTURE
#include <hardware/pio.h>
extern volatile int bus_capture_sm;
#ifdef Z80_BUS_CAPTURE_PIO0
#define BUS_CAPTURE_PIO pio0
#else
#define BUS_CAPTURE_PIO pio1
#endif
#endif

extern "C" {
struct BusAnomalyLog {
    uint32_t magic;          // 'BANM' once the firmware is up
    uint32_t enable;         // host: 1 to check; writing 1 again restarts
    uint32_t generation;     // host bumps to reset state below
    uint32_t requests;       // requests checked since the last reset
    uint32_t count;          // anomalies (entries hold the first 256)
    uint32_t sweeps;         // completed 0..3FFF sweeps (sums[] ring of 32)
    uint32_t raw[256];       // request word of each anomaly
    uint32_t at[256];        // value of `requests` at that anomaly
    uint16_t prev[256];      // previous page-0 data read address
    uint32_t sums[32];       // served-byte sum | paging << 16 | full << 24
    uint32_t head[16384];    // the first 16384 requests verbatim
    uint8_t head_served[16384]; // the byte served for each of them (reads)
    // enable == 4 arms, 3 runs the illegal-cycle detector (any program):
    // legal are fetch, memory/I/O read and write, INTA and refresh only.
    uint32_t illegal;        // illegal cycles seen
    uint32_t illegal_at;     // request index of the first one
    uint32_t ctx_raw[128];   // 64 requests before the first, then 64 after
    uint8_t ctx_served[128];
    // Z80_BUS_CAPTURE builds: at this request index (detector mode) enable
    // the sampler SM the host pre-armed (tests/bus_capture.hpp); 0 = never.
    uint32_t capture_at;
};
extern volatile BusAnomalyLog bus_anomaly;
}

class BusAnomalyChecker {
public:
    // `served` is the byte the RP replied with for reads (ignored otherwise).
    __attribute__((always_inline)) void check(z80pio::BusRequest r, uint8_t served, uint8_t paging) {
        volatile BusAnomalyLog& log = bus_anomaly;
        if (!log.enable) return;
        if (log.enable >= 3) { detect(r, served); return; }
        // enable == 2: armed; start at the reset-vector fetch (M1 at 0000).
        if (log.enable == 2) {
            if (!(r.m1() && r.mreq() && r.rd() && r.address() == 0)) return;
            log.enable = 1; log.requests = 0; log.count = 0; log.sweeps = 0;
            log.generation = log.generation + 1;
        }
        if (log.generation != generation_) {
            generation_ = log.generation;
            prev_ = 0xffff; sum_ = 0; next_ = 0; full_ = false;
        }
        const uint32_t index = log.requests;
        log.requests = index + 1;
        if (index < 16384) { log.head[index] = r.raw; log.head_served[index] = served; }
        const uint16_t a = r.address();
        bool ok = true;
        if (r.mreq() && r.rd() && !r.m1()) {
            if (a < 0x4000) {
                ok = prev_ == 0xffff || a == 0 || a == uint16_t(prev_ + 1);
                if (a == 0) { sum_ = 0; next_ = 0; full_ = true; }
                if (a == next_) { sum_ += served; ++next_; } else full_ = false;
                if (a == 0x3fff) {
                    log.sums[log.sweeps & 31] = (sum_ & 0xffff) | uint32_t(paging) << 16 | uint32_t(full_) << 24;
                    log.sweeps = log.sweeps + 1;
                }
                if (!ok) record(r, prev_);
                prev_ = a;
                return;
            }
            ok = in_code(a) || in_status(a) || in_stack(a) || a >= 0xc000;
        } else if (r.mreq() && r.rd() && r.m1()) {
            ok = in_code(a) || a == 0;               // a JP 8000h stub sits at 0000
        } else if (r.mreq() && r.wr()) {
            ok = in_status(a) || in_stack(a) || a >= 0xc000;
        } else if (r.iorq() && r.wr()) {
            ok = a == 0x7ffd;
        } else if (r.iorq()) {
            ok = false;                              // no IN, no interrupts (DI)
        }                                            // refresh: not checked
        if (!ok) record(r, prev_);
    }
private:
    static bool legal(z80pio::BusRequest r) {
        const unsigned f = (r.m1() ? 16 : 0) | (r.iorq() ? 8 : 0) | (r.mreq() ? 4 : 0) |
                           (r.rd() ? 2 : 0) | (r.wr() ? 1 : 0);
        return f == (16|4|2) || f == (4|2) || f == (4|1) || f == (8|2) || f == (8|1) ||
               f == (16|8) || f == 4;
    }
    void detect(z80pio::BusRequest r, uint8_t served) {
        volatile BusAnomalyLog& log = bus_anomaly;
        if (log.enable == 4) {   // armed: start at the reset-vector fetch
            if (!(r.m1() && r.mreq() && r.rd() && r.address() == 0)) return;
            log.enable = 3; log.requests = 0; log.illegal = 0; post_ = 0; ring_n_ = 0;
        }
        const uint32_t index = log.requests;
        log.requests = index + 1;
#ifdef Z80_BUS_CAPTURE
        if (index == log.capture_at && bus_capture_sm >= 0) {
            const uint sm = uint(bus_capture_sm);
            hw_set_bits(&BUS_CAPTURE_PIO->ctrl, (1u << sm) | (1u << (sm + 4)) | (1u << (sm + 8)));
        }
#endif
        if (post_ && post_ < 128) { log.ctx_raw[post_] = r.raw; log.ctx_served[post_] = served; ++post_; }
#ifdef Z80_BUS_CAPTURE
        // capture_at == ~0: the host runs the sampler as a ring; freeze it a
        // few requests after the first illegal cycle.
        if (post_ == 64 + 4 && log.capture_at == 0xffffffffu && bus_capture_sm >= 0)
            hw_clear_bits(&BUS_CAPTURE_PIO->ctrl, 1u << uint(bus_capture_sm));
#endif
        ring_raw_[ring_n_ & 63] = r.raw; ring_served_[ring_n_ & 63] = served; ++ring_n_;
        if (legal(r)) return;
        if (log.illegal == 0) {
            log.illegal_at = index;
            for (unsigned i = 0; i < 64; ++i) {   // oldest first; the last is this one
                const unsigned k = (ring_n_ + i) & 63;
                log.ctx_raw[i] = ring_raw_[k]; log.ctx_served[i] = ring_served_[k];
            }
            post_ = 64;
        }
        log.illegal = log.illegal + 1;
    }
    uint32_t ring_raw_[64]{}; uint8_t ring_served_[64]{};
    uint32_t ring_n_ = 0; unsigned post_ = 0;
    static bool in_code(uint16_t a) { return (a & 0xff00) == 0x8000; }
    static bool in_status(uint16_t a) { return (a & 0xff00) == 0xb000; }
    static bool in_stack(uint16_t a) { return (a & 0xff00) == 0xbf00; }
    void record(z80pio::BusRequest r, uint16_t prev) {
        volatile BusAnomalyLog& log = bus_anomaly;
        const uint32_t n = log.count;
        if (n < 256) { log.raw[n] = r.raw; log.at[n] = log.requests; log.prev[n] = prev; }
        log.count = n + 1;
    }
    uint32_t generation_ = ~0u;
    uint16_t prev_ = 0xffff, next_ = 0;
    uint32_t sum_ = 0;
    bool full_ = false;
};
