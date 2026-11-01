#!/usr/bin/env python3
"""Markdown report from analyze_event_sweep.py results.json."""
import argparse, collections, json
from pathlib import Path
import event_sweep_cases

PHASES = range(16)


def where(r):
    """One letter for the instruction that took an INT/NMI: marker, target,
    next instruction after the target, '.' not taken."""
    a = r.get('accepted_at')
    if r.get('responses', 0) == 0: return '.'
    if a is None: return '?'
    a = int(a, 16)
    return 'M' if a == 0x0200 else 'T' if a == 0x0201 else 'N' if a > 0x0201 else '?'


def grid(rows, cell, legend):
    """rows: {n: {phase: result}} -> markdown table, one row per T-state."""
    out = ['| T \\ phase | ' + ' '.join(f'{j:x}' for j in PHASES) + ' |', '|---|---|']
    for n in sorted(rows):
        out.append(f'| {"M4" if n == 0 else f"T{n}"} | `' + ' '.join(cell(rows[n].get(j)) for j in PHASES) + '` |')
    return '\n'.join(out) + '\n\n' + legend + '\n'


def by_target(results, group, width=None):
    t = collections.defaultdict(lambda: collections.defaultdict(dict))
    for r in results:
        if r['group'] != group: continue
        if width is not None and r['meta'].get('width') != width: continue
        t[r['target']][r['meta']['n']][r['meta']['phase']] = r
    return t


def interrupt_section(results, group, title, pin):
    out = [f'## {title}\n']
    tab = by_target(results, group)
    rows = [r for r in results if r['group'] == group]
    taken = [r for r in rows if r.get('responses')]
    real = sum(1 for r in taken if r.get('matches_real'))
    doc = sum(1 for r in taken if r.get('matches_doc'))
    issues = [r for r in rows if r['issues']]
    out.append(f'{len(rows)} cases; {pin} taken in {len(taken)}. Accepting instruction matches the real-Z80 rule '
               f'(sampled at the rising edge of the last T-state) in **{real}/{len(taken)}**, RZ80\'s documented '
               f'sample point (falling edge in the last T-state) in **{doc}/{len(taken)}**. '
               f'Cases with other issues: **{len(issues)}**.\n')
    for target, rws in tab.items():
        data, length, note = event_sweep_cases.TARGETS[target]
        out.append(f'### `{target}` ({note}, {length} T on a Z80)\n')
        def cell(r):
            if r is None: return ' '
            if r['issues'] and not (r['issues'][0].endswith('not taken')): return '!'
            ch = where(r)
            return ch.lower() if r.get('responses') and not r.get('matches_real') else ch
        out.append(grid(rws, cell,
                        f'M marker NOP, T target, N a later instruction took the {pin}; lower case = differs from '
                        f'the real-Z80 prediction; `.` not taken; `!` see issues.'))
    if issues:
        out.append(f'Issues ({len(issues)}):\n')
        for r in issues[:60]: out.append(f'- `{r["name"]}`: {"; ".join(r["issues"])}')
        out.append('')
    return '\n'.join(out)


def short_nmi_section(results):
    out = ['## NMI pulse capture (pulses shorter than T)\n']
    widths = sorted({r['meta']['width'] for r in results if r['group'] == 'nmi_short'})
    for w in widths:
        rows = [r for r in results if r['group'] == 'nmi_short' and r['meta']['width'] == w]
        taken = sum(1 for r in rows if r.get('responses'))
        ns = round(w * 1e9 / event_sweep_cases.TICK_HZ)
        out.append(f'### {ns} ns pulses: taken in {taken}/{len(rows)}\n')
        # Taken vs. the phase of the pulse start, all T-states and targets together.
        hit = collections.Counter(); total = collections.Counter()
        for r in rows:
            ph = r.get('event', [None, None])[1]
            if ph is None: continue
            b = min(15, int(ph * 16)); total[b] += 1; hit[b] += bool(r.get('responses'))
        out.append('| pulse start (phase/16 after rising CLK) | ' + ' | '.join(f'{b:x}' for b in PHASES) + ' |')
        out.append('|---|' + '---|' * 16)
        out.append('| taken | ' + ' | '.join(f'{hit[b]}/{total[b]}' for b in PHASES) + ' |\n')
    return '\n'.join(out)


def reentry_section(results):
    out = ['## NMI re-entry\n', '| case | NMI responses | stacked PCs | sequence after the marker |', '|---|---|---|---|']
    for r in results:
        if r['group'] != 'nmi_reentry': continue
        seq = ' '.join(r.get('sequence', [])[:26])
        out.append(f"| `{r['name']}` | {r.get('responses')} | {' '.join(r.get('pushed_list') or [])} | `{seq}` |")
    return '\n'.join(out) + '\n'


def reset_section(results):
    out = ['## RESET\n']
    rows = [r for r in results if r['group'] in ('reset', 'reset_release', 'reset_wait')]
    issues = [r for r in rows if r['issues']]
    lat = collections.Counter(r.get('inactive_ns') for r in rows)
    rel = collections.Counter(r.get('release_to_T1') for r in rows)
    out.append(f'{len(rows)} cases (4 T pulses at every T-state/phase of INC A, LD A,(HL), LD (HL),A, INC (HL), '
               f'HALT, PUSH BC; release swept over a period; RESET during a WAIT-held read). '
               f'Cases with issues: **{len(issues)}**.\n')
    out.append(f'- RESET low to all strobes inactive: ' + ', '.join(f'{k} ns: {v}' for k, v in sorted(lat.items(), key=lambda x: (x[0] is None, x[0]))))
    out.append(f'- Release to the first T1 (rising edges, counted from the T-state containing the release): ' +
               ', '.join(f'{k}: {v}' for k, v in sorted(rel.items(), key=lambda x: (x[0] is None, x[0]))))
    outcomes = collections.Counter(r.get('outcome') for r in rows)
    out.append('- Outcomes: ' + ', '.join(f'{k}: {v}' for k, v in outcomes.items()))
    cut = collections.Counter(r['cut_cycle']['kind'] for r in rows if r.get('cut_cycle'))
    out.append('- Machine cycles cut short by RESET: ' + (', '.join(f'{k}: {v}' for k, v in cut.items()) or 'none'))
    regs = collections.Counter(json.dumps({k: v for k, v in r['after_reset'].items() if k != 'R'}) for r in rows if r.get('after_reset'))
    out.append('- Registers stored by the code at 0000 after the restart (all R values: ' +
               ', '.join(sorted({r['after_reset']['R'] for r in rows if r.get('after_reset')})) + '):')
    for k, v in regs.most_common(): out.append(f'  - {v} × `{k}`')
    # Release phase vs latency (reset_release group).
    rr = [r for r in results if r['group'] == 'reset_release' and r.get('release_phase') is not None]
    if rr:
        out.append('\nRelease phase (fraction of a period after the rising edge) vs. rising edges to the first T1:\n')
        out.append('| release phase | ' + ' | '.join(f"{r['release_phase']:.2f}" for r in sorted(rr, key=lambda r: r['release_phase'])[::4]) + ' |')
        out.append('|---|' + '---|' * len(sorted(rr, key=lambda r: r['release_phase'])[::4]))
        out.append('| to T1 | ' + ' | '.join(str(r['release_to_T1']) for r in sorted(rr, key=lambda r: r['release_phase'])[::4]) + ' |')
    if issues:
        out.append(f'\nIssues ({len(issues)}):\n')
        for r in issues[:60]: out.append(f'- `{r["name"]}`: {"; ".join(r["issues"])}')
    return '\n'.join(out) + '\n'


def short_reset_section(results):
    out = ['## Short RESET pulses (below the 3-clock minimum, around M1)\n']
    rows = [r for r in results if r['group'] == 'reset_short']
    for frac in sorted({r['meta']['frac'] for r in rows}):
        sub = collections.defaultdict(dict)
        for r in rows:
            if r['meta']['frac'] == frac: sub[r['meta']['n']][r['meta']['phase']] = r
        cell = lambda r: ' ' if r is None else 'R' if r.get('outcome') == 'restart' else 'c' if str(r.get('outcome', '')).startswith('continued') else '?'
        out.append(f'### {frac} T pulse\n')
        out.append(grid(sub, cell, 'R restarted at 0000; c ignored (the program continued); ? other. Rows: T-state of '
                                   'the pulse start in the target INC A (T1 = its M1 T1).'))
    special = [r for r in rows if r.get('outcome') == 'restart' and r.get('after_reset', {}).get('I') not in (None, '00')]
    out.append(f'Restarts that kept I (a "special reset"): {len(special)}.\n')
    return '\n'.join(out)


def combo_section(results):
    out = ['## INT/NMI combined with RESET\n', '| case | issues | NMI after release | before restart | after release |', '|---|---|---|---|---|']
    for r in results:
        if r['group'] != 'combo': continue
        out.append(f"| `{r['name']}` | {'; '.join(r['issues']) or 'ok'} | {r.get('nmi_after_release')} | "
                   f"`{' '.join(r.get('before_restart', [])[:10])}` | `{' '.join(r.get('after_release', [])[:22])}` |")
    return '\n'.join(out) + '\n'


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('results', type=Path)
    p.add_argument('output', type=Path)
    a = p.parse_args()
    results = json.loads(a.results.read_text())
    parts = [interrupt_section(results, 'int', 'INT (IM1, EI; held until INTA)', 'INT'),
             interrupt_section(results, 'nmi', 'NMI (1 T pulse; acceptance point and stacked PC)', 'NMI'),
             short_nmi_section(results), reentry_section(results), reset_section(results),
             short_reset_section(results), combo_section(results)]
    a.output.write_text('\n'.join(parts))
    print(f'wrote {a.output}')


if __name__ == '__main__':
    main()
