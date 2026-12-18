# Host tool: keyboard, tape, TR-DOS disks and screenshots over RTT

`tools/zx_host.py` uses only the Python standard library (tkinter for the
keyboard window). It talks to the firmware over two RTT channels that
`make openocd` exposes as TCP ports:

- channel 1, port 9091: the RZ80 keyboard window ([Keyboard](#keyboard));
- channel 2, port 9092: the `zx>` prompt for tapes, disks and screenshots
  ([Media commands](#media-commands)).

| Make target | Runs | Opens |
| --- | --- | --- |
| `make host` | `zx_host.py` | keyboard window and `zx>` prompt |
| `make keyboard` (alias `rtt1`) | `zx_host.py --keyboard-only` | keyboard window |
| `make media` (aliases `tape`, `rtt2`) | `zx_host.py --media-only` | `zx>` prompt |

With both, the window sends keys while it has focus and the terminal takes
`zx>` commands. `quit` (or Ctrl-D, Ctrl-C) at the prompt closes both; closing
the window ends only the keyboard. A command on the command line
(`zx_host.py tape game.tap`) runs once on the media channel and opens no
window. `--host`, `--keyboard-port` and `--media-port` select another RTT
endpoint. One tool should own each channel at a time.

If using an already-running VS Code OpenOCD session with the current firmware,
start the servers in its Debug Console (do not start a second OpenOCD):

```text
monitor rtt server start 9091 1
monitor rtt server start 9092 2
```

`monitor rtt channels` should list `ZX keyboard` (1) and `ZX tape` (2).

## Keyboard

The window sends real key-down/key-up state over RTT channel 1. Keys stay held
for as long as you hold them, so games, chords and simultaneous keys work.
Conversion into Spectrum key combinations happens on the RP2350. Channel 0
remains the console. The 50 Hz interrupt must be enabled in `main.cpp` (it is)
so the Spectrum ROM scans its keyboard.

The tool waits for the RP's acknowledgement before opening the window. If it
times out, load the latest firmware, resume the debugger and check RTT
channel 1; a TCP connection alone does not prove delivery. Closing the window
sends an empty state. Losing focus releases everything. If the connection
drops, the firmware releases keys after 500 ms.

### Keys

Physical keys are sent unshifted (US layout), so a key keeps one identity while
modifiers change. Host Shift is Caps Shift and host Ctrl is Symbol Shift, as on
a real Spectrum; e.g. Ctrl+P types `"`. Host punctuation keys (`; ' , . / - =`)
are sent as those characters and the RP maps them to Symbol Shift combinations.
The Spectrum ROM still determines the meaning of keys in K/L/E modes.
Cmd, Alt, Caps Lock and unmapped keys are ignored.

| Host key | Meaning |
| --- | --- |
| Shift or F1 | Caps Shift |
| Ctrl or F2 | Symbol Shift |
| Left / Down / Up / Right | Spectrum cursors |
| Backspace or Delete | DELETE |
| Escape | BREAK |
| Tab | Extended mode |
| F10 | Reset the RZ80; buffered tape stays in RP RAM, stopped |

Mac keyboards may need Fn for F1/F2/F10. After a reset, use `rewind` at the
`zx>` prompt to arm the retained tape.

Host autorepeat is suppressed. Windows repeats as extra presses, which are
ignored while held; X11 and macOS Tk report each repeat as a release+press
pair, so a release is only sent after a 40 ms grace period with no re-press of
that key.

### Keyboard firmware API and transport

`Rp2350ZxEnv::keyboard` owns an eight-row matrix. `keyboard.set_key(row, col,
down)` edits a native key, `clear()` releases everything, and
`set_host_keys(codes, count)` replaces the whole state with converted host keys.
All calls are on core0. An incoming snapshot replaces any manually set state.
Rows are selected by low address bits A8..A15; selected rows are ANDed, columns
0..4 are active-low, odd ports return 0xFF. The existing even-port upper bits
remain 0xA0 (EAR low). Both legacy I/O handling and PIO requests use this matrix.

Packets are 35 bytes: `ZK`, 16 little-endian uint16 host codes (zero-padded), and
an 8-bit sum of the 32 payload bytes. Printable codes are Unicode values;
special host codes are listed in `ZxKeyboard::HostKey`. Snapshots are sent on
changes and every 100 ms. The checksum and sliding decoder recover from broken
frames; the full state prevents stuck synthetic modifiers after dropped releases.
RTT polling is bounded and runs between bus requests on core0, at most once per
2 ms, including before I/O replies. No second-core matrix sharing is needed.
Only one sender should own the keyboard channel.

### Keyboard validation

```sh
python3 tests/test_keyboard.py
python3 tests/test_rom.py
```

Tests exercise the real C++ matrix/decoder with sanitizers and packets from
`zx_host.py`, including active-low row selection, overlapping modifiers,
corruption/resynchronization, timeout and timer wrap. They do not test physical
SWD latency or real windowing-system key events.

References: [OpenOCD RTT](https://openocd.org/doc-release/html/General-Commands.html),
and the
[Sinclair keyboard manual](https://worldofspectrum.org/ZXBasicManual/zxmanappc.html).

## Media commands

```sh
python3 tools/zx_host.py --media-only   # or: make media; make host adds the keyboard
```

```text
zx> tape /path/to/game.tap
zx> tape /path/to/game.zip       # first .tap inside, any subdirectory
zx> mode fast
zx> disk /path/to/demo.trd       # drive A
zx> disk /path/to/game.scl B ro  # drive B, read-only
zx> scrshot                      # zx-YYYYmmdd-HHMMSS.png in the current directory
zx> scrshot shots/title.scr      # raw 6912-byte screen
zx> status
zx> quit
```

Up/Down arrows recall command history on macOS/Linux through Python readline.
History is kept for the current tool session. Tab completes commands and filenames
after `tape `, `disk ` and `scrshot `, including directories, `~/` paths and filenames containing spaces.
A Tab that cannot extend the line lists the choices by name, so `tape taps/` plus Tab
shows everything in `taps/`.

Quote paths containing spaces. Windows paths also work as one-shot arguments;
forward-slash paths work in the interactive prompt on every platform.

```sh
python3 tools/zx_host.py tape "my game.tap"
python3 tools/zx_host.py disk demo.trd
python3 tools/zx_host.py status
python3 tools/zx_host.py scrshot title.png
make disk DISK_FILE=demo.scl DRIVE=B
```

The keyboard keeps working while a tape uploads or plays.

- `tape <file>` validates block lengths locally, uploads in acknowledged 512-byte
  chunks, and commits/arms the whole file after CRC verification on the RP.
  This replaces the previous tape. Files up to **256 KiB** are supported.
  A `.zip` is unpacked on the host: the first `.tap` entry in archive order, in
  any subdirectory, is uploaded (macOS `__MACOSX/` and `._` entries are skipped).
- `stop` stops playback and keeps the file. It does not press BREAK on the ZX;
  use Escape in the keyboard window if you also want to cancel LOAD.
  During an incomplete upload, `stop` aborts it and releases the buffer.
- `rewind` returns to block zero and re-arms the file. It can restart the pilot
  signal if the ROM is already waiting for tape.
- `mode normal` selects original EAR pulse playback (the default).
- `mode fast` bypasses pilot tones and bit decoding for subsequent standard ROM
  loader calls. A temporary ROM read overlay supplies buffered bytes through
  virtual ports, keeping the ROM's LOAD/VERIFY, flag, destination, and checksum
  logic. The ROM images themselves are unchanged. Fast mode has no tape stripes.
  Change modes before issuing LOAD; a change during a loader call is rejected.
  Uploading or rewinding while BASIC waits for tape also enables fast mode,
  at the next safe EAR sampling-loop boundary.
  Upload/rewind during an active fast call is rejected; stop then cancel LOAD.
  Mode persists across tape uploads and RZ80 reset, but RP reset defaults to normal.
- `reset` requests an RZ80 reset through the same bus-safe path as the physical
  reset button. The RP and RTT stay running; keyboard/ULA/paging reset and the
  buffered tape is retained, stopped. Use `rewind` afterward to arm it again.
- `status` reports state, file size, uploaded bytes, tape byte position,
  completed block count, total blocks, capacity and mode. `playback` shows the
  active path; `fast_blocks`/`normal_blocks` count completed blocks since upload
  or rewind, so the requested mode can be distinguished from actual playback. States are `empty`,
  `uploading`, `armed`, `playing`, `stopped`, and `finished`.
- `scrshot [file]` saves the screen the LCD shows: bank 5, or bank 7 while
  the 128K shadow screen is selected. A `.scr` name writes the raw 6912
  bytes (bitmap + attributes); any other name must end in `.png` and gets a
  320x256 PNG with a 32-pixel border in the current border colour. FLASH
  cells are drawn unswapped. Without a name the file is
  `zx-YYYYmmdd-HHMMSS.png` in the current directory. The RP snapshots the
  screen and border when the first chunk is requested, so a screen that
  changes during the transfer (about 0.2 s) does not tear. The Z80 keeps running.
- `quit`/closing the host tool leaves the uploaded tape and playback intact.

For a small example, upload `tests/tape_hello.tap`; its BASIC program prints
`TAPE OK` after loading.

Upload the TAP, then issue `LOAD ""` on the Spectrum. Uploading while the ROM is
already waiting also works: committing the file starts a fresh pilot signal on
its next loader instruction. After pressing the RZ80 reset button (GPIO38), the file is retained but
stopped; use `rewind` to arm it again. Resetting/power-cycling the RP discards it.

## TR-DOS disks

The firmware emulates a Beta 128 interface with TR-DOS 5.03 (`roms/trdos.rom`).
The default editor ROM is the Pentagon 128 one (`roms/128p-0.rom`): its menu has
a **TR-DOS** item in place of Tape Tester. From BASIC, `RANDOMIZE USR 15616`
enters TR-DOS as usual (from 48 BASIC, note the menu's 48 BASIC locks 128K
paging, so 128K software should be started from the TR-DOS item or 128 BASIC).
In TR-DOS, `RUN` boots the disk's `boot` file and `LIST` shows the catalog.
Build with `-DZX_PENTAGON_ROM=OFF` for the original Spectrum 128 menu.

- `disk <file> [A|B|C|D] [ro]` mounts a `.trd` or `.scl` image, in drive A unless
  a drive is given. SCL is converted to TRD on the host (files laid out from
  track 1, catalog and disk info sector written as TR-DOS would). The empty tail
  of the image is not sent: the RP reads unwritten sectors as zeros. `ro`
  write-protects the drive. A `.zip` mounts its first `.trd` or `.scl` entry,
  chosen as for tapes; the drive shows that entry's name.
- `eject [A|B|C|D]` empties a drive (A by default); `disks` lists them; `status`
  shows the tape and the disks.
- `blank [A|B|C|D] [label]` mounts a freshly formatted 80-track double-sided disk.

Images live in the last 4 MiB of the RP's flash, one 1 MiB slot per drive, so
mounts survive an RP reset and reflashing the firmware. Mounting erases and
programs only the 4 KiB flash blocks that differ, holding the Z80 for each
(~50 ms). A full 640 KiB disk uploads in about 18 s, limited by the CMSIS-DAP
probe's RTT bandwidth (~35 KiB/s); remounting the same image costs the transfer
only.

TR-DOS writes (SAVE, FORMAT, MOVE) go to a one-block RAM cache and reach flash
after the drive has been idle for 0.5 s, on a mount change, or at an RZ80
reset; `disks` reports pending writes. Each flash write holds the Z80 for one
block erase. Power loss within that half second loses the last writes.

The WD1793 completes commands at once: DRQ is ready when TR-DOS polls, and disk
rotation appears only as 300 rpm index pulses (TR-DOS uses them to detect a
disk) and as the Write Track timeout. Read/Write Sector (single and multiple),
Read Address, Restore/Seek/Step with verify, Write Track (format) and Force
Interrupt are emulated; Read Track ends immediately with no data. Copy
protection that depends on real track layout or timing will not work.

TR-DOS 5.03 quirk: the first time a drive is used, its drive detection writes
50h into a variable that SAVE has already set, so the first `SAVE ... CODE` to
a fresh drive records its start address 80 too high (the data itself is
right). Touch the drive first, e.g. `CAT "b:"`. The host emulator test
reproduces this with the stock ROM.

## Playback and scope

The receiver is `ZxTapeRtt`; its protocol parser is `ZxTapeProtocol`. The tape
object belongs to `Rp2350ZxEnv`. All transfer/control/playback mutation happens
on core0 between bus requests. Upload/control processing is bounded per poll;
no tape data is streamed in real time from the PC.

Each TAP block contains a little-endian length followed by flag, payload and
checksum. The RP generates 8063 header or 3223 data pilot pulses of 2168 T states,
667/735-T-state sync pulses, and two 855/1710-T-state pulses per zero/one bit.
Data is sent MSB first, including the TAP's original flag/checksum bytes.
The ROM retains responsibility for accepting a flag, writing memory and checking
its XOR checksum; the upload CRC only protects the host-to-RP transfer.

This first version supports the **standard ROM LD-BYTES routine at 0556..0604**
in the supplied 48K ROM and 128K companion BASIC ROM. Firmware verifies all
175 routine bytes before applying its instruction timing profile. Z80 M1 fetches
advance a virtual pulse clock using executed instruction timings and resolved
conditional branches; IN samples partway through its instruction. WAIT time,
RTT pauses and the configured physical clock do not distort that virtual clock.
In normal mode, no memory is loaded directly as a shortcut: the real RZ80 ROM reads EAR bit 6
and decodes the pulses itself, driving the border through normal OUT instructions.

A block begins on loader entry and waits between blocks until the next ROM load
request. This accommodates the slow development CPU and ROM header processing
without racing ahead during BASIC/editor work. Returning early from the loader
skips the rest of the current block. Custom machine-code loaders, TZX, recording,
and physical tape/audio I/O are outside this version's scope.

For fast loading:

```text
tape> mode fast
tape> tape /path/to/game.tap
```

Then issue `LOAD ""` on the Spectrum. `mode normal` restores pulse playback.

## Wire protocol

Every frame: `ZT`, version byte 1, opcode byte, sequence u32 LE, payload length
u16 LE, payload, CRC32 of header+payload (u32 LE). Payload limit is 2052 bytes
(tape chunks use 516).
Responses use opcode OR 80h, the same sequence, and a JSON payload containing
`ok` and status. A rejected command has `ok:false`. The receiver caches the last
response so retransmitting a request does not repeat commit/rewind actions.
Malformed frames resynchronize; partial frames expire after 400 ms. The host
keeps one request outstanding and retries timeouts up to three attempts.

| Opcode | Payload |
| --- | --- |
| 1 BEGIN | total size u32, file CRC32 u32 |
| 2 CHUNK | byte offset u32, 1..512 bytes |
| 3 COMMIT | empty |
| 4 STOP | empty |
| 5 REWIND | empty |
| 6 STATUS | empty |
| 7 MODE | u8: 0 normal, 1 fast |
| 8 RESET | empty; acknowledges a queued RZ80 reset |
| 10h DISK BEGIN | drive u8, flags u8 (bit 0 read-only), size u32, CRC32 u32, name (≤24 bytes) |
| 11h DISK CHUNK | byte offset u32, 1..2048 bytes; short reply |
| 12h DISK COMMIT | empty; mounts after size/CRC check |
| 13h DISK EJECT | drive u8 |
| 14h DISK STATUS | empty |
| 20h SCREEN | offset u16; binary reply, see below |

SCREEN is the one opcode with a binary reply: ok u8, border u8 (0..7), screen
bank u8 (5 or 7), 0 u8, offset u16, then up to 768 screen bytes. Offset 0
copies the displayed screen and border into a snapshot on the RP; offsets
768..6144 read that snapshot. ok is 0 for an offset past the screen, before
any snapshot, or without a screen source.

Disk replies list all four drives. The host keeps up to three disk chunks in
flight (the RP's RTT down buffer is 8 KiB); replies arrive in order, and a lost
one aborts the upload instead of retrying.

The RP rejects invalid sizes, noncontiguous chunks, incomplete or corrupt
uploads, and malformed block lengths. A file is never played while uploading.
If an upload is interrupted, retry `tape <file>` to start a new upload.

Run `python3 tests/test_tape_fast.py` to execute the real ROM byte loop with
the fast overlay for LOAD, VERIFY, bad flags/checksums, short blocks and
consecutive blocks.

Run `python3 tests/test_tape.py` for transfer, pulse, instruction-clock,
resynchronization and control regressions with sanitizers.

Run `python3 tests/test_disk.py` (`make test-disk`) for the disk store and
WD1793, and an end-to-end run of the real 48 and TR-DOS ROMs on z80emu
(`Z80EMU`, default `~/Projects/speccy/z80emu`): `RANDOMIZE USR 15616`, `RUN`
of a `boot` from a converted SCL, and a SAVE checked in the catalog.
`tests/test_rom.py` covers the Beta 128 paging in the production environment.

References: [standard tape pulse specification](https://www.worldofspectrum.net/TZXformat.html)
and [ROM loader disassembly](https://www.skoolkit.ca/disassemblies/rom/hex/asm/0556.html).

On-board checks (2026-10-07, RZ80 at 1 MHz): the actual standard ROM loader
successfully decoded bytes 42h, 19h, A5h and returned carry set from a synthetic
buffered data block. A full 262,144-byte/four-block file uploaded and committed
with matching CRC; stop, rewind and status also passed. Its upload took 51.55 s
with OpenOCD's original 100 ms polling; `rtt.cfg` now requests 10 ms polling.
The normal 128K firmware was restored after the isolated loader test.

Fast late-upload check (2026-10-07, RZ80 at 1 MHz): the real ROM loader
loaded 42h, 19h, A5h with carry set in 1,982 microseconds; status reported
`fast_blocks: 1`, `normal_blocks: 0`. Production firmware with the fix was
restored, and the original 42,957-byte TAP was re-uploaded and armed in fast mode.
