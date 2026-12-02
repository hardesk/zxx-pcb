#!/usr/bin/env python3
"""Test BUSREQ/BUSACK with a DMA device on the RP (bus_dma.hpp).

The firmware's DMA device takes the bus every so often, fills a 256-byte
block at A000h with a new value while the Z80 is off the bus, and checks
the bus around it. A Z80 program checks the other side:

  - the block is never half-written (the Z80 never runs during a transfer),
  - a 256-byte pattern at 9000h written and read back between grants,
  - INT (50 Hz frame interrupt, IM 1) and NMI handlers count what they take.

Scenarios (each --seconds long):
  basic   grants of 2..20 us; the device also drives A, D and the strobes
          itself and reads them back (the RZ80 must float them)
  wait    every other grant is requested while a read is held in WAIT;
          BUSACK must not come until that M-cycle ends
  nmi     an NMI pulse inside every grant: taken once each, after release
  int     grants of 10..60 us: INT pulses the Z80 hardly sees outside a
          grant are lost (INT is level-sampled at instruction ends).
          (Every scenario traces INT frames on the RP: a frame without an
          INTA cycle is an error unless the Z80 had the bus for under 6 us of
          the pulse. With NMIs a pulse inside the NMI handler is lost too, and
          after a reset the Z80 runs with DI, so those two only report.)
  reset   every 4th grant resets the Z80 with BUSREQ held: it must grant again
          and restart at 0000h

Build and flash (a separate build; production is untouched):

  cmake -S . -B derived/drv_dma -DZX_BUS_DMA=ON -DZ80_CLOCK_HZ=4000000
  cmake --build derived/drv_dma
  make openocd                       # other terminal (or --flash with one running)
  python3 tests/bus_dma.py --flash --seconds 20
"""
import argparse
from pathlib import Path
import socket
import sys
import time

from bus_soak import Machine
from measure_frame_budget import Probe, ROOT, symbol
from run_bus_benchmarks import write_bytes

SYS_HZ, Z80_HZ = 300_000_000, 4_000_000
TIMERAWL = 0x400b0028   # TIMER0, microseconds
STATUS, BLOCK, PATTERN = 0x3000, 0x2000, 0x1000   # offsets in RAM page 2 (8000h)
# Z80 status words at B000: loops, resets, ints, nmis, torn rescans,
# block errors, pattern errors, last block value; B010 block error address,
# B012 pattern error address.
Z_LOOPS, Z_RESETS, Z_INTS, Z_NMIS, Z_TORN, Z_BLOCKERR, Z_PATERR = range(7)

# BusDmaCtl (bus_dma.hpp; offsets checked with gdb ptype /o).
FIELDS = ('magic enable period hold_min_us hold_max_us wait_us events reset_every block '
          'block_len seq grants grant_timeouts release_timeouts early_acks wait_grants '
          'requests_while_pending stray_requests stray_raw contention contention_want '
          'contention_got nmis resets reset_acks_low reset_regrants reset_requests '
          'ints_swallowed ints_tail lat_min lat_max').split()
OFF = {name: 4 * i for i, name in enumerate(FIELDS)}
OFF.update(lat_sum=128, rel_max=136, granted_cycles=144, int_acks=152, nmi_fetches=156, reset_acks_end=160,
           int_frames=1208, int_missed=1212, int_ack_max=1216, int_width=1220, int_miss_frame=1224,
           int_miss_grants=1240, int_miss_n=1304, int_miss_raw=1320, int_miss_tick=2088,
           int_missed_covered=2856)
COUNTERS = FIELDS[FIELDS.index('grants'):] + ['int_acks', 'nmi_fetches', 'reset_acks_end',
                                              'int_frames', 'int_missed', 'int_ack_max', 'int_missed_covered']
DRIVE, NMI, RESET = 1, 2, 4


def assemble():
    code = bytearray(); labels = {}; fixups = []
    def emit(*b): code.extend(b)
    def label(n): labels[n] = len(code)
    def rel(op, t): emit(op, 0); fixups.append((len(code) - 1, t, True))
    def abs16(op, t): emit(op, 0, 0); fixups.append((len(code) - 2, t, False))
    def inc16(addr): emit(0x2a, addr & 255, addr >> 8, 0x23, 0x22, addr & 255, addr >> 8)
    label('main')
    emit(0xf3, 0x31, 0xf0, 0xbf, 0xed, 0x56)          # DI; LD SP,BFF0; IM 1
    inc16(0xb002); emit(0xfb)                          # ++resets; EI
    label('loop')
    label('scan')                                      # the DMA block: all one value
    emit(0x21, 0x00, 0xa0, 0x7e, 0x06, 0x00)           # LD HL,A000; LD A,(HL); LD B,0
    label('sl'); emit(0xbe); rel(0x20, 'mism')         # CP (HL); JR NZ
    emit(0x2c); rel(0x10, 'sl')                        # INC L; DJNZ
    emit(0x32, 0x0e, 0xb0); rel(0x18, 'pat')           # LD (B00E),A
    label('mism')                                      # first byte changed: a grant
    emit(0x4f, 0x3a, 0x00, 0xa0, 0xb9); rel(0x20, 'torn')  # in mid-scan; else an error
    emit(0x22, 0x10, 0xb0); inc16(0xb00a); rel(0x18, 'pat')
    label('torn'); inc16(0xb008); rel(0x18, 'scan')
    label('pat')                                       # 9000..90FF = L xor seed
    emit(0x3a, 0x00, 0xb0, 0x5f, 0x21, 0x00, 0x90)
    label('pw'); emit(0x7d, 0xab, 0x77, 0x2c); rel(0x20, 'pw')
    label('pr'); emit(0x7d, 0xab, 0xbe); rel(0x20, 'perr')
    label('pn'); emit(0x2c); rel(0x20, 'pr')
    inc16(0xb000); abs16(0xc3, 'loop')
    label('perr'); emit(0x22, 0x12, 0xb0, 0xe5); inc16(0xb00c); emit(0xe1); rel(0x18, 'pn')
    label('int'); emit(0xf5, 0xe5); inc16(0xb004); emit(0xe1, 0xf1, 0xfb, 0xed, 0x4d)
    label('nmi'); emit(0xe5); inc16(0xb006); emit(0xe1, 0xed, 0x45)
    for at, t, r in fixups:
        if r:
            v = labels[t] - at - 1; assert -128 <= v <= 127, t; code[at] = v & 255
        else: code[at:at + 2] = (0x8000 + labels[t]).to_bytes(2, 'little')
    page0 = bytearray(16384)
    page0[0:4] = bytes((0xf3, 0xc3, 0x00, 0x80))       # DI; JP 8000
    page0[0x38:0x3b] = bytes((0xc3,)) + (0x8000 + labels['int']).to_bytes(2, 'little')
    page0[0x66:0x69] = bytes((0xc3,)) + (0x8000 + labels['nmi']).to_bytes(2, 'little')
    return bytes(code), bytes(page0)


SCENARIOS = {
    'basic': dict(period=3000, hold_min_us=2, hold_max_us=20, events=DRIVE),
    'wait':  dict(period=3000, hold_min_us=2, hold_max_us=10, wait_us=3, events=DRIVE),
    'nmi':   dict(period=5000, hold_min_us=3, hold_max_us=10, events=NMI),
    'int':   dict(period=1500, hold_min_us=10, hold_max_us=60),
    'reset': dict(period=8000, hold_min_us=3, hold_max_us=10, events=RESET, reset_every=4),
}


def flash(elf):
    p = Probe()
    p.command(f'program {elf} verify reset')   # result goes to OpenOCD's log
    time.sleep(.5)
    time.sleep(1.5)
    p.command('rtt stop; rtt setup 0x20000000 0x40000; rtt start')
    time.sleep(.5)


def decode(raw):
    """A bus request word (GPIO0-31): strobes are active low."""
    kinds = [n for bit, n in ((27, 'M1'), (28, 'IORQ'), (29, 'MREQ'), (30, 'RD'), (31, 'WR')) if not raw >> bit & 1]
    return f'{raw >> 8 & 0xffff:04x} {raw & 0xff:02x} {"+".join(kinds)}'


def show_int_misses(p, ctl, st):
    """INT frames that ended without an INTA cycle, as the firmware traced them."""
    width = p.read(ctl + OFF['int_width'])[0]
    print(f"  INT frames {st['int_frames']}, without INTA {st['int_missed']} "
          f"({st['int_missed_covered']} with the Z80 on the bus under 6 us of the pulse), "
          f"latest INTA {st['int_ack_max'] / 2:.1f} us into the frame (INT low {width / 2:.1f} us)")
    for k in range(min(st['int_missed'], 4)):
        frame = p.read(ctl + OFF['int_miss_frame'] + 4 * k)[0]
        n = p.read(ctl + OFF['int_miss_n'] + 4 * k)[0]
        nreq, ngr, on_bus = n & 255, n >> 8 & 255, n >> 16
        grants = p.read(ctl + OFF['int_miss_grants'] + 16 * k, 4)[:ngr]
        raws = p.read(ctl + OFF['int_miss_raw'] + 192 * k, 48)[:nreq]
        ticks = p.read(ctl + OFF['int_miss_tick'] + 192 * k, 48)[:nreq]
        gtxt = ', '.join(f'{(g & 0xffff) / 2:.1f}..{(g >> 16) / 2:.1f} us' for g in grants) or 'none'
        print(f'  miss {k}: frame {frame}, grants near the pulse: {gtxt}, Z80 on the bus {on_bus / 2:.1f} us '
              f'of the pulse; requests in the first 40 us:')
        for raw, t in zip(raws, ticks):
            print(f'      {t / 2:5.1f} us  {decode(raw)}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('scenarios', nargs='*', default=list(SCENARIOS), help=' '.join(SCENARIOS))
    ap.add_argument('--seconds', type=float, default=20)
    ap.add_argument('--flash', action='store_true', help='flash the DMA build first (and production after)')
    ap.add_argument('--elf', type=Path, default=ROOT/'derived/drv_dma/rp2350_driver.elf')
    ap.add_argument('--production', type=Path, default=ROOT/'derived/drv_rel/rp2350_driver.elf')
    a = ap.parse_args()
    for name in a.scenarios:
        if name not in SCENARIOS: ap.error(f'unknown scenario {name}')
    if a.flash: flash(a.elf)
    m = Machine(a.elf); p = m.probe
    ctl = symbol(a.elf, 'bus_dma')
    assert p.read(ctl)[0] == 0x414d4442, 'Flashed firmware has no DMA device (build with ZX_BUS_DMA=ON)'
    def get(name): return p.read(ctl + OFF[name])[0]
    def get64(name): v = p.read(ctl + OFF[name], 2); return v[0] | v[1] << 32
    def put(name, v): p.write(ctl + OFF[name], v)
    def z80(): return p.read(m.ram[2] + STATUS, 8, 16)
    code, page0 = assemble()
    block_rp = m.ram[2] + BLOCK
    saved0 = bytes(m.read(m.ram[0], 16384))
    read0 = m.read(m.env + m.off['m_read_pages'], 1, 32)[0]

    def start():
        put('enable', 0); time.sleep(.05)
        m.firmware_reset(); time.sleep(.4)
        m.hold(False); time.sleep(.02)
        write_bytes(p, m.ram[0], page0); m.map_page0(m.ram[0])
        write_bytes(p, m.ram[2], code)
        write_bytes(p, m.ram[2] + STATUS, bytes(32))
        write_bytes(p, block_rp, bytes(256))
        m.hold(True); time.sleep(.2)

    failures = []
    try:
        for name in a.scenarios:
            cfg = dict(period=3000, hold_min_us=5, hold_max_us=5, wait_us=0, events=0, reset_every=0)
            cfg.update(SCENARIOS[name])
            start()
            for k, v in cfg.items(): put(k, v)
            put('block', block_rp); put('block_len', 256); put('seq', 0)
            for k in COUNTERS: put(k, 0)
            put('lat_min', 0xffffffff)
            for k in ('lat_sum', 'granted_cycles'): put(k, 0); p.write(ctl + OFF[k] + 4, 0)
            put('rel_max', 0)
            z0 = z80(); t0 = p.read(TIMERAWL)[0]; s0, tail0 = get('ints_swallowed'), get('ints_tail'); a0 = get('int_acks')
            put('enable', 1)
            time.sleep(a.seconds)
            z1 = z80(); t1 = p.read(TIMERAWL)[0]; s1, tail1 = get('ints_swallowed'), get('ints_tail'); a1 = get('int_acks')
            put('enable', 0); time.sleep(.3)   # let NMIs land, pending grants finish
            st = {k: get(k) for k in COUNTERS}; z2 = z80()
            lat_sum, granted = get64('lat_sum'), get64('granted_cycles'); st['rel_max'] = get('rel_max'); st['seq'] = get('seq')
            block = bytes(m.read(block_rp, 256))
            g = st['grants']; plain = g - st['wait_grants']
            print(f'\n== {name}: {cfg}')
            print(f'  grants {g} ({g / a.seconds:.0f}/s, Z80 off the bus {granted / SYS_HZ / a.seconds * 100:.1f}% of the time), '
                  f'Z80 loops {(z2[Z_LOOPS] - z0[Z_LOOPS]) & 0xffff} (mod 65536), torn-scan rescans {z2[Z_TORN]}')
            if plain and st['lat_min'] != 0xffffffff:
                print(f'  BUSREQ->BUSACK {st["lat_min"] * Z80_HZ / SYS_HZ:.1f}..{st["lat_max"] * Z80_HZ / SYS_HZ:.1f} T '
                      f'(mean {lat_sum / max(plain, 1) * Z80_HZ / SYS_HZ:.1f} T), release->BUSACK high max '
                      f'{st["rel_max"] * Z80_HZ / SYS_HZ:.1f} T, requests served while pending {st["requests_while_pending"]}')
            checks = [
                ('grants happened', g > 10),
                ('no grant timeouts', st['grant_timeouts'] == 0),
                ('no release timeouts', st['release_timeouts'] == 0),
                ('no requests while granted', st['stray_requests'] == 0),
                ('Z80 block never half-written', z2[Z_BLOCKERR] == 0),
                ('pattern RAM intact', z2[Z_PATERR] == 0),
                ('block holds the last fill', set(block) == {st['seq'] & 255}),
                ('Z80 kept running', z2[Z_LOOPS] != z0[Z_LOOPS]),
            ]
            if cfg['events'] & DRIVE:
                checks.append(('RZ80 floated A, D and strobes', st['contention'] == 0))
                if st['contention']:
                    print(f'  contention: wanted {st["contention_want"]:08x} got {st["contention_got"]:08x} '
                          f'(xor {st["contention_want"] ^ st["contention_got"]:08x})')
            if cfg['wait_us']:
                print(f'  grants requested inside WAIT {st["wait_grants"]}, BUSACK during WAIT {st["early_acks"]}')
                checks += [('grants requested in WAIT', st['wait_grants'] > 0),
                           ('no BUSACK inside a WAITed cycle', st['early_acks'] == 0)]
            if cfg['events'] & NMI:
                taken = z2[Z_NMIS] - z0[Z_NMIS]
                print(f'  NMIs sent in grants {st["nmis"]}, counted by the Z80 {taken}, fetches at 0066 on the bus {st["nmi_fetches"]}')
                checks.append(('every NMI taken once', taken == st['nmis']))
            ints = (z1[Z_INTS] - z0[Z_INTS]) & 0xffff
            pulses = (t1 - t0) & 0xffffffff
            pulses = round(pulses / 20000)     # 50 Hz
            swallowed, tail = s1 - s0, tail1 - tail0
            print(f'  INT: {pulses} pulses, {swallowed} wholly inside grants, {tail} ending inside one, '
                  f'{ints} counted by the Z80, {a1 - a0} INTA cycles on the bus')
            show_int_misses(p, ctl, st)
            if cfg['events'] & RESET:
                print(f'  resets in grants {st["resets"]}, Z80 restarts {z2[Z_RESETS] - 1}, re-granted after reset '
                      f'{st["reset_regrants"]}, requests before re-grant {st["reset_requests"]}, '
                      f'BUSACK low during RESET {st["reset_acks_low"]}, still low at its end {st["reset_acks_end"]}')
                checks += [('Z80 re-granted after each reset', st['reset_regrants'] == st['resets']),
                           ('Z80 restarted once per reset', z2[Z_RESETS] - 1 == st['resets'])]
            elif not cfg['events'] & NMI:
                # A frame without an INTA is an error unless a grant kept the
                # Z80 off the bus for (nearly) the whole pulse. (After a reset
                # the Z80 runs with DI, and NMI handlers keep IFF1 clear, so
                # those scenarios are not checked.)
                checks.append(('every INT the Z80 could see was taken',
                               st['int_missed'] == st['int_missed_covered'] and st['int_frames'] > 0))
            if st['stray_requests']:
                print(f'  stray request {st["stray_raw"]:08x}')
            for text, ok in checks:
                print(f'  {"ok  " if ok else "FAIL"} {text}')
                if not ok: failures.append(f'{name}: {text}')
    finally:
        put('enable', 0); time.sleep(.1)
        m.hold(False); time.sleep(.02)
        write_bytes(p, m.ram[0], saved0); m.map_page0(read0); m.hold(True); m.firmware_reset()
    print('\n' + ('All scenarios passed.' if not failures else 'FAILED: ' + '; '.join(failures)))
    if a.flash:
        flash(a.production)
        print('Production firmware flashed back.')
    sys.exit(1 if failures else 0)


if __name__ == '__main__': main()
