#pragma once
// Passive bus timing capture (Z80_BUS_CAPTURE builds only). A spare PIO1 SM
// samples GPIO16..47 every system clock into a DMA buffer. Nothing runs until
// the host arms it over SWD (tests/capture_bus_timing.py), so the bus service
// loop and PIO programs are exactly those of the production build.
#include <hardware/dma.h>
#include <hardware/pio.h>

constexpr unsigned bus_capture_words = 8192;
// 32 KiB aligned so the host can run the DMA as a ring (stop-on-illegal mode).
alignas(32768) volatile uint32_t bus_capture_samples[bus_capture_words];
// Host-visible layout: the host reprograms the DMA write address/count and
// enables the SM through PIO1's SET alias.
volatile int bus_capture_dma = -1, bus_capture_sm = -1;
// Z80_BUS_CAPTURE_PIO0: sample GPIO0..31 (the whole Z80 bus: D, A, CLK..WR)
// from PIO0's last free SM and instruction word; default PIO1, GPIO16..47.
#ifdef Z80_BUS_CAPTURE_PIO0
#define BUS_CAPTURE_PIO pio0
constexpr unsigned bus_capture_base = 0;
#else
#define BUS_CAPTURE_PIO pio1
constexpr unsigned bus_capture_base = 16;
#endif
volatile int bus_capture_pio = BUS_CAPTURE_PIO == pio0 ? 0 : 1, bus_capture_gpio_base = bus_capture_base;

inline void bus_capture_init() {
    // GPIO39 marks M33 ownership of each request (high from request read to
    // reply write); the sampler records it as bit 23.
    gpio_init(pPIO_DEBUG);
    gpio_set_dir(pPIO_DEBUG, true);
    const uint sm = pio_claim_unused_sm(BUS_CAPTURE_PIO, true);
    static const uint16_t instructions[] = {static_cast<uint16_t>(pio_encode_in(pio_pins, 32))};
    const pio_program program = {instructions, 1, -1, 1, 0};
    const uint offset = pio_add_program(BUS_CAPTURE_PIO, &program);
    auto config = pio_get_default_sm_config();
    sm_config_set_wrap(&config, offset, offset);
    sm_config_set_in_pins(&config, bus_capture_base);
    sm_config_set_in_pin_count(&config, 32);
    sm_config_set_in_shift(&config, true, true, 32);
    sm_config_set_fifo_join(&config, PIO_FIFO_JOIN_RX);
    sm_config_set_clkdiv(&config, 1.0f);
    pio_sm_init(BUS_CAPTURE_PIO, sm, offset, &config);
    const int dma = dma_claim_unused_channel(true);
    auto dma_config = dma_channel_get_default_config(dma);
    channel_config_set_read_increment(&dma_config, false);
    channel_config_set_write_increment(&dma_config, true);
    channel_config_set_dreq(&dma_config, pio_get_dreq(BUS_CAPTURE_PIO, sm, false));
    dma_channel_configure(dma, &dma_config, const_cast<uint32_t*>(bus_capture_samples),
                          &BUS_CAPTURE_PIO->rxf[sm], bus_capture_words, false);
    bus_capture_dma = dma;
    bus_capture_sm = int(sm);
}
