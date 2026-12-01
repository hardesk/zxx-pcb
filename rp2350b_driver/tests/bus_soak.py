#!/usr/bin/env python3
"""Soak the RZ80 <-> RP2350 bus while you move the wires; count every bad byte.

Two tests, both against the flashed production firmware through `make openocd`
(never flashes or halts an RP core):

  soak   A Z80 program pages each RAM bank 0,1,3,4,6,7 in at C000 with a real
         OUT 7FFD, fills it with a pattern that changes with bank and pass,
         reads it back, then sums ROM 0 and ROM 1 (paged by OUT 7FFD, 10h).
         The host polls its counters live. A pass at 4 MHz takes ~3 s.
         Errors show which bank, address and bits went wrong; a counter that
         stops moving means the Z80 crashed (the test reloads and continues).
  boot   Resets the real machine N times and checks that the 128K editor
         reaches its menu: 50 Hz interrupts running and the same screen as
         most boots (crashes into ROM 1, half-drawn screens and garbage fail).

Both reset the Spectrum; the soak restores the normal menu when it ends.
Close the keyboard window first (the reset key is sent on its channel).

  python3 tests/bus_soak.py soak --seconds 120
  python3 tests/bus_soak.py boot --cycles 20
"""
import argparse
from collections import Counter
import hashlib
from pathlib import Path
import socket
import sys
import time

from measure_frame_budget import Probe, ROOT, symbol
from run_bus_benchmarks import check_firmware, write_bytes
import re
import subprocess

sys.path.insert(0, str(ROOT/'tools'))
from zx_keyboard import packet

STATUS = 0x3000 # Status block at Z80 B000 (bank 2, offset 3000h).
# B000 passes, B002 bank marker, B003 pass seed, B004 RAM errors,
# B006 bank/address/expected/got of the latest RAM error, B00C ROM sum delta,
# B010 ROM errors, B020/B022 expected ROM 0/1 sums (written by the host).
BANKS = (0, 1, 3, 4, 6, 7) # 2 holds this program; 5 is the screen.

def assemble():
    code = bytearray(); labels = {}; fixups = []
    def emit(*values): code.extend(values)
    def label(name): labels[name] = len(code)
    def rel(op, target): emit(op, 0); fixups.append((len(code)-1, target, True))
    def abs16(op, target): emit(op, 0, 0); fixups.append((len(code)-2, target, False))
    pattern = (0x7d, 0xac, 0xab, 0x82) # LD A,L; XOR H; XOR E; ADD A,D.
    emit(0xf3, 0x31, 0xf0, 0xbf) # DI; LD SP,BFF0.
    label('main'); emit(0xdd, 0x21); fixups.append((len(code), 'banks', False)); emit(0, 0) # LD IX,banks.
    label('bankloop')
    emit(0xdd, 0x7e, 0x00, 0xfe, 0xff); rel(0x28, 'romtest') # LD A,(IX); CP FF; JR Z.
    emit(0x32, 0x02, 0xb0, 0x57) # LD (B002),A; LD D,A.
    emit(0x01, 0xfd, 0x7f, 0xed, 0x79) # LD BC,7FFD; OUT (C),A: ROM 0, bank D.
    emit(0x3a, 0x03, 0xb0, 0x5f, 0x21, 0x00, 0xc0) # LD A,(B003); LD E,A; LD HL,C000.
    label('wloop'); emit(*pattern, 0x77, 0x23, 0x7c, 0xb7); rel(0x20, 'wloop') # LD (HL),A; INC HL; until H=0.
    emit(0x21, 0x00, 0xc0)
    label('rloop'); emit(*pattern, 0xbe); rel(0x20, 'ramerr') # CP (HL).
    label('rnext'); emit(0x23, 0x7c, 0xb7); rel(0x20, 'rloop')
    emit(0xdd, 0x23); rel(0x18, 'bankloop') # INC IX; JR bankloop.
    label('ramerr')
    emit(0x32, 0x09, 0xb0, 0x7e, 0x32, 0x0a, 0xb0) # Expected; re-read got.
    emit(0x22, 0x07, 0xb0, 0x7a, 0x32, 0x06, 0xb0) # Address; bank.
    emit(0xe5, 0x2a, 0x04, 0xb0, 0x23, 0x22, 0x04, 0xb0, 0xe1) # ++(B004).
    rel(0x18, 'rnext')
    label('romtest')
    emit(0x3e, 0xf0, 0x32, 0x02, 0xb0) # Marker F0: ROM 0.
    emit(0xed, 0x5b, 0x20, 0xb0, 0x3e, 0x00); abs16(0xcd, 'romcheck')
    emit(0x3e, 0xf1, 0x32, 0x02, 0xb0) # Marker F1: ROM 1.
    emit(0xed, 0x5b, 0x22, 0xb0, 0x3e, 0x10); abs16(0xcd, 'romcheck')
    emit(0x2a, 0x00, 0xb0, 0x23, 0x22, 0x00, 0xb0) # ++passes.
    emit(0x21, 0x03, 0xb0, 0x34); abs16(0xc3, 'main') # ++seed.
    label('romcheck') # A = 7FFD value, DE = expected 16-bit byte sum.
    emit(0x01, 0xfd, 0x7f, 0xed, 0x79, 0x21, 0, 0, 0x01, 0, 0)
    label('rs'); emit(0x0a, 0x85, 0x6f, 0x30, 0x01, 0x24, 0x03, 0x78, 0xfe, 0x40); rel(0x20, 'rs')
    emit(0xb7, 0xed, 0x52, 0xc8) # OR A; SBC HL,DE; RET Z.
    emit(0x22, 0x0c, 0xb0, 0x2a, 0x10, 0xb0, 0x23, 0x22, 0x10, 0xb0, 0xc9)
    label('banks'); emit(*BANKS, 0xff)
    for offset, target, relative in fixups:
        if relative:
            value = labels[target] - offset - 1
            assert -128 <= value <= 127, target
            code[offset] = value & 255
        else: code[offset:offset+2] = (0x8000 + labels[target]).to_bytes(2, 'little')
    return bytes(code)

def layout(elf):
    expressions = ['display_screen', 'm_read_pages', 'm_ram_pages', 'm_fast_reads',
                   'm_ram_banks', 'm_roms', 'm_paging']
    command = ['arm-none-eabi-gdb', '-batch', str(elf)]
    for name in expressions:
        command += ['-ex', f'p/x (unsigned long)&((Rp2350ZxEnv*)0)->{name}']
    values = re.findall(r'\$\d+ = (0x[0-9a-f]+)', subprocess.check_output(command, text=True))
    assert len(values) == len(expressions), 'Could not resolve firmware layout from DWARF'
    return dict(zip(expressions, (int(v, 16) for v in values)))

class Machine:
    def __init__(self, elf):
        self.probe = Probe(); self.elf = elf
        check_firmware(self.probe, elf)
        self.off = layout(elf)
        self.env = self.probe.read(symbol(elf, '(anonymous namespace)::core1_screen'))[0] - self.off['display_screen']
        self.ram = self.probe.read(self.env + self.off['m_ram_pages'], 4)
        assert all(0x20000000 <= p < 0x20080000-16384 for p in self.ram), 'Invalid RAM-page layout'
        self.fast_reads = self.probe.read(self.env + self.off['m_fast_reads'])[0]
        self.keyboard = socket.create_connection(('localhost', 9091), 3)
        self.keyboard.sendall(packet([])); time.sleep(.2)
    def read(self, address, count, bits=8): return self.probe.read(address, count, bits)
    def paging(self): return self.read(self.env + self.off['m_paging'], 1)[0]
    def hold(self, running):
        # SIO GPIO_OUT_SET/CLR on RP2350; RESET is GPIO25, active low.
        self.probe.write(0xd0000018 if running else 0xd0000020, 1 << 25)
    def firmware_reset(self):
        """The F10 path: the firmware resets RZ80 and every mapping (reset_machine)."""
        self.keyboard.sendall(packet([0x10b])); time.sleep(.1); self.keyboard.sendall(packet([]))
    def map_page0(self, pointer):
        p = self.probe
        p.write(self.env + self.off['m_read_pages'], pointer)
        blocks = ' '.join(str(pointer + 256*i) for i in range(64))
        for half in (0, 1024): # Fetch and data-read tables (update_fast_pages).
            p.command(f'write_memory {self.fast_reads+half:#x} 32 {{{blocks}}}')

def rom_sum(data): return sum(data) & 0xffff

def soak(m, seconds):
    roms = m.read(m.env + m.off['m_roms'], 2, 32)
    expected = [rom_sum(bytes(m.read(r, 16384))) for r in roms]
    code = assemble()
    saved_page0 = bytes(m.read(m.ram[0], 16384))
    read0 = m.read(m.env + m.off['m_read_pages'], 1, 32)[0]
    def start():
        # Clean mapping first (paging unlocked, no TR-DOS), then hold RZ80
        # and boot from a JP 8000h stub in the RAM under ROM 0.
        m.firmware_reset(); time.sleep(.4)
        m.hold(False); time.sleep(.02)
        assert m.paging() & 0x20 == 0, '7FFD still locked after reset'
        write_bytes(m.probe, m.ram[0], bytes((0xc3, 0x00, 0x80)) + bytes(16381))
        m.map_page0(m.ram[0])
        write_bytes(m.probe, m.ram[2], code)
        status = bytearray(64)
        status[0x20:0x24] = expected[0].to_bytes(2, 'little') + expected[1].to_bytes(2, 'little')
        write_bytes(m.probe, m.ram[2] + STATUS, bytes(status))
        m.hold(True)
    print(f'Expected sums: ROM 0 {expected[0]:#06x}, ROM 1 {expected[1]:#06x}. '
          f'Move the wires now; Ctrl-C stops early.', flush=True)
    totals = dict(passes=0, ram=0, rom=0, crashes=0, overflow=0)
    events = []
    try:
        start(); t0 = time.monotonic(); last_report = t0
        seen = None; moved = t0; ram_seen = rom_seen = 0
        while time.monotonic() - t0 < seconds:
            s = m.read(m.ram[2] + STATUS, 18)
            passes = s[0] | s[1] << 8; ram_err = s[4] | s[5] << 8; rom_err = s[16] | s[17] << 8
            now = time.monotonic()
            if (passes, s[2]) != seen: seen = (passes, s[2]); moved = now
            if ram_err > ram_seen: # Only the latest error's details survive a poll.
                bank, addr, want, got = s[6], s[7] | s[8] << 8, s[9], s[10]
                events.append(f'{now-t0:7.1f}s +{ram_err-ram_seen} RAM errors, latest bank {bank} {addr:#06x}: '
                              f'expected {want:#04x}, re-read {got:#04x} (xor {want ^ got:08b})')
                print('  ' + events[-1], flush=True); ram_seen = ram_err
            if rom_err > rom_seen:
                delta = s[12] | s[13] << 8
                events.append(f'{now-t0:7.1f}s ROM sum off by {delta:#06x}'); print('  ' + events[-1], flush=True)
                rom_seen = rom_err
            if m.read(0x50200008, 1, 32)[0] & 0x000f0000:
                totals['overflow'] += 1; m.probe.write(0x50200008, 0x000f0000)
                events.append(f'{now-t0:7.1f}s PIO0 TX overflow'); print('  ' + events[-1], flush=True)
            if now - moved > 10:
                totals['crashes'] += 1
                events.append(f'{now-t0:7.1f}s Z80 stopped (pass {passes}, marker {s[2]:#04x}); restarting')
                print('  ' + events[-1], flush=True)
                totals['passes'] += passes; totals['ram'] += ram_err; totals['rom'] += rom_err
                ram_seen = rom_seen = 0; start(); seen = None; moved = time.monotonic()
                continue
            if now - last_report >= 5:
                last_report = now
                print(f'{now-t0:7.1f}s  passes {totals["passes"]+passes:4d}  RAM errors {totals["ram"]+ram_err:5d}  '
                      f'ROM errors {totals["rom"]+rom_err:4d}  crashes {totals["crashes"]}', flush=True)
            time.sleep(.2)
        s = m.read(m.ram[2] + STATUS, 18)
        totals['passes'] += s[0] | s[1] << 8; totals['ram'] += s[4] | s[5] << 8; totals['rom'] += s[16] | s[17] << 8
    except KeyboardInterrupt:
        s = m.read(m.ram[2] + STATUS, 18)
        totals['passes'] += s[0] | s[1] << 8; totals['ram'] += s[4] | s[5] << 8; totals['rom'] += s[16] | s[17] << 8
    finally:
        m.hold(False); time.sleep(.02)
        write_bytes(m.probe, m.ram[0], saved_page0)
        m.map_page0(read0); m.hold(True); m.firmware_reset()
    bytes_checked = totals['passes'] * len(BANKS) * 16384
    print(f'\n{totals["passes"]} passes ({bytes_checked/1e6:.1f} MB written and verified, plus ROM sums): '
          f'{totals["ram"]} RAM errors, {totals["rom"]} ROM errors, {totals["crashes"]} crashes, '
          f'{totals["overflow"]} PIO overflows. Normal menu restarted.')
    return not (totals['ram'] or totals['rom'] or totals['crashes'] or totals['overflow'])

def boot(m, cycles):
    """A boot passes if the 128K ROM paged in, FRAMES (5C78) ticks at 50 Hz and
    the screen matches the one most boots end with (the menu; no stored image,
    so any ROM build works). An out-of-step bus boots to the same garbage every
    time, but its machine is dead: FRAMES stops."""
    bank5 = m.read(m.env + m.off['m_ram_banks'], 8, 32)[5]
    def frames(): return int.from_bytes(bytes(m.read(bank5 + 0x1c78, 3)), 'little')
    results = []
    for cycle in range(1, cycles + 1):
        m.firmware_reset(); time.sleep(2.5)
        rom_ok = any(not m.paging() & 0x10 for _ in range(40))
        f0 = frames(); time.sleep(.5); alive = 15 <= frames() - f0 <= 35
        screen = hashlib.sha1(bytes(m.read(bank5, 6912))).hexdigest()[:8]
        results.append((rom_ok, alive, screen))
        print(f'boot {cycle:3d}: ROM {"ok" if rom_ok else "stuck in ROM 1"}, '
              f'{"alive" if alive else "NO 50 Hz FRAMES"}, screen {screen}', flush=True)
    menu = Counter(s for _, alive, s in results if alive).most_common(1)
    menu = menu[0][0] if menu else None
    bad = [i for i, (rom_ok, alive, s) in enumerate(results, 1) if not (rom_ok and alive and s == menu)]
    print(f'\n{cycles - len(bad)}/{cycles} boots reached the menu (screen {menu}).'
          + (f' Failed: {", ".join(map(str, bad))}.' if bad else ''))
    return not bad

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('test', choices=('soak', 'boot'))
    parser.add_argument('--seconds', type=float, default=60, help='soak duration (default 60)')
    parser.add_argument('--cycles', type=int, default=10, help='boot resets (default 10)')
    parser.add_argument('--elf', type=Path, default=ROOT/'derived/drv_rel/rp2350_driver.elf')
    args = parser.parse_args(); m = Machine(args.elf)
    ok = soak(m, args.seconds) if args.test == 'soak' else boot(m, args.cycles)
    sys.exit(0 if ok else 1)

if __name__ == '__main__': main()
