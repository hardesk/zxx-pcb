# RZ80 RESET / INT / NMI sweep on hardware — 2026-10-18

Raw captures, per-case logs and `results.json`: `derived/event_sweep_20261018/`
(`full/` is the main run; `rerun_*` replace the `reset_wait` and `nmi_reentry`
groups after two harness fixes, see below).

**Setup.** Tang Primer 25K with the chip build of `fpga-tang-primer-25k-ay`
(`c8abd10`, Z80 CLK straight from the header, AY on). RP2350 at 150 MHz drives
CLK at **500 kHz** (2 µs per T-state) through the async WAIT bus driver; every
memory reply lands before T2 falls, so instructions run without wait states.
GPIO0..47 are captured every 26.67 ns (75 samples per T-state). Event pulses
come from `tests/event_pulse.pio` (RESET on PIO2, INT/NMI on PIO1), armed while
the CPU sits in the opcode fetch of a marker NOP and timed from that fetch's
M1 rise: each event is placed at every T-state of the instruction under test
(plus one before and after) and at 16 phases per T-state.

6235 cases. Apart from the deviations below, every check passed: stacked PC,
response length (13 T INT, 11 T NMI, after subtracting RP wait states), the
interrupted instruction's memory writes (exactly once), strobes inactive while
RESET is low, restart at 0000 with I = 0 and IFF2 = 0, no glitches.

## Findings

1. **INT and NMI are sampled half a clock later than on a Z80.** RZ80 takes
   an interrupt that arrives in the first half of an instruction's last T-state
   in that instruction (80/688 INT, 208/2960 NMI cases, phases 0–7/16 only).
   A Z80 samples at the rising edge of the last T-state (UM0080) and takes it
   one instruction later. This matches RZ80's own `docs/clocking.md`
   (`int_n` "level during T_last.P", consumed from the falling-edge sampler),
   so it is a documented choice, but it differs from the data sheet. All
   other placements agree with the Z80 rule.
2. **NMI pulses are only seen if they span a CLK edge.** RZ80 detects the NMI
   edge from samples on CLK edges. 133 ns pulses (above the data sheet's
   80 ns minimum) were taken in 74/592 cases, only when they covered a
   falling or rising edge (start phase 7/16 or 15/16); 500 ns (0.25 T) pulses
   in 296/592. The Z80 data sheet specifies the 80 ns minimum independently
   of the clock, so a Z80 is expected to catch all of them.
3. **An NMI latched during an interrupt response is taken before the
   handler's first instruction.** A second NMI arriving during the NMI
   response (M1 + pushes), or an NMI arriving during an INT response, makes
   the CPU respond again straight away: stacked PC 0066 (or 0038). After the
   handler's first instruction has started, it stacks that instruction's
   successor (0067, 006A, 006B, 006E) as expected. I have no silicon
   reference for the first case; check it against perfectz80 or a real chip.
4. **RESET resets SP/BC/DE/HL to 5555.** A Z80 leaves BC/DE/HL alone (SP and
   AF are undefined on NMOS, FFFF on CMOS). This is row 1 of
   `docs/known-differences.md` ("accepted").
5. **RESET shorter than about one clock is ignored, but still glitches the
   bus.** A pulse that does not span a rising CLK edge does not reset the CPU
   (`reset_short`: 0.25 T pulses restart only when they start at phase
   ≥ 12/16, 0.5 T pulses at ≥ 8/16), yet the strobes go inactive for the
   pulse's duration and come back: during T2 of a fetch this gave a second,
   80–453 ns RD/MREQ strobe for the same fetch (4 cases). This fits the
   Tang build's `proc; async2sync` (internal reset synchronous, outputs muxed
   to their reset values while RESET is low). Pulses below 3 clocks are out
   of the Z80 spec; no "special reset" (I kept) was seen in any case.

## What behaved like a Z80

- **INT (IM1, EI)** taken after a complete instruction in all 688 cases,
  including HALT; INTA = T1 T2 Tw Tw T3 T4 + 1 T, then two pushes (13 T).
- **NMI** (1 T pulses, 2960 cases over INC A, LD A,(HL), LD (HL),A, INC (HL),
  PUSH BC, LD (nn),HL, JR, CALL, LD (IX+d),A, NEG, RLC (HL), LDIR, HALT):
  stacked PC always correct — next instruction, JR target, 0400 inside CALL,
  the LDIR itself between iterations and the next instruction after the
  last one, HALT+1 — and the response is 11 T.
- **NMI re-entry:** held low → one NMI; two pulses before acceptance → one
  NMI; nested NMI inside the handler works; RETN with INT pending and EI
  before the NMI → INTA right after RETN (stacked 0202), with DI → no INTA.
- **RESET ≥ 3 T** (1024 cases, every T-state/phase of six instructions,
  during HALT, during a read held by WAIT, release swept over a period):
  strobes inactive within one sample (≤ 27 ns), restart always at 0000 on
  the 3rd rising edge after the T-state that contains the release whatever
  its phase; cut cycles: 94 fetches, 56 reads, 27 writes.
- **INT/NMI with RESET:** no INT or NMI survives a reset; an NMI edge while
  RESET is low is dropped, and NMI held low across the release does not
  fire; INT held across reset is not acknowledged before the setup code's
  EI and the instruction after it.

## Not covered

WAIT release around its sampling edge (needs the RP's WAIT release to be
placed by PIO; the guard SM owns WAIT), BUSACK (not wired), BUSREQ, IM0/IM2
(covered by the 2026-10-11 retest).

## Harness fixes during the run

- A synchronous request left unanswered before reset stalls the async
  detector; the sweep firmware now replies to every drained request and
  holds RESET low from boot (the FPGA pulls it up).
- `reset_wait` first replied to a WAIT-held read only after RESET had
  released, so the stale byte (11h) became the opcode at 0000 (`LD DE,0073`
  in 33 cases). The driver contract is a reply before RESET rises; the
  firmware now stops holding as soon as RESET falls (rerun: 64/64 clean).
- `retn_int` needed INT held longer than a PIO pulse allows (109 µs) and
  asserted inside the NMI handler: it is now driven through SIO from the
  handler's first fetch until INTA.

## Reproduction

```sh
make openocd                                   # separate terminal
python3 tests/build_event_tests.py /tmp/event_fw
python3 tests/run_event_sweep.py /tmp/event_fw/build/event_tests.elf derived/event_sweep_NEW   # ~18 min
python3 tests/analyze_event_sweep.py derived/event_sweep_NEW
python3 tests/report_event_sweep.py derived/event_sweep_NEW/results.json derived/event_sweep_NEW/report.md
```

`--groups int,nmi,...`, `--match`, `--every N` select subsets. Flashing the
event firmware replaces the driver; the RP flash (first 2 MB) was backed up
and restored afterwards.

# Detailed results

## INT (IM1, EI; held until INTA)

688 cases; INT taken in 688. Accepting instruction matches the real-Z80 rule (sampled at the rising edge of the last T-state) in **608/688**, RZ80's documented sample point (falling edge in the last T-state) in **688/688**. Cases with other issues: **0**.

### `inc_a` (no memory access, 4 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `t t t t t t t t N N N N N N N N` |
| T5 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the INT; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `ld_a_hl` (memory read, 7 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `t t t t t t t t N N N N N N N N` |
| T8 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the INT; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `ld_hl_a` (memory write, 7 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `t t t t t t t t N N N N N N N N` |
| T8 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the INT; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `inc_hl` (read + write, 11 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `t t t t t t t t N N N N N N N N` |
| T12 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the INT; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `halt` (HALT, 4 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `t t t t t t t t N N N N N N N N` |
| T5 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the INT; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

## NMI (1 T pulse; acceptance point and stacked PC)

2960 cases; NMI taken in 2960. Accepting instruction matches the real-Z80 rule (sampled at the rising edge of the last T-state) in **2752/2960**, RZ80's documented sample point (falling edge in the last T-state) in **2960/2960**. Cases with other issues: **0**.

### `inc_a` (no memory access, 4 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `t t t t t t t t N N N N N N N N` |
| T5 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `ld_a_hl` (memory read, 7 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `t t t t t t t t N N N N N N N N` |
| T8 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `ld_hl_a` (memory write, 7 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `t t t t t t t t N N N N N N N N` |
| T8 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `inc_hl` (read + write, 11 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `t t t t t t t t N N N N N N N N` |
| T12 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `push_bc` (two writes, 11 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `t t t t t t t t N N N N N N N N` |
| T12 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `ld_nn_hl` (two operand reads, two writes, 16 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `T T T T T T T T T T T T T T T T` |
| T12 | `T T T T T T T T T T T T T T T T` |
| T13 | `T T T T T T T T T T T T T T T T` |
| T14 | `T T T T T T T T T T T T T T T T` |
| T15 | `T T T T T T T T T T T T T T T T` |
| T16 | `t t t t t t t t N N N N N N N N` |
| T17 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `jr` (taken relative branch, 12 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `T T T T T T T T T T T T T T T T` |
| T12 | `t t t t t t t t N N N N N N N N` |
| T13 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `call` (call (RET at 0400), 17 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `T T T T T T T T T T T T T T T T` |
| T12 | `T T T T T T T T T T T T T T T T` |
| T13 | `T T T T T T T T T T T T T T T T` |
| T14 | `T T T T T T T T T T T T T T T T` |
| T15 | `T T T T T T T T T T T T T T T T` |
| T16 | `T T T T T T T T T T T T T T T T` |
| T17 | `t t t t t t t t N N N N N N N N` |
| T18 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `ld_ix_a` (DD prefix, indexed write, 19 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `T T T T T T T T T T T T T T T T` |
| T12 | `T T T T T T T T T T T T T T T T` |
| T13 | `T T T T T T T T T T T T T T T T` |
| T14 | `T T T T T T T T T T T T T T T T` |
| T15 | `T T T T T T T T T T T T T T T T` |
| T16 | `T T T T T T T T T T T T T T T T` |
| T17 | `T T T T T T T T T T T T T T T T` |
| T18 | `T T T T T T T T T T T T T T T T` |
| T19 | `t t t t t t t t N N N N N N N N` |
| T20 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `neg` (ED prefix, 8 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `t t t t t t t t N N N N N N N N` |
| T9 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `rlc_hl` (CB prefix, read + write, 15 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `T T T T T T T T T T T T T T T T` |
| T5 | `T T T T T T T T T T T T T T T T` |
| T6 | `T T T T T T T T T T T T T T T T` |
| T7 | `T T T T T T T T T T T T T T T T` |
| T8 | `T T T T T T T T T T T T T T T T` |
| T9 | `T T T T T T T T T T T T T T T T` |
| T10 | `T T T T T T T T T T T T T T T T` |
| T11 | `T T T T T T T T T T T T T T T T` |
| T12 | `T T T T T T T T T T T T T T T T` |
| T13 | `T T T T T T T T T T T T T T T T` |
| T14 | `T T T T T T T T T T T T T T T T` |
| T15 | `t t t t t t t t N N N N N N N N` |
| T16 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `ldir` (repeating block move, BC=3, 58 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m   m   m   m   T   T   T   T  ` |
| T1 | `T   T   T   T   T   T   T   T  ` |
| T2 | `T   T   T   T   T   T   T   T  ` |
| T3 | `T   T   T   T   T   T   T   T  ` |
| T4 | `T   T   T   T   T   T   T   T  ` |
| T5 | `T   T   T   T   T   T   T   T  ` |
| T6 | `T   T   T   T   T   T   T   T  ` |
| T7 | `T   T   T   T   T   T   T   T  ` |
| T8 | `T   T   T   T   T   T   T   T  ` |
| T9 | `T   T   T   T   T   T   T   T  ` |
| T10 | `T   T   T   T   T   T   T   T  ` |
| T11 | `T   T   T   T   T   T   T   T  ` |
| T12 | `T   T   T   T   T   T   T   T  ` |
| T13 | `T   T   T   T   T   T   T   T  ` |
| T14 | `T   T   T   T   T   T   T   T  ` |
| T15 | `T   T   T   T   T   T   T   T  ` |
| T16 | `T   T   T   T   T   T   T   T  ` |
| T17 | `T   T   T   T   T   T   T   T  ` |
| T18 | `T   T   T   T   T   T   T   T  ` |
| T19 | `T   T   T   T   T   T   T   T  ` |
| T20 | `T   T   T   T   T   T   T   T  ` |
| T21 | `t   t   t   t   T   T   T   T  ` |
| T22 | `T   T   T   T   T   T   T   T  ` |
| T23 | `T   T   T   T   T   T   T   T  ` |
| T24 | `T   T   T   T   T   T   T   T  ` |
| T25 | `T   T   T   T   T   T   T   T  ` |
| T26 | `T   T   T   T   T   T   T   T  ` |
| T27 | `T   T   T   T   T   T   T   T  ` |
| T28 | `T   T   T   T   T   T   T   T  ` |
| T29 | `T   T   T   T   T   T   T   T  ` |
| T30 | `T   T   T   T   T   T   T   T  ` |
| T31 | `T   T   T   T   T   T   T   T  ` |
| T32 | `T   T   T   T   T   T   T   T  ` |
| T33 | `T   T   T   T   T   T   T   T  ` |
| T34 | `T   T   T   T   T   T   T   T  ` |
| T35 | `T   T   T   T   T   T   T   T  ` |
| T36 | `T   T   T   T   T   T   T   T  ` |
| T37 | `T   T   T   T   T   T   T   T  ` |
| T38 | `T   T   T   T   T   T   T   T  ` |
| T39 | `T   T   T   T   T   T   T   T  ` |
| T40 | `T   T   T   T   T   T   T   T  ` |
| T41 | `T   T   T   T   T   T   T   T  ` |
| T42 | `t   t   t   t   T   T   T   T  ` |
| T43 | `T   T   T   T   T   T   T   T  ` |
| T44 | `T   T   T   T   T   T   T   T  ` |
| T45 | `T   T   T   T   T   T   T   T  ` |
| T46 | `T   T   T   T   T   T   T   T  ` |
| T47 | `T   T   T   T   T   T   T   T  ` |
| T48 | `T   T   T   T   T   T   T   T  ` |
| T49 | `T   T   T   T   T   T   T   T  ` |
| T50 | `T   T   T   T   T   T   T   T  ` |
| T51 | `T   T   T   T   T   T   T   T  ` |
| T52 | `T   T   T   T   T   T   T   T  ` |
| T53 | `T   T   T   T   T   T   T   T  ` |
| T54 | `T   T   T   T   T   T   T   T  ` |
| T55 | `T   T   T   T   T   T   T   T  ` |
| T56 | `T   T   T   T   T   T   T   T  ` |
| T57 | `T   T   T   T   T   T   T   T  ` |
| T58 | `t   t   t   t   N   N   N   N  ` |
| T59 | `N   N   N   N   N   N   N   N  ` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

### `halt` (HALT, 4 T on a Z80)

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| M4 | `m m m m m m m m T T T T T T T T` |
| T1 | `T T T T T T T T T T T T T T T T` |
| T2 | `T T T T T T T T T T T T T T T T` |
| T3 | `T T T T T T T T T T T T T T T T` |
| T4 | `t t t t t t t t N N N N N N N N` |
| T5 | `N N N N N N N N N N N N N N N N` |

M marker NOP, T target, N a later instruction took the NMI; lower case = differs from the real-Z80 prediction; `.` not taken; `!` see issues.

## NMI pulse capture (pulses shorter than T)

### 133 ns pulses: taken in 74/592

| pulse start (phase/16 after rising CLK) | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | a | b | c | d | e | f |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| taken | 0/37 | 0/37 | 0/37 | 0/37 | 0/37 | 0/37 | 0/37 | 37/37 | 0/37 | 0/37 | 0/37 | 0/37 | 0/37 | 0/37 | 0/37 | 37/37 |

### 500 ns pulses: taken in 296/592

| pulse start (phase/16 after rising CLK) | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | a | b | c | d | e | f |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| taken | 0/37 | 0/37 | 0/37 | 0/37 | 37/37 | 37/37 | 37/37 | 37/37 | 0/37 | 0/37 | 0/37 | 0/37 | 37/37 | 37/37 | 37/37 | 37/37 |

## NMI re-entry

| case | NMI responses | stacked PCs | sequence after the marker |
|---|---|---|---|
| `nmir_held_p00` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_held_p08` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_two_gap1` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_two_gap2` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_two_gap3` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_two_gap4` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_two_gap5` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_two_gap6` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_two_gap7` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |
| `nmir_entry_gap3_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap3_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap4_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap4_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap5_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap5_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap6_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap6_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap7_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap7_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap8_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap8_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap9_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap9_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap10_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap10_p08` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap11_p00` | 2 | 0202 0066 | `0200 0201 NMI NMI 0066 0067 006a 006b 006e 006f 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap11_p08` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap12_p00` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap12_p08` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap13_p00` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_entry_gap13_p08` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b` |
| `nmir_nested_gap14` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d 007e` |
| `nmir_nested_gap17` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d 007e` |
| `nmir_nested_gap20` | 2 | 0202 0067 | `0200 0201 NMI 0066 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d 007e` |
| `nmir_nested_gap23` | 2 | 0202 006a | `0200 0201 NMI 0066 0067 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d` |
| `nmir_nested_gap26` | 2 | 0202 006a | `0200 0201 NMI 0066 0067 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d` |
| `nmir_nested_gap29` | 2 | 0202 006a | `0200 0201 NMI 0066 0067 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d` |
| `nmir_nested_gap32` | 2 | 0202 006a | `0200 0201 NMI 0066 0067 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d` |
| `nmir_nested_gap35` | 2 | 0202 006a | `0200 0201 NMI 0066 0067 NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c 007d` |
| `nmir_nested_gap38` | 2 | 0202 006b | `0200 0201 NMI 0066 0067 006a NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b 007c` |
| `nmir_nested_gap41` | 2 | 0202 006e | `0200 0201 NMI 0066 0067 006a 006b NMI 0066 0067 006a 006b 006e 006f 0070 0071 0072 0073 0074 0075 0076 0077 0078 0079 007a 007b` |
| `nmir_retn_int_ei1` | 1 | 0202 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f INTA 0038 0039 003c 003d 0040 0041 0042 0202 0203 0204 0205 0206 0207 0208 0209 020a` |
| `nmir_retn_int_ei0` | 1 | 0202 | `0200 0201 NMI 0066 0067 006a 006b 006e 006f 0202 0203 0204 0205 0206 0207 0208 0209 020a 020b 020c 020d 020e 020f 0210 0211 0212` |

## RESET

1024 cases (4 T pulses at every T-state/phase of INC A, LD A,(HL), LD (HL),A, INC (HL), HALT, PUSH BC; release swept over a period; RESET during a WAIT-held read). Cases with issues: **0**.

- RESET low to all strobes inactive: 0 ns: 645, 27 ns: 379
- Release to the first T1 (rising edges, counted from the T-state containing the release): 3: 1024
- Outcomes: restart: 1024
- Machine cycles cut short by RESET: fetch: 94, read: 56, write: 27
- Registers stored by the code at 0000 after the restart (all R values: 0d):
  - 1024 × `{"SP": "5555", "BC": "5555", "DE": "5555", "HL": "5555", "I": "00", "AF": "0041", "IFF2": 0}`

Release phase (fraction of a period after the rising edge) vs. rising edges to the first T1:

| release phase | 0.03 | 0.09 | 0.15 | 0.21 | 0.28 | 0.33 | 0.40 | 0.47 | 0.52 | 0.59 | 0.65 | 0.71 | 0.77 | 0.84 | 0.89 | 0.96 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| to T1 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 |

## Short RESET pulses (below the 3-clock minimum, around M1)

### 0.25 T pulse

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| T1 | `c c c c c c c c c c c c R R R R` |
| T2 | `c c c c c c c c c c c c R R R R` |
| T3 | `c c c c c c c c c c c c R R R R` |

R restarted at 0000; c ignored (the program continued); ? other. Rows: T-state of the pulse start in the target INC A (T1 = its M1 T1).

### 0.5 T pulse

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| T1 | `c c c c c c c c R R R R R R R R` |
| T2 | `c c c c c c c c R R R R R R R R` |
| T3 | `c c c c c c c c R R R R R R R R` |

R restarted at 0000; c ignored (the program continued); ? other. Rows: T-state of the pulse start in the target INC A (T1 = its M1 T1).

### 1.0 T pulse

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| T1 | `R R R R R R R R R R R R R R R R` |
| T2 | `R R R R R R R R R R R R R R R R` |
| T3 | `R R R R R R R R R R R R R R R R` |

R restarted at 0000; c ignored (the program continued); ? other. Rows: T-state of the pulse start in the target INC A (T1 = its M1 T1).

### 1.5 T pulse

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| T1 | `R R R R R R R R R R R R R R R R` |
| T2 | `R R R R R R R R R R R R R R R R` |
| T3 | `R R R R R R R R R R R R R R R R` |

R restarted at 0000; c ignored (the program continued); ? other. Rows: T-state of the pulse start in the target INC A (T1 = its M1 T1).

### 2.0 T pulse

| T \ phase | 0 1 2 3 4 5 6 7 8 9 a b c d e f |
|---|---|
| T1 | `R R R R R R R R R R R R R R R R` |
| T2 | `R R R R R R R R R R R R R R R R` |
| T3 | `R R R R R R R R R R R R R R R R` |

R restarted at 0000; c ignored (the program continued); ? other. Rows: T-state of the pulse start in the target INC A (T1 = its M1 T1).

Restarts that kept I (a "special reset"): 0.

## INT/NMI combined with RESET

| case | issues | NMI after release | before restart | after release |
|---|---|---|---|---|
| `combo_int_reset_T9_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T9_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T10_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T10_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T11_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T11_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T12_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T12_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T13_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T13_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T14_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T14_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T15_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T15_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T16_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T16_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T17_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T17_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T18_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T18_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T19_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T19_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T20_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T20_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T21_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T21_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T22_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T22_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T23_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T23_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T24_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T24_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T25_p00` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T25_p08` | ok | False | `0200 0201 INTA` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T26_p00` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T26_p08` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T27_p00` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T27_p08` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T28_p00` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T28_p08` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T29_p00` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T29_p08` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T30_p00` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_reset_T30_p08` | ok | False | `0200 0201 INTA 0038` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_nmi_reset_T3_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T3_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T4_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T4_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T5_p00` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T5_p08` | ok | False | `0200 0201` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T6_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T6_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T7_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T7_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T8_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T8_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T9_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T9_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T10_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T10_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T11_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T11_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T12_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T12_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T13_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T13_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T14_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T14_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T15_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T15_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T16_p00` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T16_p08` | ok | False | `0200 0201 0202` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T17_p00` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T17_p08` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T18_p00` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T18_p08` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T19_p00` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T19_p08` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T20_p00` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_reset_T20_p08` | ok | False | `0200 0201 NMI 0066` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T2` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T3` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T4` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T5` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T6` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T7` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T8` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_in_reset_T9` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 0200` |
| `combo_nmi_held_reset_p00` | ok | True | `0200 0201` | `0000 NMI 0067 006a 006b 006e 006f 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c` |
| `combo_nmi_held_reset_p04` | ok | True | `0200 0201` | `0000 NMI 0067 006a 006b 006e 006f 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c` |
| `combo_nmi_held_reset_p08` | ok | True | `0200 0201` | `0000 NMI 0067 006a 006b 006e 006f 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c` |
| `combo_nmi_held_reset_p12` | ok | True | `0200 0201` | `0000 NMI 0067 006a 006b 006e 006f 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c` |
| `combo_int_held_reset_p00` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_held_reset_p04` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_held_reset_p08` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
| `combo_int_held_reset_p12` | ok | False | `0200` | `0000 0004 0008 000c 000f 0011 0014 0015 0017 001a 0100 0101 0104 0106 0109 010c 010f 0113 0115 0117 0119 011a` |
