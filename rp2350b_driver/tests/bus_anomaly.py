#!/usr/bin/env python3
"""Run bus_soak.py's soak program on the ZX_BUS_ANOMALY firmware and show which
bus requests went wrong, as the RP saw them (bus_anomaly.hpp).

Build and flash the checker (a separate build; production is untouched):

  cmake -S . -B derived/drv_anomaly -DZX_BUS_ANOMALY=ON
  cmake --build derived/drv_anomaly
  make flash BUILD_DIR=derived/drv_anomaly
  make openocd                                  # other terminal
  python3 tests/bus_anomaly.py --seconds 60

Address anomalies: requests outside the program's ranges, and ROM-sum reads
that do not step 0, 1, 2, ... (the xor against the expected address names the
bit). Data check: the RP's sum of the ROM bytes it served on each 0..3FFF
sweep. A correct RP sum while the Z80 reports a ROM error means the bytes went
wrong between the RP and the CPU (data lines RP -> FPGA, or reply timing).
"""
import argparse
from pathlib import Path
import time

from bus_soak import BANKS, STATUS, Machine, assemble, rom_sum
from measure_frame_budget import ROOT, symbol
from run_bus_benchmarks import write_bytes

# BusAnomalyLog layout (bus_anomaly.hpp)
ENABLE, GENERATION, REQUESTS, COUNT, SWEEPS = 4, 8, 12, 16, 20
RAW, AT, PREV, SUMS = 24, 24 + 1024, 24 + 2048, 24 + 2048 + 512
HEAD = SUMS + 128
HEAD_SERVED = HEAD + 4 * 16384


def decode(raw):
    addr, data = (raw >> 8) & 0xffff, raw & 0xff
    flags = [name for name, bit in (('M1', 27), ('IORQ', 28), ('MREQ', 29), ('RD', 30), ('WR', 31))
             if not raw >> bit & 1]
    return addr, data, '+'.join(flags) or 'none'


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--seconds', type=float, default=60)
    p.add_argument('--head', type=int, default=0, help='print the first N requests of the first run')
    p.add_argument('--elf', type=Path, default=ROOT/'derived/drv_anomaly/rp2350_driver.elf')
    a = p.parse_args()
    m = Machine(a.elf)
    log = symbol(a.elf, 'bus_anomaly')
    assert m.probe.read(log)[0] == 0x4d4e4142, 'Flashed firmware has no bus_anomaly log (build with ZX_BUS_ANOMALY=ON)'
    roms = m.read(m.env + m.off['m_roms'], 2, 32)
    expected = [rom_sum(bytes(m.read(r, 16384))) for r in roms]
    code = assemble()
    saved_page0 = bytes(m.read(m.ram[0], 16384))
    read0 = m.read(m.env + m.off['m_read_pages'], 1, 32)[0]
    anomalies, sums = [], []
    totals = dict(passes=0, rom=0, ram=0, crashes=0, requests=0)

    def collect():
        n, sweeps, requests = m.probe.read(log + COUNT)[0], m.probe.read(log + SWEEPS)[0], m.probe.read(log + REQUESTS)[0]
        k = min(n, 256)
        if k:
            raws, ats, prevs = m.probe.read(log + RAW, k), m.probe.read(log + AT, k), m.probe.read(log + PREV, k, 16)
            anomalies.extend(zip(raws, ats, prevs))
        j = min(sweeps, 32)
        ring = m.probe.read(log + SUMS, 32)
        sums.extend(ring[(sweeps - j + i) & 31] for i in range(j))
        totals['requests'] += requests
        return n

    def start():
        m.firmware_reset(); time.sleep(.4)
        m.hold(False); time.sleep(.02)
        write_bytes(m.probe, m.ram[0], bytes((0xc3, 0x00, 0x80)) + bytes(16381))
        m.map_page0(m.ram[0])
        write_bytes(m.probe, m.ram[2], code)
        status = bytearray(64)
        status[0x20:0x24] = expected[0].to_bytes(2, 'little') + expected[1].to_bytes(2, 'little')
        write_bytes(m.probe, m.ram[2] + STATUS, bytes(status))
        m.probe.write(log + ENABLE, 0)
        m.probe.write(log + GENERATION, m.probe.read(log + GENERATION)[0] + 1)
        for field in (REQUESTS, COUNT, SWEEPS):
            m.probe.write(log + field, 0)
        m.probe.write(log + ENABLE, 1)
        m.hold(True)

    def tally():
        s = m.read(m.ram[2] + STATUS, 18)
        totals['passes'] += s[0] | s[1] << 8; totals['ram'] += s[4] | s[5] << 8; totals['rom'] += s[16] | s[17] << 8

    print(f'Expected ROM sums: ROM 0 {expected[0]:#06x}, ROM 1 {expected[1]:#06x}', flush=True)
    try:
        start(); t0 = last = moved = time.monotonic(); seen = None
        if a.head:
            time.sleep(1)
            n = min(a.head, 1024)
            raws, served = m.probe.read(log + HEAD, n), m.probe.read(log + HEAD_SERVED, n, 8)
            print(f'First {n} requests after release:')
            for i, (raw, value) in enumerate(zip(raws, served)):
                addr, data, flags = decode(raw)
                shown = f'served {value:02x}' if 'RD' in flags else f'data {data:02x}'
                print(f'  {i:4d} {flags:12s} {addr:04x} {shown}')
        while time.monotonic() - t0 < a.seconds:
            s = m.read(m.ram[2] + STATUS, 18)
            now = time.monotonic()
            if (s[0], s[1], s[2]) != seen: seen = (s[0], s[1], s[2]); moved = now
            if now - moved > 10:
                tally(); collect(); totals['crashes'] += 1
                print(f'{now-t0:6.1f}s Z80 stopped (marker {s[2]:#04x}); restarting', flush=True)
                m.hold(False); m.probe.write(log + ENABLE, 0); start(); seen = None; moved = time.monotonic()
                continue
            if now - last >= 5:
                last = now
                print(f'{now-t0:6.1f}s passes {s[0] | s[1] << 8}  ROM errors {s[16] | s[17] << 8}  '
                      f'RAM errors {s[4] | s[5] << 8}  anomalies {m.probe.read(log + COUNT)[0]}  '
                      f'sweeps {m.probe.read(log + SWEEPS)[0]}', flush=True)
            time.sleep(.2)
        m.hold(False); m.probe.write(log + ENABLE, 0)
        tally(); collect()
    finally:
        m.hold(False); m.probe.write(log + ENABLE, 0); time.sleep(.02)
        write_bytes(m.probe, m.ram[0], saved_page0)
        m.map_page0(read0); m.hold(True); m.firmware_reset()

    print(f'\nZ80 view: {totals["passes"]} passes, {totals["rom"]} ROM sum errors, {totals["ram"]} RAM errors, '
          f'{totals["crashes"]} crashes; {totals["requests"]} requests checked by the RP.')
    good = bad = partial = 0
    for v in sums:
        total, rom, full = v & 0xffff, 1 if (v >> 16) & 0x10 else 0, v >> 24 & 1
        if not full: partial += 1
        elif total == expected[rom]: good += 1
        else: bad += 1
    print(f'RP view of served ROM bytes: {good} sweeps summed right, {bad} wrong, {partial} incomplete '
          f'(of the last {len(sums)}; up to 32 kept per run).')
    print(f'{len(anomalies)} address anomalies logged:')
    for raw, at, prev in anomalies[:60]:
        addr, data, flags = decode(raw)
        line = f'  req {at:9d}  {flags:12s} addr {addr:04x} data {data:02x}'
        if flags == 'MREQ+RD' and prev != 0xffff:  # a data read, possibly a ROM-sum read gone astray
            want = (prev + 1) & 0xffff
            line += f'   after {prev:04x}: expected {want:04x}, xor {addr ^ want:016b}'
        print(line)


if __name__ == '__main__':
    main()
