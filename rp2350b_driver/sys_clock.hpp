#pragma once

// RP2350 system clock setup, shared by the driver and the test harnesses.

#include <algorithm>
#include <cstdint>
#include <pico/stdlib.h>
#include <hardware/clocks.h>
#include <hardware/vreg.h>
#include <hardware/structs/qmi.h>

#ifndef RP_SYS_CLOCK_KHZ
#define RP_SYS_CLOCK_KHZ 300000
#endif

// Rewrite XIP timing while executing from SRAM; the next flash access uses it.
static void __no_inline_not_in_flash_func(set_flash_timing)(uint32_t clkdiv, uint32_t rxdelay)
{
    uint32_t timing = qmi_hw->m[0].timing;
    timing &= ~(QMI_M0_TIMING_CLKDIV_BITS | QMI_M0_TIMING_RXDELAY_BITS);
    qmi_hw->m[0].timing = timing | (clkdiv << QMI_M0_TIMING_CLKDIV_LSB) |
                          (rxdelay << QMI_M0_TIMING_RXDELAY_LSB);
    (void)qmi_hw->m[0].timing;
}

// The Z80 reply path is a fixed number of RP cycles, so its latency scales
// with clk_sys. LCD, CLK, PWM and counter dividers derive from clk_sys.
static void configure_system_clock()
{
    static_assert(RP_SYS_CLOCK_KHZ >= 150000 && RP_SYS_CLOCK_KHZ <= 300000);
    if constexpr (RP_SYS_CLOCK_KHZ != 150000) {
        vreg_set_voltage(VREG_VOLTAGE_1_20);
        busy_wait_us_32(1000);
        // Boot timing is clkdiv 3 / rxdelay 2 at 150 MHz (50 MHz SCK). Keep
        // SCK and sampling delay in nanoseconds before raising clk_sys.
        constexpr uint32_t scale_num = RP_SYS_CLOCK_KHZ, scale_den = 150000;
        set_flash_timing((3 * scale_num + scale_den - 1) / scale_den,
                         std::min<uint32_t>(7, (2 * scale_num + scale_den - 1) / scale_den));
        if (!set_sys_clock_khz(RP_SYS_CLOCK_KHZ, false)) panic("Unsupported RP_SYS_CLOCK_KHZ");
    }
}
