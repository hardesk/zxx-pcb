#!/usr/bin/env python3
"""Run RESET/INT/NMI sweep cases (event harness case 0x100) on the attached
RP2350 + RZ80, one RTT log per case.

Uses the running OpenOCD (tcl 6666, RTT server on 9090, as `make openocd`).
Flashes the event firmware unless --no-flash, then streams cases from
event_sweep_cases.py. event_sweep[] layout (tests/event_sweep.cpp):
  0 seq            host increments; the firmware runs one case per change
  1 clock_hz       Z80 CLK, applied on the first case of a boot
  2 run_us         bus service time after the marker fetch
  3 flags          [1:0] IM, [2] EI, [3] release INT at INTA,
                   [4] hold INT low via SIO from the marker to INTA,
                   [15:8] NOPs in the NMI handler, [17:16] pulse pins
                   (1 INT, 2 NMI, 3 both), [31:24] target length
  4..7 target      instruction bytes after the marker NOP at 0x0200
  8 / 9..12        RESET pulse count / words (PIO2)
  13 / 14..17      INT/NMI pulse count / words (PIO1)
  18 hold read     addr | stall_us << 16: hold that read with WAIT
  19 vector        INTA reply byte
"""
import argparse, json, re, socket, subprocess, time
from pathlib import Path
from capture_wait_trace import command
import event_sweep_cases


def symbol(elf, name):
    cache = (elf.parent / 'CMakeCache.txt').read_text()
    nm = re.search(r'^CMAKE_NM:FILEPATH=(.*)$', cache, re.M)[1]
    out = subprocess.check_output([nm, str(elf)], text=True)
    return int(re.search(rf'^([0-9a-f]+) [A-Za-z] {name}$', out, re.M)[1], 16)


def words(case, clock_hz):
    target = bytes(case['target'])
    assert len(target) <= 16
    padded = target.ljust(16, b'\0')
    flags = (case.get('im', 1) | (4 if case.get('ei') else 0) | (8 if case.get('int_ack_release') else 0)
             | (16 if case.get('int_sio') else 0)
             | case.get('nmi_nops', 0) << 8 | case.get('pins', 1) << 16 | len(target) << 24)
    reset, pulse = case.get('reset', []), case.get('pulse', [])
    assert len(reset) <= 4 and len(pulse) <= 4
    hold = case.get('hold')
    return ([clock_hz, case.get('run_us', 200), flags]
            + [int.from_bytes(padded[i:i + 4], 'little') for i in range(0, 16, 4)]
            + [len(reset)] + (reset + [0] * 4)[:4]
            + [len(pulse)] + (pulse + [0] * 4)[:4]
            + [(hold[0] | hold[1] << 16) if hold else 0, case.get('vector', 0xff)])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('elf', type=Path)
    p.add_argument('output', type=Path)
    p.add_argument('--groups', default='all', help='comma list of event_sweep_cases groups')
    p.add_argument('--match', default='', help='only cases whose name contains this')
    p.add_argument('--limit', type=int, default=0)
    p.add_argument('--every', type=int, default=1, help='run every N-th case (quick subsample)')
    p.add_argument('--clock-hz', type=int, default=event_sweep_cases.CLOCK_HZ)
    p.add_argument('--no-flash', action='store_true')
    a = p.parse_args()
    cases = event_sweep_cases.cases(a.groups.split(','), a.clock_hz)
    cases = [c for c in cases if a.match in c['name']]
    cases = cases[::a.every]
    if a.limit: cases = cases[:a.limit]
    a.output.mkdir(parents=True, exist_ok=True)
    (a.output / 'cases.json').write_text(json.dumps({'clock_hz': a.clock_hz, 'cases': cases}, indent=1))
    test_case, sweep = symbol(a.elf, 'event_test_case'), symbol(a.elf, 'event_sweep')
    print(f'{len(cases)} cases at {a.clock_hz} Hz', flush=True)
    with socket.create_connection(('localhost', 6666), timeout=30) as tcl:
        command(tcl, 'rtt stop')
        if not a.no_flash:
            reply = command(tcl, f'capture {{program {{{a.elf.resolve()}}} verify}}')
            if '** Verified OK **' not in reply: raise RuntimeError(reply)
        command(tcl, 'reset run')
        command(tcl, 'rtt setup 0x20000000 0x80000 "SEGGER RTT"')
        command(tcl, 'rtt polling_interval 1')
        command(tcl, 'rtt start')
        with socket.create_connection(('localhost', 9090), timeout=5) as rtt:
            rtt.settimeout(0.2)
            data = bytearray()

            def until(marker, seconds):
                deadline = time.monotonic() + seconds
                while marker not in data:
                    if time.monotonic() > deadline:
                        raise RuntimeError(f'timeout waiting for {marker!r}: {bytes(data[-400:])!r}')
                    try: part = rtt.recv(65536)
                    except (TimeoutError, socket.timeout): continue
                    if not part: raise RuntimeError('RTT disconnected')
                    data.extend(part)

            until(b'event harness ready', 15)
            command(tcl, f'mww 0x{test_case:08x} 0x100')
            started = time.monotonic()
            for seq, case in enumerate(cases, 1):
                data.clear()
                w = words(case, a.clock_hz)
                command(tcl, f'write_memory 0x{sweep + 4:08x} 32 {{{" ".join(map(str, w))}}}')
                command(tcl, f'mww 0x{sweep:08x} {seq}')
                until(f'case end seq={seq}\r\n'.encode(), 20)
                (a.output / f'{seq:05d}_{case["name"]}.log').write_bytes(data)
                if seq % 50 == 0 or seq == len(cases):
                    rate = seq / (time.monotonic() - started)
                    print(f'{seq}/{len(cases)} ({rate:.1f} cases/s) {case["name"]}', flush=True)


if __name__ == '__main__':
    main()
