#!/usr/bin/env python3
"""Analyze run_event_sweep.py captures: decode T-states, machine cycles and
instructions from the GPIO capture and check RESET/INT/NMI behaviour.

Reference behaviour (Zilog UM0080 / Z80 data sheet):
  * INT is sampled at the rising edge of the last T-state of each
    instruction; NMI's falling edge is latched by a flip-flop and the latch is
    sampled at the same point. Both are taken after that instruction.
  * INT acknowledge: M1+IORQ cycle, push PC (high then low), fetch at 0038
    (IM1). NMI: one discarded M1 cycle, push PC, fetch at 0066, 11 T-states.
  * RESET (>= 3 clocks) stops the CPU, makes the bus strobes inactive and,
    after release, starts with an opcode fetch at 0000 with I=R=0 and
    IFF1=IFF2=0; other registers are not cleared.
RZ80's own documentation samples INT/NMI in the clock-high half of the last
T-state (its falling edge); that prediction is reported alongside.
"""
import argparse, bisect, collections, json, re
from pathlib import Path

LOW = dict(CLK=24, RESET=25, WAIT=26, M1=27, IORQ=28, MREQ=29, RD=30, WR=31)
HIGH = dict(INT=16, NMI=17, HALT=20)
TARGET = 0x0201
STACK = 0x9000


class Capture:
    def __init__(self, text):
        self.samples = []
        for m in re.finditer(r'^timing (\d+) ([0-9a-f]{8}) ([0-9a-f]{8})', text, re.M):
            self.samples.append((int(m[1]), int(m[2], 16), int(m[3], 16)))
        h = re.search(r'timing begin hz=(\d+) clocks=(\d+)', text)
        self.ns = int(h[2]) * 1e9 / int(h[1]) if h else 26.667
        self.index = [s[0] for s in self.samples]
        self.edges = collections.defaultdict(list)     # name -> [(sample, new level)]
        prev = None
        for i, low, high in self.samples:
            for name, bit in list(LOW.items()) + list(HIGH.items()):
                word = low if name in LOW else high
                level = (word >> bit) & 1
                if prev is None or level != prev[name]:
                    self.edges[name].append((i, level))
            prev = {n: ((low if n in LOW else high) >> b) & 1 for n, b in list(LOW.items()) + list(HIGH.items())}
        # The firmware ends every case by asserting RESET: drop what follows.
        falls = [i for i, v in self.edges['RESET'] if v == 0 and i > 0]
        rises = [i for i, v in self.edges['RESET'] if v == 1 and i > 0]
        self.end = falls[-1] if falls and not any(r > falls[-1] for r in rises) else 1 << 30
        if self.end < 1 << 30:
            for name in self.edges:
                if name != 'RESET': self.edges[name] = [(i, v) for i, v in self.edges[name] if i < self.end]
            self.edges['RESET'] = [(i, v) for i, v in self.edges['RESET'] if i < self.end]
        self.rising = [i for i, v in self.edges['CLK'] if v == 1][1:]
        self.falling = [i for i, v in self.edges['CLK'] if v == 0][1:]
        # The capture starts inside the marker NOP's fetch; the pulse PIO and
        # this analysis both count from its M1 rise (T3): target T1 is 2 later.
        m1_rise = next((i for i, v in self.edges['M1'] if v == 1 and i > 0), None)
        self.target_t1 = self.t_index(m1_rise) + 2 if m1_rise is not None else None
        diffs = sorted(b - a for a, b in zip(self.rising, self.rising[1:]))
        self.period = diffs[len(diffs) // 2] if diffs else 75

    def at(self, sample):
        k = bisect.bisect_right(self.index, sample) - 1
        return self.samples[max(k, 0)]

    def addr(self, s): return (self.at(s)[1] >> 8) & 0xffff
    def data(self, s): return self.at(s)[1] & 0xff
    def level(self, name, s):
        _, low, high = self.at(s)
        return ((low if name in LOW else high) >> (LOW.get(name) or HIGH[name])) & 1

    def falls(self, name): return [i for i, v in self.edges[name] if v == 0 and i > 0]
    def rises(self, name): return [i for i, v in self.edges[name] if v == 1 and i > 0]

    def waits(self, a, b):
        """Wait states inserted between samples a and b: falling CLK edges with
        WAIT low at a sample point (RD or IORQ low; not T2 of an I/O cycle)."""
        n = 0
        self.ambiguous_wait = False
        for f in self.falling:
            if not a <= f < b: continue
            if self.level('WAIT', f - 1) != self.level('WAIT', f + 1): self.ambiguous_wait = True
            if self.level('WAIT', f - 1) or self.level('WAIT', f + 1): continue
            rd, iorq, m1 = self.level('RD', f - 1) == 0, self.level('IORQ', f - 1) == 0, self.level('M1', f - 1) == 0
            if not (rd or iorq): continue
            if iorq and not m1:
                fall = max((i for i, v in self.edges['IORQ'] if v == 0 and i < f), default=None)
                if fall is not None and f - fall < self.period * 3 // 4: continue   # I/O T2
            n += 1
        return n

    def t_index(self, s):
        """Index into self.rising of the T-state containing sample s."""
        return bisect.bisect_right(self.rising, s) - 1

    def cycles(self):
        """Machine cycles from strobe edges, in order of their T1."""
        out, m1_fall = [], None
        events = sorted((i, n, v) for n in ('M1', 'MREQ', 'IORQ', 'RD', 'WR') for i, v in self.edges[n] if i > 0)
        open_mem = open_io = None
        for i, name, v in events:
            if name == 'M1' and v == 0: m1_fall = i
            if name == 'MREQ' and v == 0:
                fetch = self.level('M1', i) == 0
                open_mem = {'kind': 'fetch' if fetch else 'mem', 'start': i, 'addr': self.addr(i),
                            't1': self.t_index(m1_fall if fetch and m1_fall is not None else i), 'rd': False, 'wr': False}
            if open_mem and name in ('RD', 'WR') and v == 0: open_mem[name.lower()] = True
            if open_mem and name == 'MREQ' and v == 1:
                c = open_mem; open_mem = None; c['end'] = i; c['data'] = self.data(i - 1)
                if c['kind'] == 'mem': c['kind'] = 'write' if c['wr'] else 'read' if c['rd'] else 'refresh'
                if c['kind'] == 'fetch' and not c['rd']: c['kind'] = 'refresh'
                out.append(c)
            if name == 'IORQ' and v == 0:
                inta = self.level('M1', i) == 0
                open_io = {'kind': 'inta' if inta else 'io', 'start': i, 'addr': self.addr(i),
                           't1': self.t_index(m1_fall) if inta and m1_fall is not None else self.t_index(i) - 1}
            if open_io and name == 'IORQ' and v == 1:
                c = open_io; open_io = None; c['end'] = i; c['data'] = self.data(i - 1); out.append(c)
        return sorted((c for c in out if c['kind'] != 'refresh'), key=lambda c: c['start'])


def instructions(cycles, cap=None):
    """Instruction starts (first M1 of each instruction, INTA, NMI response)."""
    fetches = [c for c in cycles if c['kind'] in ('fetch', 'inta')]
    if cap is not None and cap.target_t1 is not None:   # the marker fetch began before the capture
        fetches.insert(0, {'kind': 'fetch', 'addr': 0x0200, 'data': 0x00, 'start': 0, 'end': 0, 't1': cap.target_t1 - 4})
    starts, prev = [], None
    for k, c in enumerate(fetches):
        if c['kind'] == 'fetch' and prev and prev['kind'] == 'fetch' and prev['data'] in (0xdd, 0xfd, 0xed, 0xcb) \
                and c['addr'] == (prev['addr'] + 1) & 0xffff and not prev.get('nmi'):
            c['prefixed'] = True
        else:
            starts.append(c)
        nxt = fetches[k + 1] if k + 1 < len(fetches) else None
        if c['kind'] == 'fetch' and nxt and nxt['kind'] == 'fetch' and nxt['addr'] == 0x0066 and c['addr'] != 0x0065:
            writes = [w for w in cycles if w['kind'] == 'write' and c['start'] < w['start'] < nxt['start']]
            if len(writes) == 2: c['nmi'] = True
        prev = c
    return starts


def push_after(cycles, start):
    w = [c for c in cycles if c['kind'] == 'write' and c['start'] > start][:2]
    if len(w) == 2 and w[0]['addr'] == (w[1]['addr'] + 1) & 0xffff:
        return w[1]['addr'], w[0]['data'] << 8 | w[1]['data']
    return None, None


def place(cap, cycles, sample):
    """(n, phase): T-state of the target (1 = its T1, 0 = marker T4) and phase."""
    if cap.target_t1 is None or sample is None: return None, None
    k = cap.t_index(sample)
    return k - cap.target_t1 + 1, round((sample - cap.rising[k]) / cap.period, 3) if k >= 0 else None


def acceptance(cap, starts, accepted, t_event, kind):
    """Compare which instruction took the interrupt with the two predictions."""
    real = doc = None
    for a, b in zip(starts, starts[1:]):
        if a['kind'] != 'fetch' or a.get('nmi') or a['addr'] < 0x0200 or b['t1'] < 1: continue
        last = cap.rising[b['t1'] - 1] if b['t1'] - 1 < len(cap.rising) else None
        if last is None: break
        if real is None and last > t_event: real = a
        if doc is None and last + cap.period // 2 > t_event: doc = a
    name = lambda c: f"{c['addr']:04x}" if c else None
    return {'accepted_at': name(accepted), 'real_z80': name(real), 'rz80_doc': name(doc),
            'matches_real': accepted is real, 'matches_doc': accepted is doc}


def analyze_case(case, text):
    r = {'name': case['name'], 'group': case['group'], 'target': case['target_name'], 'meta': case.get('meta', {}),
         'issues': [], '_text': text}
    r['bus_sequence'], r['bus_pushed'] = bus_log(text)
    if 'timing begin' not in text:
        r.pop('_text'); r['issues'].append('no capture (marker never fetched)'); return r
    cap = Capture(text)
    cycles = cap.cycles()
    starts = instructions(cycles, cap)
    r['period_ns'] = round(cap.period * cap.ns)
    reset_falls = cap.falls('RESET')
    for c in cycles:
        if any(c['start'] <= f <= c['end'] + 1 for f in reset_falls): continue   # cut by RESET
        if c['kind'] in ('fetch', 'read', 'write') and c['end'] - c['start'] < cap.period // 4:
            r['issues'].append(f"short {c['kind']} strobe at {c['addr']:04x}: {round((c['end'] - c['start']) * cap.ns)} ns")
    group = case['group']

    def first_fall(name):
        f = cap.falls(name); return f[0] if f else None

    def first_rise_after(name, s):
        return next((i for i in cap.rises(name) if i > s), None) if s is not None else None

    if group in ('int', 'nmi', 'nmi_short') or group == 'nmi_reentry' and case['meta'].get('kind') == 'retn_int':
        pin = 'INT' if group == 'int' else 'NMI'
        t_ev = first_fall(pin)
        r['event'] = place(cap, cycles, t_ev)
        r['event_ns'] = round((first_rise_after(pin, t_ev) - t_ev) * cap.ns) if t_ev and first_rise_after(pin, t_ev) else None
        if group == 'int':
            responses = [k for k, c in enumerate(starts) if c['kind'] == 'inta']
        else:
            responses = [k for k, c in enumerate(starts) if c.get('nmi')]
        r['responses'] = len(responses)
        if t_ev is None: r['issues'].append('event pin never asserted')
        elif not responses:
            r['issues'].append(f'{pin} not taken')
        else:
            k = responses[0]
            accepted = starts[k - 1] if k else None
            r.update(acceptance(cap, starts, accepted, t_ev, pin))
            resp = starts[k]
            sp, pushed = push_after(cycles, resp['start'])
            r['pushed'] = f'{pushed:04x}' if pushed is not None else None
            # 8FFE, or 8FFC inside the CALL target (its return address is stacked above).
            if sp not in (STACK - 2, STACK - 4): r['issues'].append(f'push not at the stack top (at {sp})')
            vector = 0x0038 if group == 'int' else 0x0066
            nxt = next((c for c in cycles if c['kind'] == 'fetch' and c['start'] > resp['start']), None)
            if not nxt or nxt['addr'] != vector: r['issues'].append(f'no fetch at {vector:04x} after response')
            else:
                r['response_waits'] = cap.waits(cap.rising[resp['t1']], nxt['start'])
                r['response_T'] = nxt['t1'] - resp['t1'] - r['response_waits']
                want_t = 13 if group == 'int' else 11
                if cap.ambiguous_wait: r['response_ambiguous_wait'] = True
                elif r['response_T'] != want_t: r['issues'].append(f"response {r['response_T']} T, expected {want_t}")
            # Resume address: first fetch outside the handler after RETI/RETN.
            handler = range(0x0038, 0x0044) if group == 'int' else range(0x0066, 0x0066 + 32)
            later = [c for c in starts if c['start'] > resp['start'] and c['kind'] == 'fetch']
            resume = next((c for k2, c in enumerate(later) if k2 and c['addr'] not in handler
                           and later[k2 - 1]['addr'] in handler), None)
            if pushed is not None and resume and resume['addr'] != pushed:
                r['issues'].append(f"resumed at {resume['addr']:04x}, pushed {pushed:04x}")
            if pushed is not None and accepted and resp['addr'] != pushed:
                r['issues'].append(f"response M1 at {resp['addr']:04x} but pushed {pushed:04x}")
            if group != 'nmi_reentry' and len(responses) > 1:
                r['issues'].append(f'{len(responses)} responses to one {pin} event')
        effects(case, cycles, r)
    elif group in ('reset', 'reset_release', 'reset_wait', 'reset_short') or group == 'combo':
        reset_checks(cap, cycles, starts, case, r)
    if group == 'nmi_reentry':
        seq = r['bus_sequence']
        r['responses'] = seq.count('NMI')
        r['pushed_list'] = r['bus_pushed']
        r['nmi_falls'] = len(cap.falls('NMI'))
        r['sequence'] = seq[:48]
    r.pop('bus_pushed', None)
    r.pop('_text', None)
    if group not in ('combo', 'nmi_reentry'): r.pop('bus_sequence', None)
    return r


def bus_log(text):
    """Instruction-level sequence from the RP's request log, after the marker:
    fetch addresses, 'INTA', and 'NMI' (a fetch whose opcode is dropped for two
    pushes and a fetch at 0066); plus the PCs pushed by each NMI/INTA."""
    reqs = []
    for m in re.finditer(r'^event \d+ \d+ ([0-9a-f]{8}) ([0-9a-f]{4})', text, re.M):
        raw, reply = int(m[1], 16), int(m[2], 16)
        ctl = (raw >> 27) & 0x1f   # M1 IORQ MREQ RD WR, active low
        on = lambda bit: not (ctl >> bit) & 1
        addr = (raw >> 8) & 0xffff
        if on(0) and on(2) and on(3): reqs.append(('F', addr, reply & 0xff))
        elif on(0) and on(1): reqs.append(('A', addr, 0))
        elif on(2) and on(4): reqs.append(('W', addr, raw & 0xff))
        elif on(2) and on(3): reqs.append(('R', addr, reply & 0xff))
    start = next((k for k, q in enumerate(reqs) if q[0] == 'F' and q[1] == 0x0200), 0)
    reqs = reqs[start:]
    bus_log.writes = [(a, d) for kind, a, d in reqs if kind == 'W']
    seq, pushed = [], []
    prev_prefix = False
    for k, (kind, addr, data) in enumerate(reqs):
        if kind == 'A':
            seq.append('INTA')
            w = [q for q in reqs[k + 1:k + 3] if q[0] == 'W']
            if len(w) == 2: pushed.append(f'{w[0][2] << 8 | w[1][2]:04x}')
        elif kind == 'F':
            nxt = reqs[k + 1:k + 4]
            if len(nxt) == 3 and nxt[0][0] == nxt[1][0] == 'W' and nxt[2][0] == 'F' and nxt[2][1] == 0x0066 and addr != 0x0065:
                seq.append('NMI'); pushed.append(f'{nxt[0][2] << 8 | nxt[1][2]:04x}')
            elif not prev_prefix:
                seq.append(f'{addr:04x}')
            prev_prefix = data in (0xdd, 0xfd, 0xed, 0xcb) and not prev_prefix
    return seq, pushed


def effects(case, cycles, r):
    """The interrupted target instruction must have done its memory work once
    (from the bus log, which outlasts the capture)."""
    t = case['target_name']
    data_writes = [{'addr': a, 'data': d} for a, d in bus_log.writes if 0x8000 <= a < 0x8400]
    want = {'ld_hl_a': [(0x8000, 0x42)], 'inc_hl': [(0x8000, 0x12)], 'ld_nn_hl': [(0x8100, 0x00), (0x8101, 0x80)],
            'ld_ix_a': [(0x8205, 0x42)], 'rlc_hl': [(0x8000, 0x22)],
            'ldir': [(0x8300, 0x11), (0x8301, 0x22), (0x8302, 0x33)]}.get(t)
    if want is not None:
        got = [(c['addr'], c['data']) for c in data_writes]
        if got != want: r['issues'].append(f'target writes {[(hex(a), hex(d)) for a, d in got]}, expected {[(hex(a), hex(d)) for a, d in want]}')


def reset_checks(cap, cycles, starts, case, r):
    falls, rises = cap.falls('RESET'), cap.rises('RESET')
    if not falls: r['issues'].append('RESET never asserted'); return
    t0 = falls[0]
    t1 = next((i for i in rises if i > t0), None)
    r['event'] = place(cap, cycles, t0)
    r['release'] = place(cap, cycles, t1) if t1 else None
    r['reset_ns'] = round((t1 - t0) * cap.ns) if t1 else None
    # Strobes inactive while RESET is low: latency and any later activity.
    inactive = None
    for s in sorted({t0} | {i for n in ('M1', 'MREQ', 'IORQ', 'RD', 'WR') for i, _ in cap.edges[n] if t0 <= i < (t1 or 1 << 30)}):
        if all(cap.level(n, s) for n in ('M1', 'MREQ', 'IORQ', 'RD', 'WR')):
            inactive = s; break
    r['inactive_ns'] = round((inactive - t0) * cap.ns) if inactive is not None else None
    if inactive is None: r['issues'].append('strobes never inactive during RESET')
    else:
        later = [(n, i) for n in ('M1', 'MREQ', 'IORQ', 'RD', 'WR') for i, v in cap.edges[n] if v == 0 and inactive < i < (t1 or 1 << 30)]
        if later: r['issues'].append(f'strobe activity during RESET: {later[:4]}')
    cut = [c for c in cycles if c['start'] < t0 < c['end']]
    if cut: r['cut_cycle'] = {'kind': cut[0]['kind'], 'addr': f"{cut[0]['addr']:04x}",
                              'ns': round((cut[0]['end'] - cut[0]['start']) * cap.ns)}
    after = [c for c in cycles if t1 and c['start'] > t1]
    restart = after[0] if after else None
    full = case['group'] != 'reset_short' and (t1 and t1 - t0 >= 3 * cap.period)
    if restart is None:
        r['outcome'] = 'no bus activity after release' if t1 else 'still in reset'
        if full and t1: r['issues'].append('no fetch after release')
    else:
        r['outcome'] = 'restart' if restart['kind'] == 'fetch' and restart['addr'] == 0 else f"continued at {restart['addr']:04x} ({restart['kind']})"
        r['release_to_T1'] = restart['t1'] - cap.t_index(t1)
        r['release_phase'] = round((t1 - cap.rising[cap.t_index(t1)]) / cap.period, 3)
        if full and r['outcome'] != 'restart': r['issues'].append(f"after release: {r['outcome']}")
    # Registers stored by the code at 0000 after the event's restart (RP RAM).
    m = re.search(r'diag=([0-9a-f]{20}) pushed_af=([0-9a-f]{4})', r['_text'])
    if m and m[1] != 'ee' * 10:
        b = bytes.fromhex(m[1])
        w = lambda k: f'{b[k + 1] << 8 | b[k]:04x}'
        r['after_reset'] = {'SP': w(0), 'BC': w(2), 'DE': w(4), 'HL': w(6), 'I': f'{b[8]:02x}', 'R': f'{b[9]:02x}',
                            'AF': m[2], 'IFF2': (int(m[2], 16) >> 2) & 1}
        if full and b[8] != 0: r['issues'].append(f'I={b[8]:02x} after RESET')
        if full and r['after_reset']['IFF2']: r['issues'].append('IFF2 set after RESET')
    if case['group'] == 'combo':
        seq = r['bus_sequence']
        restart = next((k for k, x in enumerate(seq) if x == '0000'), None)
        after = seq[restart:] if restart is not None else []
        r['before_restart'] = seq[:restart][:24] if restart is not None else seq[:24]
        r['after_release'] = after[:40]
        k = case['meta']['kind']
        if k in ('int_then_reset', 'int_held_across_reset') and 'INTA' in after:
            # IFF is clear after reset: INTA only after EI (0119) and the NOP after it (011A).
            if '011a' not in after[:after.index('INTA')]: r['issues'].append('INTA before EI after RESET')
        r['nmi_after_release'] = 'NMI' in after


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('run', type=Path)
    p.add_argument('--json', type=Path)
    a = p.parse_args()
    meta = json.loads((a.run / 'cases.json').read_text())
    results = []
    for seq, case in enumerate(meta['cases'], 1):
        f = a.run / f'{seq:05d}_{case["name"]}.log'
        if not f.exists(): continue
        results.append(analyze_case(case, f.read_text(errors='replace')))
    out = a.json or a.run / 'results.json'
    out.write_text(json.dumps(results, indent=1))
    bad = [r for r in results if r['issues']]
    print(f'{len(results)} cases, {len(bad)} with issues -> {out}')
    for r in bad[:40]: print(' ', r['name'], '|', '; '.join(r['issues'])[:200])


if __name__ == '__main__':
    main()
