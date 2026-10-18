#!/usr/bin/env python3
"""Capture GPIO16..47 at clk_sys with a Z80_BUS_CAPTURE build and measure, for
every memory read, when WAIT is released relative to the RZ80's WAIT sample
(the falling CLK edge ending T2). Requires `make openocd`; never halts a core.

Margin = (T2 falling edge) - (WAIT rising edge). Positive: the read took no
wait state. All inputs pass the same PIO synchronizer, so relative timing is
exact to one sample (one clk_sys period).
"""
import argparse
import json
import statistics
import time
from pathlib import Path

from measure_frame_budget import Probe, ROOT, symbol

DMA = 0x50000000
PIO1 = 0x50300000
# Bits of a GPIO16..47 sample.
CLK, WAIT, M1, IORQ, MREQ, RD, WR, MARK = 8, 10, 11, 12, 13, 14, 15, 23

def bit(sample, n): return (sample >> n) & 1

def arm_and_read(probe, elf, div=2):
    buffer = symbol(elf, 'bus_capture_samples')
    dma = probe.read(symbol(elf, 'bus_capture_dma'))[0]
    sm = probe.read(symbol(elf, 'bus_capture_sm'))[0]
    assert 0 <= dma < 16 and 0 <= sm < 4, 'Not a Z80_BUS_CAPTURE build'
    channel = DMA + dma * 0x40
    probe.write(PIO1 + 0x3000, 1 << sm)                  # CTRL clear alias: disable SM
    shiftctrl = PIO1 + 0xc8 + sm * 0x18 + 8
    value = probe.read(shiftctrl)[0]
    probe.write(shiftctrl, value & ~(1 << 31))           # FJOIN_RX toggle clears FIFOs
    probe.write(shiftctrl, value)
    probe.write(PIO1 + 0xc8 + sm * 0x18, div << 16)      # CLKDIV: DMA cannot sustain one word per clk_sys
    probe.write(channel + 0x4, buffer)                   # WRITE_ADDR
    probe.write(channel + 0x8, 8192)                     # TRANS_COUNT
    ctrl = probe.read(channel + 0x10)[0]                 # CTRL (no trigger alias)
    probe.write(channel + 0xc, ctrl | 1)                 # CTRL_TRIG: EN, starts the channel
    probe.write(PIO1 + 0x2000, (1 << sm) | (1 << (sm + 4)) | (1 << (sm + 8)))  # restart, clock restart, enable
    time.sleep(0.05)
    assert probe.read(channel + 0x8)[0] & 0x0fffffff == 0, 'Capture did not complete'
    probe.write(PIO1 + 0x3000, 1 << sm)
    return probe.read(buffer, 8192)

def analyze(samples, ns_per_sample, t_samples):
    falls = [i for i in range(1, len(samples))
             if bit(samples[i-1], CLK) and not bit(samples[i], CLK)]
    reads = []
    for i in range(1, len(samples) - 2 * t_samples):
        if not (bit(samples[i-1], RD) and not bit(samples[i], RD)): continue
        s = samples[i + 2]
        if bit(s, MREQ): continue                         # I/O read
        t1 = max((f for f in falls if f <= i), default=None)
        if t1 is None or i - t1 > t_samples // 2: continue
        t2 = min((f for f in falls if f > t1 + t_samples // 2), default=None)
        if t2 is None: continue
        rise = next((j for j in range(i, len(samples)) if bit(samples[j], WAIT) and
                     not bit(samples[j-1], WAIT)), None)
        if rise is None: continue
        waited = not bit(samples[t2], WAIT)
        # GPIO39 marker: high from the M33's request read to its reply write.
        fall = next((j for j in range(i, rise + 1) if bit(samples[j-1], MARK) and
                     not bit(samples[j], MARK)), None)
        up = None if fall is None else next((j for j in range(fall, i, -1) if bit(samples[j], MARK) and
                                              not bit(samples[j-1], MARK)), None)
        page = (s & 0xff) >> 6
        reads.append(dict(kind='fetch' if not bit(s, M1) else 'read', page=page,
                          rd_to_wait_ns=(rise - i) * ns_per_sample,
                          margin_ns=(t2 - rise) * ns_per_sample, waited=waited,
                          rd_to_m33_ns=None if up is None else (up - i) * ns_per_sample,
                          m33_ns=None if up is None else (fall - up) * ns_per_sample,
                          reply_to_wait_ns=None if fall is None else (rise - fall) * ns_per_sample))
    return reads

def report(reads):
    out = {}
    for name, sel in (('all', lambda r: True), ('fetch', lambda r: r['kind'] == 'fetch'),
                      ('read', lambda r: r['kind'] == 'read'), ('rom page 0', lambda r: r['page'] == 0),
                      ('ram pages 1-3', lambda r: r['page'] != 0)):
        group = [r for r in reads if sel(r)]
        if not group: continue
        lat = sorted(r['rd_to_wait_ns'] for r in group)
        out[name] = dict(n=len(group), waited=sum(r['waited'] for r in group),
                         rd_to_wait_median_ns=round(statistics.median(lat), 1),
                         rd_to_wait_p90_ns=round(lat[len(lat) * 9 // 10], 1),
                         rd_to_wait_max_ns=round(lat[-1], 1),
                         min_margin_ns=round(min(r['margin_ns'] for r in group), 1))
        for stage in ('rd_to_m33_ns', 'm33_ns', 'reply_to_wait_ns'):
            values = sorted(r[stage] for r in group if r.get(stage) is not None)
            if values:
                out[name][stage] = dict(median=round(statistics.median(values), 1),
                                        p90=round(values[len(values) * 9 // 10], 1),
                                        max=round(values[-1], 1), n=len(values))
    return out

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--elf', type=Path, default=ROOT / 'derived/drv_cap/rp2350_driver.elf')
    parser.add_argument('--z80-hz', type=int, default=4000000)
    parser.add_argument('--sys-hz', type=int, default=300000000)
    parser.add_argument('--captures', type=int, default=10)
    parser.add_argument('--div', type=int, default=2, help='Sampler clock divider (1 overruns the DMA)')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    probe = Probe()
    ns = 1e9 * args.div / args.sys_hz
    t_samples = args.sys_hz // args.div // args.z80_hz
    reads = []
    for _ in range(args.captures):
        samples = arm_and_read(probe, args.elf, args.div)
        falls = [i for i in range(1, len(samples)) if bit(samples[i-1], CLK) and not bit(samples[i], CLK)]
        period = statistics.median(b - a for a, b in zip(falls, falls[1:]))
        assert abs(period - args.sys_hz / args.div / args.z80_hz) <= 1, f'Sampler dropped samples: CLK period {period}'
        reads += analyze(samples, ns, t_samples)
    result = report(reads)
    print(json.dumps(result, indent=2))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(dict(summary=result, reads=reads), indent=1))

if __name__ == '__main__':
    main()
