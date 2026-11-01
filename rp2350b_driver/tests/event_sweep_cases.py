"""Case lists for run_event_sweep.py / analyze_event_sweep.py.

Every event is placed at T-state n of the target instruction (n=0 is the
marker NOP's T4, n=1 the target's T1) plus phase j/16 of a CLK period after
that T-state's rising edge. The analysis measures the real placement from the
GPIO capture; these numbers only aim the PIO.
"""
# event_pulse.pio runs on 150 MHz ticks at any clk_sys (event_sweep.cpp)
TICK_HZ = 150_000_000
CLOCK_HZ = 500_000

# name: (bytes, nominal T-states on a real Z80, note)
TARGETS = {
    'inc_a':     ([0x3c], 4, 'no memory access'),
    'ld_a_hl':   ([0x7e], 7, 'memory read'),
    'ld_hl_a':   ([0x77], 7, 'memory write'),
    'inc_hl':    ([0x34], 11, 'read + write'),
    'push_bc':   ([0xc5], 11, 'two writes'),
    'ld_nn_hl':  ([0x22, 0x00, 0x81], 16, 'two operand reads, two writes'),
    'jr':        ([0x18, 0x02, 0x00, 0x00], 12, 'taken relative branch'),
    'call':      ([0xcd, 0x00, 0x04], 17, 'call (RET at 0400)'),
    'ld_ix_a':   ([0xdd, 0x77, 0x05], 19, 'DD prefix, indexed write'),
    'neg':       ([0xed, 0x44], 8, 'ED prefix'),
    'rlc_hl':    ([0xcb, 0x06], 15, 'CB prefix, read + write'),
    'ldir':      ([0xed, 0xb0], 58, 'repeating block move, BC=3'),
    'halt':      ([0x76], 4, 'HALT'),
}
BASIC = ['inc_a', 'ld_a_hl', 'ld_hl_a', 'inc_hl']


def period(clock_hz):
    return TICK_HZ // clock_hz


def word(clock_hz, n, phase16, width_cycles):
    """event_pulse.pio arm word: T-state n, phase16/16 of a period later,
    low for width_cycles 150 MHz ticks."""
    p = period(clock_hz)
    fine = round(phase16 * p / 16)
    width = max(0, min(4095, round(width_cycles / 4) - 1))
    assert 0 <= n < 256 and fine < 4096
    return n | fine << 8 | width << 20


def case(name, group, target, **kw):
    data, length, _ = TARGETS[target]
    c = {'name': name, 'group': group, 'target_name': target, 'target': data, 'length': length,
         'im': 1, 'ei': False, 'pins': 1, 'run_us': 1500 if group == 'combo' else 200}
    c.update(kw)
    return c


def cases(groups, clock_hz=CLOCK_HZ):
    p = period(clock_hz)
    out = []
    want = lambda g: 'all' in groups or g in groups
    hold_max = 4096 * 4

    if want('int'):        # IM1, EI, INT held until INTA
        for t in BASIC + ['halt']:
            for n in range(TARGETS[t][1] + 2):
                for j in range(16):
                    out.append(case(f'int_{t}_T{n}_p{j:02d}', 'int', t, ei=True, int_ack_release=True,
                                    pins=1, pulse=[word(clock_hz, n, j, hold_max)], meta={'n': n, 'phase': j}))
    if want('nmi'):        # 1 T pulse (always spans a CLK edge), DI: acceptance point and stacked PC
        for t in TARGETS:
            phases = range(0, 16, 2) if t == 'ldir' else range(16)
            for n in range(TARGETS[t][1] + 2):
                for j in phases:
                    out.append(case(f'nmi_{t}_T{n}_p{j:02d}', 'nmi', t, pins=2, run_us=300 if t == 'ldir' else 200,
                                    pulse=[word(clock_hz, n, j, p)], meta={'n': n, 'phase': j, 'width': p}))
    if want('nmi_short'):  # pulse capture: ~133 ns (above the 80 ns data-sheet minimum) and 0.25 T
        for width in (20, p // 4):
            for t in BASIC:
                for n in range(TARGETS[t][1] + 2):
                    for j in range(16):
                        out.append(case(f'nmis{width}_{t}_T{n}_p{j:02d}', 'nmi_short', t, pins=2,
                                        pulse=[word(clock_hz, n, j, width)], meta={'n': n, 'phase': j, 'width': width}))
    if want('nmi_reentry'):
        q = p   # 1 T: always spans a CLK edge (the capture of short pulses is its own group)
        for j in (0, 8):
            out.append(case(f'nmir_held_p{j:02d}', 'nmi_reentry', 'inc_hl', pins=2, run_us=1200,
                            pulse=[word(clock_hz, 2, j, 40 * p)], meta={'kind': 'held', 'phase': j}))
        for gap in range(1, 8):  # second pulse `gap` rising edges after the first, both inside INC (HL)
            out.append(case(f'nmir_two_gap{gap}', 'nmi_reentry', 'inc_hl', pins=2, run_us=1200,
                            pulse=[word(clock_hz, 2, 0, q), word(clock_hz, gap, 0, q)],
                            meta={'kind': 'two_before_accept', 'gap': gap}))
        for gap in range(3, 14):  # second pulse lands in the NMI response (M1 + two pushes)
            for j in (0, 8):
                out.append(case(f'nmir_entry_gap{gap}_p{j:02d}', 'nmi_reentry', 'inc_a', pins=2, run_us=1200,
                                pulse=[word(clock_hz, 2, 0, q), word(clock_hz, gap, j, q)],
                                meta={'kind': 'during_entry', 'gap': gap, 'phase': j}))
        for gap in range(14, 44, 3):  # second pulse inside a 16-NOP handler: nested NMI
            out.append(case(f'nmir_nested_gap{gap}', 'nmi_reentry', 'inc_a', pins=2, run_us=1200, nmi_nops=16,
                            pulse=[word(clock_hz, 2, 0, q), word(clock_hz, gap, 0, q)],
                            meta={'kind': 'nested', 'gap': gap}))
        for ei in (True, False):  # NMI and INT together: NMI first, RETN restores IFF1 and INT follows
            out.append(case(f'nmir_retn_int_ei{int(ei)}', 'nmi_reentry', 'inc_a', pins=2, ei=ei, run_us=1200,
                            int_sio=True, pulse=[word(clock_hz, 2, 0, p)],
                            meta={'kind': 'retn_int', 'ei': ei}))
    if want('reset'):      # 4 T pulse at every T-state and phase
        for t in BASIC + ['halt', 'push_bc']:
            for n in range(TARGETS[t][1] + 2):
                for j in range(16):
                    out.append(case(f'reset_{t}_T{n}_p{j:02d}', 'reset', t, ei=True, run_us=1200,
                                    reset=[word(clock_hz, n, j, 4 * p)], meta={'n': n, 'phase': j, 'width': 4 * p}))
    if want('reset_release'):  # release swept across a period, 3 and 4 T after assertion
        for t in ('inc_a', 'halt'):
            for base in (3, 4):
                for j in range(16):
                    w = base * p + round(j * p / 16)
                    out.append(case(f'resetr_{t}_{base}T_p{j:02d}', 'reset_release', t, run_us=1200,
                                    reset=[word(clock_hz, 1, 0, w)], meta={'n': 1, 'phase': 0, 'width': w}))
    if want('reset_wait'):     # RESET while the CPU is held in a read by WAIT
        for n in range(3, 19):
            for j in (0, 4, 8, 12):
                out.append(case(f'resetw_T{n}_p{j:02d}', 'reset_wait', 'ld_a_hl', run_us=1200, hold=(0x8000, 30),
                                reset=[word(clock_hz, n, j, 4 * p)], meta={'n': n, 'phase': j, 'width': 4 * p}))
    if want('reset_short'):    # pulses below the 3-clock minimum around M1 (special-reset window)
        for frac in (0.25, 0.5, 1.0, 1.5, 2.0):
            for n in (1, 2, 3):
                for j in range(16):
                    w = round(frac * p)
                    out.append(case(f'resets_w{frac}_T{n}_p{j:02d}', 'reset_short', 'inc_a', run_us=1200, ei=False,
                                    reset=[word(clock_hz, n, j, w)], meta={'n': n, 'phase': j, 'width': w, 'frac': frac}))
    if want('combo'):
        for n in range(9, 31):     # INT taken in INC (HL), RESET around INTA / pushes / handler
            for j in (0, 8):
                out.append(case(f'combo_int_reset_T{n}_p{j:02d}', 'combo', 'inc_hl', ei=True, int_ack_release=True,
                                pulse=[word(clock_hz, 2, 0, hold_max)], reset=[word(clock_hz, n, j, 4 * p)],
                                meta={'kind': 'int_then_reset', 'n': n, 'phase': j}))
        for n in range(3, 21):     # NMI taken after INC A, RESET around the response
            for j in (0, 8):
                out.append(case(f'combo_nmi_reset_T{n}_p{j:02d}', 'combo', 'inc_a', pins=2,
                                pulse=[word(clock_hz, 2, 0, p)], reset=[word(clock_hz, n, j, 4 * p)],
                                meta={'kind': 'nmi_then_reset', 'n': n, 'phase': j}))
        for n in range(2, 10):     # NMI edge while RESET is low (RESET T1..T9)
            out.append(case(f'combo_nmi_in_reset_T{n}', 'combo', 'inc_a', pins=2,
                            reset=[word(clock_hz, 1, 0, 8 * p)], pulse=[word(clock_hz, n, 8, p)],
                            meta={'kind': 'nmi_during_reset', 'n': n}))
        for j in range(0, 16, 4):  # NMI falls before RESET and is still low at release
            out.append(case(f'combo_nmi_held_reset_p{j:02d}', 'combo', 'inc_a', pins=2,
                            pulse=[word(clock_hz, 1, j, 30 * p)], reset=[word(clock_hz, 3, 0, 4 * p)],
                            meta={'kind': 'nmi_held_across_reset', 'phase': j}))
        for j in range(0, 16, 4):  # INT held across RESET: IFF is clear afterwards until EI
            out.append(case(f'combo_int_held_reset_p{j:02d}', 'combo', 'inc_a', ei=True, int_ack_release=True,
                            pulse=[word(clock_hz, 1, j, 4095 * 4)], reset=[word(clock_hz, 1, 8, 4 * p)],
                            meta={'kind': 'int_held_across_reset', 'phase': j}))
    return out
