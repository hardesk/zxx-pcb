#!/usr/bin/env python3
"""Digital model of the Z80_NONCONFORMING_CORE PIO programs.

Models write data that settles after /WR falls, and checks where in the CLK
period WAIT rises. Like test_wait_manual_pio.py it ignores input synchronizers
(2 RP cycles) and electrical timing.
"""
import unittest
from pathlib import Path

import test_wait_manual_pio as model
from test_wait_manual_pio import Bus, SM, M1, IORQ, MREQ, RD, WR

ROOT = Path(__file__).resolve().parents[1]
IDLE = 0xfa000000
BUS = 0xffffffff & ~((1 << model.CLK) | (1 << model.WAIT))
HALF = 37        # CLK half-period in RP cycles: 4 MHz at 300 MHz
WR_LOW = 3 * 30  # /WR low for 1.5 T at 5 MHz, the shortest supported
SETTLE = 15      # write data valid 50 ns after /WR falls


def low(*pins):
    return IDLE & ~sum(1 << p for p in pins)


def make_bus(nonconforming=True):
    bus = Bus()
    if nonconforming:
        source = (ROOT / 'z80_bus_async_nonconforming.pio').read_text()
        bus.detector = SM(source, 'z80_async_detector_nc', 0)
        bus.wait_sm = SM(source, 'z80_async_guard_nc', 1, status_irq=3, in_base=28, jmp_pin=RD)
    return bus


class NonconformingCoreTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, model, 'CLOCK_HALF_TICKS', model.CLOCK_HALF_TICKS)
        model.CLOCK_HALF_TICKS = HALF

    def write(self, bus, request, value, ticks):
        for t in range(ticks):
            bus.step(low(request, WR) | 0x400000 | (value if t >= SETTLE else 0xfb))

    def test_programs_fit_pio0(self):
        bus = make_bus()
        self.assertEqual(sum(len(s.code) for s in
                             (bus.detector, bus.read_detector, bus.service)), 32)

    def test_late_write_data(self):
        # Normal programs publish the stale byte in some phase; these never do.
        for request in (MREQ, IORQ):
            stale = 0
            for phase in range(30):
                for nonconforming in (False, True):
                    bus = make_bus(nonconforming)
                    for _ in range(phase):
                        bus.step(IDLE)
                    self.write(bus, request, 0xa5, WR_LOW)
                    self.assertEqual(len(bus.requests), 1)
                    if nonconforming:
                        self.assertEqual(bus.requests[0] & BUS,
                                         (low(request, WR) | 0x4000a5) & BUS)
                    else:
                        stale += bus.requests[0] & 255 == 0xfb
            self.assertGreater(stale, 0)

    def test_back_to_back_posted_writes(self):
        # PUSH at 5 MHz: /MREQ is high for at least 1 T between the writes.
        for phase in range(30):
            bus = make_bus()
            for _ in range(phase):
                bus.step(IDLE)
            for value in (0x11, 0x22):
                self.write(bus, MREQ, value, WR_LOW)
                for _ in range(60):
                    bus.step(IDLE)
            self.assertEqual([r & 255 for r in bus.requests], [0x11, 0x22])
            self.assertEqual(bus.wait, 1)

    def test_strobe_truth_table(self):
        for bits in range(32):
            m1, io, mem, rd, wr = [bool(bits & (1 << n)) for n in range(5)]
            expected = rd or (wr and mem != io and not m1) or (io and m1 and not (mem or wr))
            for reset in (False, True):
                bus = make_bus()
                pins = IDLE & ~(bits << 27) & ~((1 << 25) if reset else 0)
                for _ in range(150):
                    bus.step(pins)
                self.assertEqual(len(bus.requests), int(expected and not reset), (bits, reset))
                self.assertEqual(bus.wait, int(not (io or rd)), (bits, reset))

    def test_wait_rises_mid_low_phase(self):
        # At every reply phase, within one clock and well away from both edges.
        for signals in ((MREQ, RD), (MREQ, RD, M1), (IORQ, RD), (IORQ, WR), (IORQ, M1)):
            for latency in range(2 * HALF):
                bus = make_bus()
                raw = low(*signals)
                for _ in range(60 + latency):
                    bus.step(raw)
                self.assertEqual((bus.wait, len(bus.requests)), (0, 1))
                bus.reply = 0 if WR in signals else 0xff5a
                start = bus.tick
                while not bus.wait:
                    bus.step(raw)
                    self.assertLess(bus.tick - start, 2 * HALF + 30)
                clock, into_phase = divmod((bus.tick - 1) % (2 * HALF), HALF)
                self.assertEqual(clock, 0)
                self.assertGreaterEqual(into_phase, 12)
                self.assertGreaterEqual(HALF - into_phase, 12)
                self.assertEqual(bus.oe, 0 if WR in signals else 255)
                for _ in range(60):
                    bus.step(raw)
                    self.assertEqual(bus.wait, 1)
                for _ in range(48):
                    bus.step(IDLE)
                self.assertEqual((bus.oe, bus.wait, len(bus.requests)), (0, 1, 1))
                self.assertFalse(bus.flags)


if __name__ == '__main__':
    unittest.main()
