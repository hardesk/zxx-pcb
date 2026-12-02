#pragma once

// Debug build only (-DZX_BUS_DMA=ON): a DMA device on the RP side of the Z80
// bus, for testing BUSREQ/BUSACK against the RZ80. tests/bus_dma.py loads a
// Z80 test program, sets the parameters in `bus_dma` over SWD and checks the
// counters below against the Z80's own.
//
// Every `period` synchronous requests (with jitter) the device asserts
// BUSREQ and keeps serving requests until BUSACK; the Z80 ends its current
// M-cycle first. With the Z80 off the bus it
//   - checks that no request arrives while the bus is granted,
//   - (DRIVE) drives A0-A15, D0-D7 and MREQ/IORQ/RD/WR itself (strobes high)
//     with two patterns and reads them back: the RZ80 must have released them,
//   - fills a block of RAM with a new value (seq), all in one grant,
//   - holds the bus hold_min..hold_max us, watching INT and RESET,
//   - (NMI) pulses NMI, which the Z80 must latch and take after the release,
//   - (RESET) resets the Z80 with BUSREQ still low,
// then releases BUSREQ and waits for BUSACK to rise.
// WAIT: with wait_us > 0, every other grant asserts BUSREQ while a read is
// held in WAIT (before the reply) for wait_us, and BUSACK must stay high: a
// Z80 grants only at the end of an M-cycle.
//
// MREQ/IORQ/RD/WR float while the bus is granted (the RZ80 releases them),
// so this build enables the pad pull-ups on them, as a real bus has; without
// them the RP's detectors could see a floating RD or MREQ as a request.

#include <cstdint>
#include <hardware/gpio.h>
#include <hardware/pwm.h>
#include <hardware/structs/m33.h>
#include <hardware/timer.h>
#include "z80_pins.hpp"
#include "z80_pio_bus.hpp"

extern "C" {
struct BusDmaCtl {
    uint32_t magic;          // 'BDMA' once the firmware is up
    // Host settings (write enable = 0 first, then the rest, then enable = 1).
    uint32_t enable;
    uint32_t period;         // mean synchronous requests between grants
    uint32_t hold_min_us, hold_max_us;
    uint32_t wait_us;        // > 0: every other grant starts inside a WAIT
    uint32_t events;         // kDrive | kNmi | kReset
    uint32_t reset_every;    // with kReset: every n-th grant resets the Z80
    uint32_t block;          // RP address of the block the device fills
    uint32_t block_len;
    uint32_t seq;            // value of the last fill (low byte is written)
    // Counters (the host zeroes them while enable == 0).
    uint32_t grants;
    uint32_t grant_timeouts;   // no BUSACK within 2 ms of BUSREQ
    uint32_t release_timeouts; // BUSACK still low 2 ms after BUSREQ rose
    uint32_t early_acks;       // BUSACK fell while a read was held in WAIT
    uint32_t wait_grants;      // grants requested inside a WAIT
    uint32_t requests_while_pending; // served between BUSREQ and BUSACK
    uint32_t stray_requests;   // a request reached the RP during a grant
    uint32_t stray_raw;        // the last one
    uint32_t contention;       // DRIVE read-backs that differed
    uint32_t contention_want, contention_got; // the last one
    uint32_t nmis;             // NMI pulses sent inside a grant
    uint32_t resets;           // resets inside a grant
    uint32_t reset_acks_low;   // BUSACK seen low while RESET was low
    uint32_t reset_regrants;   // BUSACK again after the reset, BUSREQ held
    uint32_t reset_requests;   // requests between that reset and the re-grant
    uint32_t ints_swallowed;   // INT pulses that began and ended in a grant
    uint32_t ints_tail;        // INT pulses that began before a grant and ended in it
    uint32_t lat_min, lat_max; // BUSREQ to BUSACK, in RP clock cycles
    uint64_t lat_sum;          // (non-WAIT grants only)
    uint32_t rel_max;          // BUSREQ high to BUSACK high, in RP clock cycles
    uint64_t granted_cycles;   // total time the Z80 spent off the bus
    uint32_t int_acks;         // INTA cycles (M1+IORQ) seen on the bus
    uint32_t nmi_fetches;      // M1 fetches at 0066h seen on the bus
    uint32_t reset_acks_end;   // BUSACK still low at the end of the RESET pulse
    // NMIs the Z80 never took (no fetch at 0066h before the next grant):
    uint32_t nmi_missed;
    uint32_t miss_info[4];     // per kept miss: INT at grant start | INT at release << 1 | requests seen << 8
    uint32_t miss_trace[4][64]; // the first 64 requests after that grant's release
    // INT frames (the INT PWM's counter gives each request's place in the
    // 20 ms frame, in PWM ticks; INT is low for ticks 0 .. int_width - 1).
    uint32_t int_frames;       // frames that began while enabled
    uint32_t int_missed;       // frames that ended without an INTA cycle
    uint32_t int_ack_max;      // latest INTA, ticks into the frame
    uint32_t int_width;        // INT pulse length, ticks (set at init)
    uint32_t int_miss_frame[4];       // per kept miss: frame number
    uint32_t int_miss_grants[4][4];   // grants near the pulse: start tick | end tick << 16
    uint32_t int_miss_n[4];           // requests kept | grants kept << 8 | ticks INT was low with the Z80 on the bus << 16
    uint32_t int_miss_raw[4][48];     // requests in ticks 0 .. kIntTraceTicks - 1
    uint32_t int_miss_tick[4][48];
    // Misses where the Z80 had the bus for at most kIntBusyTicks of the
    // pulse: too short to be sure an instruction ended (the test loop's
    // longest is 20 T = 5 us), so a real Z80 may miss them as well.
    uint32_t int_missed_covered;
};
extern volatile BusDmaCtl bus_dma;
}

class BusDmaDevice {
public:
    static constexpr uint32_t kDrive = 1, kNmi = 2, kReset = 4;

    static void init() {
        m33_hw->demcr |= M33_DEMCR_TRCENA_BITS;
        m33_hw->dwt_ctrl |= M33_DWT_CTRL_CYCCNTENA_BITS;
        for (uint pin = pIORQ; pin <= pWR; ++pin) gpio_pull_up(pin);
        bus_dma.lat_min = ~0u;
        bus_dma.int_width = pwm_hw->slice[kIntSlice].cc & 0xffffu;
    }

    bool pending() const { return pending_; }

    // Before the reply to a synchronous request: maybe start a grant while
    // the Z80 is held in WAIT, and check it does not grant inside the cycle.
    __attribute__((always_inline)) void before_reply(z80pio::BusRequest r) {
        volatile BusDmaCtl& c = bus_dma;
        if (!c.enable || pending_ || !c.wait_us || !r.rd() || !due()) return;
        if (++wait_toggle_ & 1) { armed_ = true; return; } // this one after the reply
        c.wait_grants = c.wait_grants + 1;
        request_bus(true);
        const uint32_t until = time_us_32() + c.wait_us;
        bool early = false;
        while (int32_t(time_us_32() - until) < 0)
            early |= !gpio_get(pBUSACK);
        if (early) c.early_acks = c.early_acks + 1;
    }

    // After the reply (or a posted write): maybe assert BUSREQ.
    __attribute__((always_inline)) void after_reply(z80pio::BusRequest r) {
        note(r);
        if (pending_ || !bus_dma.enable) return;
        if (armed_ || (!bus_dma.wait_us && due())) { armed_ = false; request_bus(false); }
    }

    // Every request, however it was served: count interrupt entries.
    __attribute__((always_inline)) void note(z80pio::BusRequest r) {
        const uint32_t tick = frame_tick();
        if (r.m1() && (r.raw & (z80pio::kRawIorq | z80pio::kRawMreq | z80pio::kRawRd)) ==
                          (z80pio::kRawMreq | z80pio::kRawRd)) {
            bus_dma.int_acks = bus_dma.int_acks + 1;        // M1 + IORQ: INTA
            int_acked_ = true;
            if (synced_ && tick > bus_dma.int_ack_max) bus_dma.int_ack_max = tick;
        } else if (r.m1() && r.mreq() && r.address() == 0x0066) {
            bus_dma.nmi_fetches = bus_dma.nmi_fetches + 1;
            nmi_expected_ = false;
        }
        if (nmi_expected_ && trace_n_ < 64) trace_[trace_n_++] = r.raw;
        if (tick < kIntTraceTicks && int_n_ < 48) { int_raw_[int_n_] = r.raw; int_tick_[int_n_++] = tick; }
    }

    // With BUSREQ low: wait for a request (returns false: serve it) or for
    // BUSACK (runs the grant, returns true). `serve` is the bus loop's normal
    // request handling (reply included), for requests inside the grant's reset.
    template <class Bus, class Serve>
    bool poll(const z80pio::AsyncBusDriver::FifoAccess& io, Bus& bus, Serve&& serve) {
        volatile BusDmaCtl& c = bus_dma;
        while (io_idle(io)) {
            if (!gpio_get(pBUSACK)) {
                const uint32_t lat = cycles() - t_request_;
                if (!in_wait_) {
                    if (lat < c.lat_min) c.lat_min = lat;
                    if (lat > c.lat_max) c.lat_max = lat;
                    c.lat_sum = c.lat_sum + lat;
                }
                grant(io, bus, serve);
                return true;
            }
            if (cycles() - t_request_ > kTimeout) {
                c.grant_timeouts = c.grant_timeouts + 1;
                release();
                return true;
            }
        }
        c.requests_while_pending = c.requests_while_pending + 1;
        return false;
    }

private:
    static constexpr uint32_t kTimeout = 2 * 300'000; // 2 ms at 300 MHz
    static constexpr uint32_t kDriveMask = 0x00ffffffu | (0xfu << pIORQ); // D, A, strobes
    static constexpr uint32_t kStrobes = 0xfu << pIORQ;

    static constexpr uint kIntSlice = 8;           // PWM slice of GPIO32 (INT)
    static constexpr uint32_t kIntTraceTicks = 80; // 40 us: the pulse and what follows
    static constexpr uint32_t kIntBusyTicks = 12;  // 6 us

    // How long INT was low (ticks 0 .. width) with the Z80 on the bus, from
    // the grants seen near the pulse (start tick | end tick << 16; a start
    // after the end means the grant began in the previous frame).
    uint32_t int_bus_ticks() const {
        const uint32_t width = bus_dma.int_width;
        uint32_t covered = 0;
        for (uint32_t i = 0; i < int_grants_; ++i) {
            const uint32_t t0 = int_grant_[i] & 0xffffu, t1 = int_grant_[i] >> 16;
            const uint32_t a = t1 < t0 ? 0 : t0, b = t1 < width ? t1 : width;
            if (b > a) covered += b - a;
        }
        return covered < width ? width - covered : 0;
    }

    static uint32_t cycles() { return m33_hw->dwt_cyccnt; }

    // The INT PWM's counter; a smaller value than last time means a new frame.
    uint32_t frame_tick() {
        const uint32_t tick = pwm_hw->slice[kIntSlice].ctr;
        if (tick < last_tick_) new_frame();
        last_tick_ = tick;
        return tick;
    }
    void new_frame() {
        volatile BusDmaCtl& c = bus_dma;
        if (!c.enable) { synced_ = false; }
        else if (!synced_) synced_ = true;          // the first whole frame starts now
        else {
            if (!int_acked_) {
                const uint32_t k = c.int_missed, on_bus = int_bus_ticks();
                if (on_bus <= kIntBusyTicks) c.int_missed_covered = c.int_missed_covered + 1;
                if (k < 4) {
                    c.int_miss_frame[k] = c.int_frames;
                    c.int_miss_n[k] = int_n_ | int_grants_ << 8 | on_bus << 16;
                    for (uint32_t i = 0; i < 4; ++i) c.int_miss_grants[k][i] = i < int_grants_ ? int_grant_[i] : 0;
                    for (uint32_t i = 0; i < 48; ++i) {
                        c.int_miss_raw[k][i] = i < int_n_ ? int_raw_[i] : 0;
                        c.int_miss_tick[k][i] = i < int_n_ ? int_tick_[i] : 0;
                    }
                }
                c.int_missed = k + 1;
            }
        }
        if (synced_) c.int_frames = c.int_frames + 1;
        int_acked_ = false; int_n_ = 0; int_grants_ = 0;
    }
    static bool io_idle(const z80pio::AsyncBusDriver::FifoAccess& io) {
        return (*io.status & io.both_empty) == io.both_empty;
    }
    uint32_t rand() { rng_ = rng_ * 1664525u + 1013904223u; return rng_ >> 8; }
    bool due() {
        if (++count_ < next_) return false;
        count_ = 0;
        const uint32_t p = bus_dma.period ? bus_dma.period : 1;
        next_ = p / 2 + rand() % p;
        return true;
    }
    void request_bus(bool in_wait) {
        pending_ = true; in_wait_ = in_wait;
        t_request_ = cycles();
        gpio_put(pBUSRQ, false);
    }
    void release() {
        volatile BusDmaCtl& c = bus_dma;
        gpio_put(pBUSRQ, true);
        const uint32_t t0 = cycles();
        while (!gpio_get(pBUSACK)) {
            if (cycles() - t0 > kTimeout) { c.release_timeouts = c.release_timeouts + 1; break; }
        }
        const uint32_t rel = cycles() - t0;
        if (rel > c.rel_max) c.rel_max = rel;
        pending_ = false;
    }

    void check_stray(const z80pio::AsyncBusDriver::FifoAccess& io) {
        // The protocol pairs each synchronous request with one reply, so a
        // stray read is answered (FF) to keep the pairing; it is still an error.
        while (!io_idle(io)) {
            const z80pio::BusRequest r = io.read_request();
            bus_dma.stray_requests = bus_dma.stray_requests + 1;
            bus_dma.stray_raw = r.raw;
            if (!r.posted_write()) io.write_reply(r.rd() ? z80pio::read_reply(0xff) : z80pio::write_reply());
        }
    }

    void drive_check() {
        volatile BusDmaCtl& c = bus_dma;
        gpio_put_masked(kDriveMask, kStrobes);
        gpio_set_function_masked(kDriveMask, GPIO_FUNC_SIO);
        gpio_set_dir_out_masked(kDriveMask);
        const uint32_t s = rand();
        for (uint32_t pattern : {s, ~s}) {
            const uint32_t want = (pattern & 0x00ffffffu) | kStrobes;
            gpio_put_masked(kDriveMask, want);
            busy_wait_at_least_cycles(60); // 200 ns
            const uint32_t got = sio_hw->gpio_in & kDriveMask;
            if (got != want) {
                c.contention = c.contention + 1;
                c.contention_want = want; c.contention_got = got;
            }
        }
        gpio_put_masked(kDriveMask, kStrobes);
        gpio_set_dir_in_masked(kDriveMask);
        gpio_set_function_masked(kDriveMask, GPIO_FUNC_PIO0);
    }

    // Hold until `until`, watching INT, which the Z80 samples at the end of
    // an instruction only. A pulse that starts and ends inside the grant is
    // one it cannot see; one that started before the grant and ends inside
    // it is lost unless an instruction ended before the grant; one still low
    // at the release is taken only if an instruction ends before it rises.
    // (These counts are approximate: a pulse that rises between the end of
    // the hold and BUSACK is in neither. The INT frame trace is exact.)
    void hold(uint32_t until, bool& int_was_high, bool& int_fell) {
        volatile BusDmaCtl& c = bus_dma;
        while (int32_t(cycles() - until) < 0) {
            const bool high = gpio_get(pINT);
            if (!high && int_was_high) int_fell = true;
            if (high && !int_was_high) {
                if (int_fell) c.ints_swallowed = c.ints_swallowed + 1;
                else c.ints_tail = c.ints_tail + 1;
                int_fell = false;
            }
            int_was_high = high;
        }
    }

    template <class Bus, class Serve>
    void grant(const z80pio::AsyncBusDriver::FifoAccess& io, Bus& bus, Serve& serve) {
        volatile BusDmaCtl& c = bus_dma;
        const uint32_t t0 = cycles();
        const uint32_t n = c.grants + 1;
        c.grants = n;
        if (nmi_expected_) {                   // the last grant's NMI was never taken
            const uint32_t k = c.nmi_missed;
            if (k < 4) {
                c.miss_info[k] = trace_info_ | trace_n_ << 8;
                for (uint32_t i = 0; i < 64; ++i) c.miss_trace[k][i] = i < trace_n_ ? trace_[i] : 0;
            }
            c.nmi_missed = k + 1;
            nmi_expected_ = false;
        }
        const uint32_t g_tick0 = frame_tick();
        bool int_was_high = gpio_get(pINT), int_fell = false;
        const bool int_low_at_start = !int_was_high;

        check_stray(io);
        if (c.events & kDrive) drive_check();

        // The transfer: one new value over the whole block.
        const uint32_t seq = c.seq + 1;
        volatile uint8_t* p = reinterpret_cast<volatile uint8_t*>(c.block);
        for (uint32_t i = 0; i < c.block_len; ++i) p[i] = uint8_t(seq);
        c.seq = seq;

        const uint32_t span = c.hold_max_us > c.hold_min_us ? c.hold_max_us - c.hold_min_us + 1 : 1;
        const uint32_t hold_us = c.hold_min_us + rand() % span;
        bool nmi_sent = false;
        const bool do_reset = (c.events & kReset) && c.reset_every && n % c.reset_every == 0;
        hold(t0 + hold_us * 150, int_was_high, int_fell);   // first half

        if (do_reset) {
            c.resets = c.resets + 1;
            bus.begin_reset();
            const uint32_t t = cycles();
            bool low = false;
            while (cycles() - t < 300 * 5) low |= !gpio_get(pBUSACK); // 5 us
            if (low) c.reset_acks_low = c.reset_acks_low + 1;
            if (!gpio_get(pBUSACK)) c.reset_acks_end = c.reset_acks_end + 1;
            bus.end_reset();                                // resyncs the bus SMs
            // BUSREQ is still low: the Z80 must grant again, after at most
            // its first M-cycle. Serve what comes before.
            const uint32_t t1 = cycles();
            while (gpio_get(pBUSACK) && cycles() - t1 < kTimeout) {
                if (!io_idle(io)) {
                    c.reset_requests = c.reset_requests + 1;
                    serve(io.read_request());
                }
            }
            if (!gpio_get(pBUSACK)) c.reset_regrants = c.reset_regrants + 1;
        } else if (c.events & kNmi) {
            gpio_put(pNMI, false);
            busy_wait_at_least_cycles(300);                 // 1 us
            gpio_put(pNMI, true);
            c.nmis = c.nmis + 1;
            nmi_sent = true;
        }
        hold(t0 + hold_us * 300, int_was_high, int_fell);  // second half
        check_stray(io);

        c.granted_cycles = c.granted_cycles + (cycles() - t0);
        if (nmi_sent) {
            nmi_expected_ = true; trace_n_ = 0;
            trace_info_ = uint32_t(int_low_at_start) | uint32_t(!gpio_get(pINT)) << 1;
        }
        release();
        const uint32_t g_tick1 = frame_tick();
        if ((g_tick0 < kIntTraceTicks || g_tick1 < kIntTraceTicks || g_tick1 < g_tick0) && int_grants_ < 4)
            int_grant_[int_grants_++] = g_tick0 | g_tick1 << 16;
    }

    bool synced_ = false, int_acked_ = false;
    uint32_t last_tick_ = 0, int_n_ = 0, int_grants_ = 0, int_grant_[4]{}, int_raw_[48]{}, int_tick_[48]{};
    bool pending_ = false, in_wait_ = false, armed_ = false, nmi_expected_ = false;
    uint32_t trace_[64]{}, trace_n_ = 0, trace_info_ = 0;
    uint32_t t_request_ = 0, count_ = 0, next_ = 1000, rng_ = 12345, wait_toggle_ = 0;
};
