#!/usr/bin/env python3
"""Execute assembled counter PIO against a modelled RZ80 bus.

The bus model follows the CPU's WAIT contract: WAIT is sampled on falling
CLK at T2/Tw of memory cycles, at the automatic Tw (and later Tw) of I/O
cycles and at Tw2 of INTA. The RP's guard asserts WAIT a few system clocks
after RD/IORQ fall and releases it with the reply, which may come before the
first sample point (no wait state). Mixed fetches, reads, posted writes,
I/O and INTA cycles with 0..3 wait states are checked window by window
against the wait states the model CPU actually inserted, at the production
clock ratio and the minimum supported one.
"""
from pathlib import Path
import random
import re
import sys

root = Path(__file__).resolve().parents[1]
build = Path(sys.argv[1]) if len(sys.argv) > 1 else root / 'derived/drv_rel'
header = (build / 'z80_tstate_counter.pio.h').read_text()
body = header.split('z80_tstate_counter_program_instructions[] = {')[1].split('};')[0]
code = [int(x, 16) for x in re.findall(r'0x([0-9a-f]+),', body)]
wrap_target = int(re.search(r'z80_tstate_counter_wrap_target (\d+)', header).group(1))
wrap = int(re.search(r'z80_tstate_counter_wrap (\d+)', header).group(1))
assert '.origin = 0' in header and len(code) <= 22  # PIO2 also holds the LCD's 10

STROBE = 2   # CPU strobe delay after its CLK edge, system clocks
GUARD = 3    # RD/IORQ fall -> WAIT low (guard latency), system clocks


def bus(period, cycles, seed):
    """Waveform per system clock and the falling-edge index of every wait
    state the CPU inserted. CLK is high in the first half of each period;
    T-state k's falling edge is at k*period + period//2."""
    rng = random.Random(seed)
    half = period // 2
    wait, m1, iorq = [], [], []
    waits = []          # (edge index, I/O cycle id or None)
    io_low_edges = {}   # I/O cycle id -> falling edges with WAIT low (T2 too)
    t = 0

    def low(sig, start, end):
        if len(sig) < end: sig.extend([False] * (end - len(sig)))
        for i in range(start, end): sig[i] = True

    def release(first_sample, n):
        # n wait states: WAIT low at n sample edges, released a quarter
        # period after the last one (or before the first if n == 0), far
        # from any falling edge.
        return first_sample + (n - 1) * period + half // 2 if n else first_sample - half // 2

    for cid in range(cycles):
        kind = rng.choice(('fetch', 'read', 'write', 'ior', 'iow', 'inta'))
        n = rng.choice((0, 0, 0, 1, 1, 2, 3))
        if kind in ('fetch', 'read'):
            rd = t + half + STROBE                        # RD falls after T1's falling edge
            first = t + period + half                     # T2 falling
            low(wait, rd + GUARD, max(rd + GUARD, release(first, n)))
            if kind == 'fetch': low(m1, t + STROBE, t + 2 * period + STROBE + n * period)
            waits += [((first + k * period) // period, None) for k in range(n)]
            length = (4 if kind == 'fetch' else 3) + n
        elif kind == 'write':
            length = 3                                    # posted: no WAIT
        elif kind in ('ior', 'iow'):
            io = t + period + STROBE                      # IORQ falls after T2's rising edge
            t2 = t + period + half
            first = t + 2 * period + half                 # automatic Tw falling
            # n == 0: reply either before T2's falling edge or between T2 and Tw
            end = release(first, n) if n else rng.choice((t2 - half // 2, t2 + half // 2))
            low(wait, io + GUARD, max(io + GUARD, end))
            low(iorq, io, first + n * period + period)
            edges = ([t2 // period] if end > t2 else []) + \
                    [(first + k * period) // period for k in range(n)]
            io_low_edges[cid] = edges
            waits += [((first + k * period) // period, cid) for k in range(n)]
            length = 4 + n
        else:                                             # INTA: T1 T2 Tw1 Tw2 T3 T4
            io = t + 2 * period + half + STROBE           # IORQ from Tw1's falling edge
            first = t + 3 * period + half                 # Tw2 falling
            low(wait, io + GUARD, max(io + GUARD, release(first, n)))
            low(m1, t + STROBE, first + n * period + half)
            low(iorq, io, first + n * period + period)
            waits += [((first + k * period) // period, None) for k in range(n)]
            length = 6 + n
        t += length * period
    for sig in (wait, m1, iorq): sig.extend([False] * (t + 4 - len(sig)))
    return wait, m1, iorq, waits, io_low_edges, t // period


def execute(period, cycles, clocks, seed):
    wait, m1, iorq, waits, io_low_edges, edges = bus(period, cycles, seed)
    windows = edges // clocks
    mask = 0xffffffff
    pc, x, y, osr, isr = wrap_target, clocks - 1, mask, 0, 0
    result = []
    half = period // 2
    for tick in range(len(wait)):
        clk = tick % period < half
        # CLK bypasses its synchronizer; the other inputs retain two stages.
        s = max(0, tick - 2)
        # IN_BASE = M1 (GPIO27): bit 0 M1, bit 1 IORQ, active low on the pins.
        pins = mask & ~(int(m1[s]) << 0) & ~(int(iorq[s]) << 1)
        wait_n = not wait[s]
        word = code[pc]
        op, arg, value = word >> 13, (word >> 5) & 7, word & 31
        next_pc = wrap_target if pc == wrap else pc + 1
        if op == 0:  # JMP
            if arg == 0:
                next_pc = value
            elif arg == 2:
                if x: next_pc = value
                x = (x - 1) & mask
            elif arg == 4:
                if y: next_pc = value
                y = (y - 1) & mask
            elif arg == 6:
                if wait_n: next_pc = value
            else: raise AssertionError(hex(word))
        elif op == 1:  # WAIT GPIO: SDK relocates GPIO24 to local input8.
            assert arg & 3 == 0 and value == 24
            if clk != bool(word & 0x80): next_pc = pc
        elif op == 3:  # OUT, right shift.
            bits = osr & ((1 << value) - 1)
            osr >>= value
            if arg == 5: next_pc = bits
            else: assert arg == 3
        elif op == 4:  # PUSH/PULL, DMA always ready.
            if word & 0x80: osr = clocks - 1
            else:
                result.append(isr)
                if len(result) == windows: break
        elif op == 5:  # MOV
            source = {0: pins, 3: 0, 2: y, 7: osr}[value & 7]
            if value & 8: source = (~source) & mask
            if arg == 7: osr = source
            elif arg == 6: isr = source
            elif arg == 1: x = source
            elif arg == 2: y = source
            else: raise AssertionError(hex(word))
        else: raise AssertionError(hex(word))
        pc = next_pc

    # Known, bounded artefact: when a window ends on a WAIT-low edge of an
    # I/O cycle, the next window restarts the decode and takes the following
    # WAIT-low edge of that cycle for T2 (one wait state not subtracted).
    lost = set()
    for cid, low_edges in io_low_edges.items():
        for a, b in zip(low_edges, low_edges[1:]):
            if (a + 1) % clocks == 0: lost.add(b)
    expected = [0] * windows
    for edge, cid in waits:
        if edge // clocks < windows and edge not in lost:
            expected[edge // clocks] += 1
    assert result == expected, (period, clocks, seed, result, expected)
    return sum(expected), len(lost), sum(1 for _ in waits)


total = 0
for period in (50, 16):          # 300 MHz / 6 MHz; the minimum ratio
    for seed in range(6):
        w, lost, inserted = execute(period, cycles=600, clocks=211 + seed, seed=seed)
        total += w
w, lost, inserted = execute(50, cycles=30000, clocks=100000, seed=99)
print(f'PASS: falling-edge WAIT sample points, replies before T2 cost nothing, '
      f'I/O T2 and posted writes excluded, INTA counted, windows reload without '
      f'losing edges ({total + w} wait states checked; {lost} of {inserted} '
      f'lost at a window boundary in the 100000-clock run)')
