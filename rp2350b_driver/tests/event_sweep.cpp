// Sweep mode of the event harness (case 0x100): many RESET/INT/NMI cases per
// boot, each one a Z80 program plus PIO-timed pulses, written by the host
// into event_sweep[] (tests/run_event_sweep.py documents the layout).
//
// Timing: event_pulse.pio pulses are armed while the CPU is held by WAIT in
// the opcode fetch of the marker NOP at 0x0200, so they are referenced to
// that fetch's M1 rise, not to firmware latency. RESET is driven by PIO2,
// INT/NMI by PIO1; neither shares an SM or instruction space with the bus.
// Ground truth for the host is a one-shot GPIO capture (GPIO0..47 every
// four ticks) starting at the marker fetch, plus the bus log.
//
// Pulser and capture run on 150 MHz ticks whatever clk_sys is (their PIO
// dividers scale with it), so pulse words from event_sweep_cases.py and the
// 26.67 ns capture resolution do not change; only the bus service speeds up.
#include <cstdio>
#include <cstring>
#include <initializer_list>
#include <tuple>
#include <pico/stdlib.h>
#include <hardware/pio.h>
#include <hardware/dma.h>
#include <hardware/clocks.h>
#include "z80_pio_bus.hpp"
#include "z80_pins.hpp"
#include "event_pulse.pio.h"

extern "C" { volatile uint32_t event_sweep[32]; }

namespace {
enum : unsigned {
    kSeq = 0, kClockHz = 1, kRunUs = 2, kFlags = 3, kTarget = 4, // 4..7: 16 bytes
    kResetCount = 8, kResetWords = 9,                            // 9..12
    kPulseCount = 13, kPulseWords = 14,                          // 14..17
    kHoldRead = 18, kVector = 19,
};
constexpr uint16_t kMarker = 0x0200;
constexpr uint32_t kTickHz = 150'000'000;

// clk_sys cycles per 150 MHz tick (2 at 300 MHz).
unsigned tick_div() {
    const uint32_t sys = clock_get_hz(clk_sys);
    if (sys % kTickHz) panic("clk_sys must be a multiple of 150 MHz");
    return sys / kTickHz;
}

class Capture {
    static constexpr unsigned count = 8192;
    alignas(32) uint32_t low_[count];
    alignas(32) uint32_t high_[count];
    uint low_sm_, high_sm_;
    int low_dma_, high_dma_;
    static uint sampler(PIO pio, uint base) {
        const uint sm = pio_claim_unused_sm(pio, true);
        static const uint16_t code[] = {uint16_t(pio_encode_in(pio_pins, 32))};
        static const pio_program program = {code, 1, -1, 1, 0};
        const uint offset = pio_add_program(pio, &program);
        auto c = pio_get_default_sm_config();
        sm_config_set_wrap(&c, offset, offset);
        sm_config_set_in_pins(&c, base);
        sm_config_set_in_pin_count(&c, 32);
        sm_config_set_in_shift(&c, true, true, 32);
        sm_config_set_fifo_join(&c, PIO_FIFO_JOIN_RX);
        sm_config_set_clkdiv(&c, float(4 * tick_div()));
        pio_sm_init(pio, sm, offset, &c);
        return sm;
    }
public:
    void init() {
        // PIO1 already has GPIOBASE=16 (bus); PIO2 samples GPIO0..31.
        pio_set_gpio_base(pio2, 0);
        high_sm_ = sampler(pio1, 16);
        low_sm_ = sampler(pio2, 0);
        low_dma_ = dma_claim_unused_channel(true);
        high_dma_ = dma_claim_unused_channel(true);
    }
    void start() {
        for (auto [pio, sm, dma, buf] : {std::tuple{pio2, low_sm_, low_dma_, low_},
                                         std::tuple{pio1, high_sm_, high_dma_, high_}}) {
            pio_sm_set_enabled(pio, sm, false);
            pio_sm_clear_fifos(pio, sm);
            pio_sm_restart(pio, sm);
            auto c = dma_channel_get_default_config(dma);
            channel_config_set_read_increment(&c, false);
            channel_config_set_write_increment(&c, true);
            channel_config_set_dreq(&c, pio_get_dreq(pio, sm, false));
            dma_channel_configure(dma, &c, buf, &pio->rxf[sm], count, true);
        }
        pio_clkdiv_restart_sm_multi_mask(pio1, 0, 1u << high_sm_, 1u << low_sm_);
        pio_enable_sm_multi_mask_in_sync(pio1, 0, 1u << high_sm_, 1u << low_sm_);
    }
    void dump() {
        const unsigned nlow = count - dma_channel_hw_addr(low_dma_)->transfer_count;
        const unsigned nhigh = count - dma_channel_hw_addr(high_dma_)->transfer_count;
        pio_set_sm_multi_mask_enabled(pio1, 0, 1u << high_sm_, 1u << low_sm_, false);
        dma_channel_abort(low_dma_);
        dma_channel_abort(high_dma_);
        const unsigned n = nlow < nhigh ? nlow : nhigh;
        unsigned mismatch = 0;
        for (unsigned i = 0; i < n; ++i) mismatch += (low_[i] >> 16) != (high_[i] & 0xffffu);
        printf("timing begin hz=%lu clocks=%u count=%u overlap_mismatch=%u\n",
               (unsigned long)clock_get_hz(clk_sys), 4 * tick_div(), n, mismatch);
        for (unsigned i = 0; i < n; ++i)
            if (!i || i == n - 1 || low_[i] != low_[i - 1] || high_[i] != high_[i - 1])
                printf("timing %u %08lx %08lx\n", i, (unsigned long)low_[i], (unsigned long)high_[i]);
        printf("timing end\n");
    }
};

struct Pulser {
    PIO pio; uint sm, offset;
    void init(PIO p, uint base_pin, unsigned pins) {
        pio = p;
        offset = pio_add_program(pio, &event_pulse_program);
        sm = pio_claim_unused_sm(pio, true);
        configure(base_pin, pins);
    }
    void configure(uint base_pin, unsigned pins) {
        pio_sm_set_enabled(pio, sm, false);
        auto c = event_pulse_program_get_default_config(offset);
        sm_config_set_out_pins(&c, base_pin, pins);
        sm_config_set_out_shift(&c, true, false, 32);
        sm_config_set_clkdiv(&c, float(tick_div()));
        pio_sm_init(pio, sm, offset, &c);
        const uint64_t mask = ((1ull << pins) - 1) << base_pin;
        pio_sm_set_pins_with_mask64(pio, sm, mask, mask);
        pio_sm_set_pindirs_with_mask64(pio, sm, mask, mask);
        for (uint pin = base_pin; pin < base_pin + pins; ++pin) pio_gpio_init(pio, pin);
        pio_sm_set_enabled(pio, sm, true);
    }
    // Drive the pins now (also while the SM waits or holds a pulse).
    void force(bool high) {
        pio_sm_exec(pio, sm, high ? pio_encode_mov_not(pio_pins, pio_null) : pio_encode_mov(pio_pins, pio_null));
    }
    // Drop queued pulses and restart at `pull`; pin levels are left as they are.
    void reset_to_idle() {
        pio_sm_set_enabled(pio, sm, false);
        pio_sm_clear_fifos(pio, sm);
        pio_sm_restart(pio, sm);
        pio_sm_exec(pio, sm, pio_encode_jmp(offset));
        pio_sm_set_enabled(pio, sm, true);
    }
};

uint8_t ram[65536];
unsigned cursor;
void emit(std::initializer_list<uint8_t> bytes) { for (auto b : bytes) ram[cursor++] = b; }
struct Entry { uint32_t time, raw, reply; };
Entry trace[4096];

void build_program(uint32_t flags) {
    memset(ram, 0, sizeof(ram));
    for (unsigned i = 0; i < 0x100; ++i) ram[0x8000 + i] = uint8_t(0x11 * (i + 1));
    // Reset diagnostics: registers that a (special) reset may keep or clear.
    cursor = 0x0000;
    emit({0xed, 0x73, 0x00, 0x70});             // LD (7000),SP
    emit({0xed, 0x43, 0x02, 0x70});             // LD (7002),BC
    emit({0xed, 0x53, 0x04, 0x70});             // LD (7004),DE
    emit({0x22, 0x06, 0x70});                   // LD (7006),HL
    emit({0xed, 0x57, 0x32, 0x08, 0x70});       // LD A,I; LD (7008),A
    emit({0xf5});                               // PUSH AF (F.P/V = IFF2)
    emit({0xed, 0x5f, 0x32, 0x09, 0x70});       // LD A,R; LD (7009),A
    emit({0xc3, 0x00, 0x01});                   // JP 0100
    cursor = 0x0038;                            // IM1: count in 6000
    emit({0xf5, 0x3a, 0x00, 0x60, 0x3c, 0x32, 0x00, 0x60, 0xf1, 0xfb, 0xed, 0x4d});
    cursor = 0x0066;                            // NMI: count in 6001
    emit({0xf5, 0x3a, 0x01, 0x60, 0x3c, 0x32, 0x01, 0x60});
    for (unsigned i = 0; i < ((flags >> 8) & 0xff); ++i) emit({0x00});
    emit({0xf1, 0xed, 0x45});                   // POP AF; RETN
    cursor = 0x0100;
    const unsigned im = flags & 3;
    emit({0xf3, 0x31, 0x00, 0x90, 0xed, uint8_t(im == 0 ? 0x46 : im == 1 ? 0x56 : 0x5e)});
    emit({0x01, 0x03, 0x00, 0x11, 0x00, 0x83, 0x21, 0x00, 0x80}); // BC=3 DE=8300 HL=8000
    emit({0xdd, 0x21, 0x00, 0x82});             // IX=8200
    emit({0x3e, 0x3f, 0xed, 0x47, 0x3e, 0x42}); // I=3F, A=42
    if (flags & 4) emit({0xfb, 0x00});          // EI (and its one-instruction delay)
    emit({0xc3, 0x00, 0x02});                   // JP marker
    cursor = kMarker;
    emit({0x00});                               // marker NOP
    const unsigned n = flags >> 24;
    for (unsigned i = 0; i < n && i < 16; ++i) ram[cursor++] = uint8_t(event_sweep[kTarget + i / 4] >> (8 * (i % 4)));
    for (int i = 0; i < 24; ++i) emit({0x00});
    emit({0x76});                               // HALT
    cursor = 0x0400; emit({0xc9});              // CALL target: RET
    cursor = 0x3f00;                            // IM2 vector table at I=3F, any vector
    for (unsigned i = 0; i < 256; i += 2) { ram[0x3f00 + i] = 0x38; ram[0x3f01 + i] = 0x00; }
}

[[noreturn]] void serve(z80pio::AsyncBusDriver& bus, Capture& capture, Pulser& reset, Pulser& pulse) {
    uint32_t last_seq = 0;
    while (true) {
        while (event_sweep[kSeq] == last_seq) tight_loop_contents();
        last_seq = event_sweep[kSeq];
        const uint32_t flags = event_sweep[kFlags];
        const unsigned pins = (flags >> 16) & 3;   // 1 INT, 2 NMI, 3 both
        printf("case begin seq=%lu flags=%08lx\n", (unsigned long)last_seq, (unsigned long)flags);

        // Hold the CPU in reset while the program and pulse pins change.
        reset.force(false);
        pulse.reset_to_idle();
        pulse.force(true);
        pulse.configure(pins == 2 ? pNMI : pINT, pins == 3 ? 2 : 1);
        build_program(flags);
        const auto io = bus.fifo_access();
        busy_wait_us_32(20);
        // Retire anything left from before reset: a detector waits for each
        // synchronous request's reply before it posts the next one.
        while ((io.status[0] & io.both_empty) != io.both_empty) {
            const z80pio::BusRequest r = io.read_request();
            if (!r.posted_write()) io.write_reply(z80pio::read_reply(0xff));
        }
        reset.reset_to_idle();
        // Release during CLK low, as AsyncBusDriver::end_reset does.
        while (!gpio_get(pCLK)) tight_loop_contents();
        while (gpio_get(pCLK)) tight_loop_contents();
        reset.force(true);

        bool armed = false;
        unsigned entries = 0, acks = 0;
        uint32_t arm_time = 0;
        const uint32_t hold = event_sweep[kHoldRead];
        const uint32_t run_us = event_sweep[kRunUs];
        const uint8_t vector = uint8_t(event_sweep[kVector]);
        const bool release_int = flags & 8;
        // flags bit 4: hold INT low through SIO from the NMI handler's first
        // fetch (0066) until INTA, i.e. INT pending at RETN (the pulse SM then
        // drives only NMI, and a PIO pulse is limited to 109 us).
        const bool int_sio = flags & 16;
        if (int_sio) { gpio_put(pINT, true); gpio_set_dir(pINT, true); gpio_set_function(pINT, GPIO_FUNC_SIO); }
        const uint32_t start = time_us_32();
        while (true) {
            const uint32_t now = time_us_32();
            if (armed ? now - arm_time > run_us : now - start > 200000) break;
            if ((io.status[0] & io.both_empty) == io.both_empty) continue;
            const z80pio::BusRequest r = io.read_request();
            uint32_t reply = z80pio::write_reply();
            bool inta = false;
            if (r.mreq() && r.rd()) {
                if (!armed && r.m1() && r.address() == kMarker) {
                    // CPU is in the marker's T2/Tw now: arm before replying.
                    capture.start();
                    for (unsigned i = 0; i < event_sweep[kResetCount] && i < 4; ++i)
                        pio_sm_put(reset.pio, reset.sm, event_sweep[kResetWords + i]);
                    for (unsigned i = 0; i < event_sweep[kPulseCount] && i < 4; ++i)
                        pio_sm_put(pulse.pio, pulse.sm, event_sweep[kPulseWords + i]);
                    armed = true; arm_time = time_us_32();
                    // The code at 0000 already ran once for this case: forget its
                    // register dump, so 7000..7009 only shows a reset's result.
                    memset(ram + 0x7000, 0xee, 16);
                }
                if (hold && armed && !r.m1() && r.address() == (hold & 0xffff)) {
                    // Keep the CPU in Tw (WAIT low), but reply as soon as RESET
                    // falls: the driver contract is a reply before RESET rises.
                    const uint32_t t = time_us_32();
                    while (time_us_32() - t < (hold >> 16) && gpio_get(pRESET)) tight_loop_contents();
                }
                if (int_sio && armed && r.m1() && r.address() == 0x0066) gpio_put(pINT, false);
                reply = z80pio::read_reply(ram[r.address()]);
            } else if (r.mreq() && r.wr()) {
                ram[r.address()] = r.data();
            } else if (r.iorq() && r.m1()) {
                ++acks; inta = true;
                reply = z80pio::read_reply(vector);
            } else if (r.iorq() && r.rd()) {
                reply = z80pio::read_reply(0xff);
            }
            if (!r.posted_write()) io.write_reply(reply);
            if (inta && release_int) pulse.force(true);   // INT is a level: release once acknowledged
            if (inta && int_sio) gpio_put(pINT, true);
            if (entries < 4096) trace[entries++] = {time_us_32(), r.raw, reply};
        }
        reset.reset_to_idle();
        reset.force(false);                          // keep the CPU in reset until the next case
        if (int_sio) { gpio_put(pINT, true); pio_gpio_init(pulse.pio, pINT); }
        pulse.reset_to_idle();
        pulse.force(true);
        const unsigned sp = ram[0x7000] | ram[0x7001] << 8;
        printf("summary armed=%u acks=%u entries=%u irq=%02x nmi=%02x diag=", armed, acks, entries, ram[0x6000], ram[0x6001]);
        for (unsigned i = 0; i < 10; ++i) printf("%02x", ram[0x7000 + i]);
        printf(" pushed_af=%02x%02x\n", ram[(sp - 1) & 0xffff], ram[(sp - 2) & 0xffff]);
        for (unsigned i = 0; i < entries; ++i)
            printf("event %u %lu %08lx %04lx\n", i, (unsigned long)trace[i].time,
                   (unsigned long)trace[i].raw, (unsigned long)trace[i].reply);
        if (armed) capture.dump();
        printf("case end seq=%lu\n", (unsigned long)last_seq);
    }
}
} // namespace

[[noreturn]] void run_sweep() {
    while (event_sweep[kSeq] == 0) sleep_ms(1);
    const uint32_t hz = event_sweep[kClockHz];
    printf("sweep begin clock_hz=%lu sys_hz=%lu\n", (unsigned long)hz, (unsigned long)clock_get_hz(clk_sys));
    // RESET low from the start: the FPGA pulls it up, and a CPU running before
    // the bus driver exists would leave a request nobody answers.
    for (uint p = 0; p <= pHALT; ++p) { gpio_init(p); gpio_disable_pulls(p); }
    gpio_put_masked64((1ull << pCLK) | (1ull << pRESET) | (1ull << pWAIT) | (1ull << pBUSRQ),
                      (1ull << pWAIT) | (1ull << pBUSRQ));
    for (uint p : {pCLK, pRESET, pWAIT, pBUSRQ}) gpio_set_dir(p, true);
    static z80pio::AsyncBusDriver bus;
    static Capture capture;
    static Pulser reset, pulse;
    bus.init(hz);
    capture.init();
    reset.init(pio2, pRESET, 1);   // PIO2 GPIOBASE 0 reaches RESET25, CLK24, M1 27
    reset.force(false);
    pulse.init(pio1, pINT, 1);     // PIO1 GPIOBASE 16 reaches INT32/NMI33
    serve(bus, capture, reset, pulse);
}
