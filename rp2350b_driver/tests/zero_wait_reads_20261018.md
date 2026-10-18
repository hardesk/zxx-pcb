# Zero-wait memory reads — 2026-10-18

Every RAM and ROM read, opcode fetch and posted write is now served before
the RZ80 samples WAIT, at 3.6, 4 and 5 MHz CLK with a 300 MHz RP2350 and the
LCD active. Completed work (`frame_work`, 50 Hz IM1) at 4 MHz rose from
3.840 to 3.999 MHz.

| Workload, 4 MHz, effective MHz | Before (HEAD 43dd430) | After |
| --- | ---: | ---: |
| fetch | 3.937 | 4.000 |
| ram_read | 3.947 | 4.000 |
| ram_write | 3.719 | 3.996 |
| push_fill (writes, then fetch) | 3.721 | 3.995 |
| frame_work (completed work) | 3.840 | 3.999 |
| rom_read (all of ROM 1) | 3.892 | 3.998 |
| io_read_ff | 3.664 | 3.995 |
| io_read_fe / io_write_fe | 3.668 / 3.667 | 3.664 / 3.669 |

At 3.6 MHz every memory workload reads 71,986–72,000 T per 20 ms on the
counter (of 72,000); at 5 MHz 99,933–99,998 (of 100,000). Port FE I/O still
takes about one wait per transfer (keyboard/EAR decode on the slow path).

With 7th Reality loaded in fast mode and the tape still armed (22/40 blocks),
the LCD counter reads 79,885 at 4 MHz. The same state read 59,531 at 3.6 MHz
before: an armed tape sent every read to `service_pio_request`.

## RZ80 deadline

The chip build samples WAIT at the falling CLK edge ending T2. RD/MREQ fall
at the falling edge of T1 (about 5–15 ns later at the RP pins), so a read has
one T minus that delay: about 240 ns at 4 MHz.

## Where the time went (4 MHz, boot menu, `capture_bus_timing.py`)

| Stage | Before median / max | After median / max |
| --- | ---: | ---: |
| RD falls → M33 has the request | 100 / 140 ns | 60–67 / 87 ns |
| M33 lookup and reply write | 80 / 107 ns | 53–60 / 80 ns |
| Reply → WAIT high | 40 / 53 ns | 13 / 20 ns |
| RD falls → WAIT high | 220 / 267 ns | 133–140 / 173 ns |
| Reads that took a wait state | 73 of 890 | 0 of ~900 |

The capture builds add two SIO stores around the M33 stage.

## Changes

- **Read detector.** A dedicated PIO0 SM waits on RD, snapshots one cycle
  later (MREQ/IORQ come from the same RZ80 edge) and pushes. The detector
  keeps posted writes, I/O writes and INTA with one coherent snapshot. The
  M33 drains the detector FIFO first: a posted write is pushed at least a T
  before any later read can start, so bus order holds. Detectors rearm on
  their strobe rising instead of IRQ5.
- **Release.** Service drives data/OE and then raises DATA_READY, with no
  settle delay; the RZ80 latches read data half a T after its WAIT sample at
  the earliest. The guard waits on IRQ3 directly, which also consumes a reply
  sent after RESET ended its transfer.
- **Block tables.** `Rp2350ZxEnv::update_fast_pages` keeps a pointer per
  256-byte block for fetches, data reads and writes (a discard block for ROM
  pages). The bus loop does one lookup; null entries go to
  `service_pio_request`:
  - Beta 128 fetches at 3Dxx, and RAM fetches while TR-DOS is in;
  - LD-BYTES fetches (05xx/06xx) while a tape is armed;
  - every fetch, and reads of 05xx/06xx, inside a loader call.
  Font reads at 3Dxx and RAM data reads under TR-DOS stay fast.
- **Memory placement.** The read table is in scratch Y (core0's stack bank,
  no DMA or core1 traffic); `zx` is static in scratch X. It no longer fits on
  core0's 2 KiB stack, and placing it in main SRAM cost io_read_ff ~1,400
  waits per 20 ms through bank contention.
- **ROMs in SRAM.** `add_rom` copies each ROM: an XIP cache miss cost the
  rom_read sweep ~900 waits per 20 ms. Heap left for a tape after boot is
  264.7 KiB (256 KiB capacity).

## Tools

`Z80_BUS_CAPTURE=ON` builds add an idle PIO1/DMA sampler (GPIO16..47 at
clk_sys/2) and a GPIO39 marker around the M33 stage. Nothing runs until
`capture_bus_timing.py` arms it over SWD; the bus loop and PIO programs are
otherwise the production ones. The capture build's RTT control block lies
beyond `rtt.cfg`'s 0x8000 search window, so use a wider `rtt setup` range.

```sh
make build BUILD_DIR=derived/drv_cap \
  "CMAKE_CONFIG_ARGS=-DCMAKE_BUILD_TYPE=Release -DZ80_BUS_MODE=ASYNC -DZ80_CLOCK_HZ=4000000 -DRP_SYS_CLOCK_KHZ=300000 -DZ80_BUS_CAPTURE=ON"
python3 tests/capture_bus_timing.py --elf derived/drv_cap/rp2350_driver.elf --z80-hz 4000000 --captures 20
```

`run_bus_benchmarks.py` now also rewrites the block tables when it swaps in
its boot ROM.

## Checks

- PIO model tests (`make test-async-pio`), `test_rom.py` (fixed for the F7
  fast-tape status port), tape, fast tape, disk, keyboard, counter and display
  tests pass.
- A host simulation running the driver's own `Rp2350ZxEnv` and `ZxTape`
  under the floooh/chips Z80 loaded and ran 7th Reality for 125 s through the
  new fast-path decision; its loader, tape, paging and error log is identical
  to the slow-path run.
- On hardware: extended benchmarks at 3.6, 4 (four runs) and 5 MHz; 7th
  Reality loaded in fast mode; TR-DOS booted from the menu and listed drive A.
- One early 4 MHz capture-build run hung in rom_read and stayed broken until
  reflashed. It did not recur in the next four full runs.

## Remaining waits

About 10 per 20 ms at 4 MHz in every memory workload. A captured one was a
fetch that arrived while the M33 was still busy (487 ns RD → request), likely
in the flash-resident RTT housekeeping that runs every 256 transfers.
