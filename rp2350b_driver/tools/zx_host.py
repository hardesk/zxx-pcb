#!/usr/bin/env python3
"""Host side of the RP2350 driver: RZ80 keyboard window and tape/disk media.

Keyboard (RTT channel 1): a focused window sends real key-down / key-up state,
so ZX keys are held exactly as long as you hold them: games, chords and
simultaneous keys work. Physical keys are sent unshifted; host Shift = Caps
Shift (0x100), host Ctrl = Symbol Shift (0x101), as on a real Spectrum. F1/F2
also act as Caps/Symbol Shift. F10 resets the RZ80. Focus loss releases
everything. Spectrum conversion stays on the RP.

Media (RTT channel 2): uploads a buffered TAP and controls its playback, and
mounts TRD/SCL disk images in drives A..D (stored in RP flash, so they survive
an RP reset). Either may also be the first matching file anywhere inside a
.zip. `scrshot` saves the displayed Spectrum screen as PNG or raw .scr.

Without a command it opens the keyboard window and the zx> prompt together
(or one of them with --keyboard-only / --media-only). A command on the
command line runs once on the media channel, without a window.
Python standard library only (tkinter for the keyboard window).
"""
import argparse
import io
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import zipfile
import zlib

# readline adds Up/Down command recall to input() on macOS and Linux.
try:
    import readline
except ImportError:
    readline = None

HEADER = struct.Struct('<2sBBIH')
MAX_PAYLOAD = 2052  # Request payload limit (disk chunk + offset).
DISK_CHUNK = 2048   # Tape chunks stay 512 bytes for older firmware.
DISK_WINDOW = 3     # Chunks in flight; the RP's 8 KiB RTT down buffer holds three.
MAX_REPLY = 1024    # Disk status replies are longer than requests.
DRIVES = 'ABCD'
PROMPT = 'zx> '
COMMANDS = ('tape <tap|zip-file>, stop, rewind, reset, mode normal|fast, '
            'disk <trd|scl|zip-file> [A|B|C|D] [ro], eject [A|B|C|D], blank [A|B|C|D] [label], '
            'disks, scrshot [file.png|file.scr], status, quit')

# TR-DOS geometry: 80 cylinders x 2 sides x 16 sectors of 256 bytes.
SECTOR = 256
TRD_SIZE = 80 * 2 * 16 * SECTOR
TRD_SECTORS = TRD_SIZE // SECTOR

# Screenshots: the 6912-byte screen in 768-byte chunks, PNG with a border.
SCREEN_SIZE = 6912
SCREEN_CHUNK = 768
PNG_BORDER = 32
# Spectrum colours 0..7 normal, 8..15 BRIGHT (black stays black).
PALETTE = [(0, 0, 0), (0, 0, 0xd7), (0xd7, 0, 0), (0xd7, 0, 0xd7),
           (0, 0xd7, 0), (0, 0xd7, 0xd7), (0xd7, 0xd7, 0), (0xd7, 0xd7, 0xd7),
           (0, 0, 0), (0, 0, 0xff), (0xff, 0, 0), (0xff, 0, 0xff),
           (0, 0xff, 0), (0, 0xff, 0xff), (0xff, 0xff, 0), (0xff, 0xff, 0xff)]


def command_completions(line):
    """Complete the whole command, quoting paths so shlex can read them back."""
    commands = ('tape ', 'disk ', 'eject', 'blank', 'disks', 'scrshot ', 'stop', 'rewind', 'status',
                'reset', 'mode normal', 'mode fast', 'quit')
    verb = next((v for v in ('tape ', 'disk ', 'scrshot ') if line.startswith(v)), None)
    if verb is None:
        return [command for command in commands if command.startswith(line)]
    raw = line[len(verb):].lstrip()
    try:
        words = shlex.split(raw)
    except ValueError:
        # Tab is often pressed before the closing filename quote is typed.
        if not raw.startswith(('"', "'")):
            return []
        try:
            words = shlex.split(raw + raw[0])
        except ValueError:
            return []
    prefix = words[0] if len(words) == 1 else raw
    directory, name = os.path.split(prefix)
    try:
        entries = sorted(Path(directory or '.').expanduser().iterdir(), key=lambda p: p.name)
        matches = []
        for entry in entries:
            if not entry.name.startswith(name) or (entry.name.startswith('.') and not name.startswith('.')):
                continue
            path = os.path.join(directory, entry.name) if directory else entry.name
            if entry.is_dir():
                path += os.sep
            matches.append(verb + shlex.quote(path))
        return matches
    except OSError:
        return []


def show_choices(line, matches):
    """List ambiguous completions by their last path part (or command name)
    in columns, then redraw the prompt and the line being edited."""
    names = []
    for match in matches:
        words = shlex.split(match)
        if words[0] in ('tape', 'disk', 'scrshot') and len(words) == 2:
            path = words[1]
            match = path.rstrip('/').rsplit('/', 1)[-1] + ('/' if path.endswith('/') else '')
        names.append(match)
    width = max(len(name) for name in names) + 2
    columns = max(1, shutil.get_terminal_size().columns // width)
    print()
    for row in range(0, len(names), columns):
        print(''.join(name.ljust(width) for name in names[row:row + columns]).rstrip())
    sys.stdout.write(PROMPT + readline.get_line_buffer())
    sys.stdout.flush()


def setup_terminal():
    if readline is None:
        return
    matches = []

    def complete(text, state):
        if state == 0:
            matches[:] = command_completions(text)
            if len(matches) > 1:
                # Insert what all matches share; if that adds nothing, list
                # them now (one Tab, short names) instead of the editor's
                # second-Tab list of whole command lines.
                common = os.path.commonprefix(matches)
                if len(common) > len(text):
                    matches[:] = [common]
                else:
                    show_choices(text, matches)
                    matches[:] = []
        return matches[state] if state < len(matches) else None

    # Treat the whole prefix as one completion, including quoted filenames.
    readline.set_completer_delims('\n')
    readline.set_completer(complete)
    if getattr(readline, 'backend', '') == 'editline' or 'libedit' in (readline.__doc__ or ''):
        readline.parse_and_bind('bind ^I rl_complete')
    else:
        readline.parse_and_bind('tab: complete')


def screen_png(screen, border):
    """PNG of a 6912-byte Spectrum screen (FLASH shown unswapped), framed by
    PNG_BORDER pixels of the border colour."""
    width, height = 256 + 2 * PNG_BORDER, 192 + 2 * PNG_BORDER
    edge = bytes(PALETTE[border & 7]) * PNG_BORDER
    rows = []
    for _ in range(PNG_BORDER):
        rows.append(b'\0' + bytes(PALETTE[border & 7]) * width)
    for y in range(192):
        # Bitmap address: y7 y6 y2 y1 y0 y5 y4 y3 x4..x0.
        line = ((y & 0xc0) << 5) | ((y & 7) << 8) | ((y & 0x38) << 2)
        row = bytearray(b'\0' + edge)
        for column in range(32):
            attribute = screen[6144 + (y >> 3) * 32 + column]
            bright = 8 if attribute & 0x40 else 0
            ink = bytes(PALETTE[(attribute & 7) | bright])
            paper = bytes(PALETTE[((attribute >> 3) & 7) | bright])
            bits = screen[line + column]
            for bit in range(7, -1, -1):
                row += ink if bits >> bit & 1 else paper
        row += edge
        rows.append(bytes(row))
    rows.extend(rows[:PNG_BORDER])

    def chunk(kind, data):
        return (struct.pack('>I', len(data)) + kind + data
                + struct.pack('>I', zlib.crc32(kind + data)))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b''.join(rows), 9))
            + chunk(b'IEND', b''))


def frame(op, sequence, payload=b''):
    header = HEADER.pack(b'ZT', 1, op, sequence, len(payload))
    data = header + payload
    return data + struct.pack('<I', zlib.crc32(data))


def validate_tap(data):
    if not data:
        raise ValueError('Empty TAP file')
    position = blocks = 0
    while position < len(data):
        if len(data) - position < 2:
            raise ValueError(f'Truncated TAP length at {position}')
        size = int.from_bytes(data[position:position+2], 'little')
        position += 2
        if size < 2 or size > len(data) - position:
            raise ValueError(f'Invalid/truncated TAP block at {position-2}')
        position += size
        blocks += 1
    return blocks


def disk_info_sector(files, next_free, label):
    """TR-DOS track 0 sector 9: free-space pointer, disk type and label."""
    info = bytearray(SECTOR)
    info[0xe1] = next_free % 16           # first free sector
    info[0xe2] = next_free // 16          # first free logical track
    info[0xe3] = 0x16                     # 80 cylinders, double sided
    info[0xe4] = files
    info[0xe5:0xe7] = (TRD_SECTORS - next_free).to_bytes(2, 'little')
    info[0xe7] = 0x10                     # TR-DOS id
    info[0xea:0xf3] = b' ' * 9
    info[0xf5:0xfd] = label_bytes(label)
    return info


def label_bytes(label):
    return label.encode('ascii', 'replace')[:8].ljust(8, b' ')


def blank_trd(label):
    image = bytearray(16 * SECTOR)
    image[8 * SECTOR:9 * SECTOR] = disk_info_sector(0, 16, label)
    return bytes(image)


def scl_to_trd(data, label):
    """Lay out the SCL's files from track 1 like TR-DOS, with a catalog."""
    if data[:8] != b'SINCLAIR' or len(data) < 13:
        raise ValueError('Not an SCL file (no SINCLAIR signature)')
    count = data[8]
    position = 9 + 14 * count
    if count > 128 or position > len(data) - 4:
        raise ValueError(f'SCL catalog is truncated ({count} files)')
    if sum(data[:-4]) & 0xffffffff != int.from_bytes(data[-4:], 'little'):
        print('Warning: SCL checksum mismatch; converting anyway')
    image = bytearray(TRD_SIZE)
    next_free = 16
    for index in range(count):
        entry = data[9 + 14 * index:9 + 14 * (index + 1)]
        sectors = entry[13]
        size = sectors * SECTOR
        if position + size > len(data) - 4:
            raise ValueError(f'SCL file {index + 1} is truncated')
        if next_free + sectors > TRD_SECTORS:
            raise ValueError('SCL files do not fit on an 80-track double-sided disk')
        image[16 * index:16 * index + 14] = entry
        image[16 * index + 14] = next_free % 16
        image[16 * index + 15] = next_free // 16
        image[next_free * SECTOR:(next_free + sectors) * SECTOR] = data[position:position + size]
        position += size
        next_free += sectors
    image[8 * SECTOR:9 * SECTOR] = disk_info_sector(count, next_free, label)
    return bytes(image)


def media_file(filename, suffixes):
    """Return (bytes, name) of a media file. A .zip yields its first entry
    (archive order, any subdirectory) with one of the suffixes; name is then
    the entry's file name."""
    path = Path(filename).expanduser()
    data = path.read_bytes()
    if path.suffix.lower() != '.zip':
        return data, path.name
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = [info for info in archive.infolist() if not info.is_dir()
                   and not info.filename.startswith('__MACOSX/')
                   and not Path(info.filename).name.startswith('._')]
        found = [info for info in entries if Path(info.filename).suffix.lower() in suffixes]
        if not found:
            listing = ', '.join(info.filename for info in entries) or 'nothing'
            raise ValueError(f'{path.name}: no {"/".join(suffixes)} file inside (has {listing})')
        others = f' (first of {len(found)})' if len(found) > 1 else ''
        print(f'{path.name}: using {found[0].filename}{others}')
        return archive.read(found[0]), Path(found[0].filename).name


def disk_image(filename):
    """Return (TRD bytes to upload, name): SCL converted, empty tail trimmed.

    The RP reads past the uploaded size as zeros, so trimming only saves time."""
    data, name = media_file(filename, ('.trd', '.scl'))
    path = Path(name)
    if data[:8] == b'SINCLAIR':
        data = scl_to_trd(data, path.stem)
    elif path.suffix.lower() not in ('.trd', ''):
        raise ValueError(f'{path.name}: expected a .trd or .scl image')
    if not data or len(data) > TRD_SIZE:
        raise ValueError(f'TRD is {len(data)} bytes; expected 1..{TRD_SIZE}')
    if len(data) % SECTOR:
        data += bytes(SECTOR - len(data) % SECTOR)
    end = len(data.rstrip(b'\0'))
    end = max(16 * SECTOR, -(-end // SECTOR) * SECTOR)
    return data[:end].ljust(16 * SECTOR, b'\0'), name


def parse_drive(word):
    drive = word.upper().rstrip(':')
    if len(drive) != 1 or drive not in DRIVES:
        raise ValueError(f'Drive must be one of {", ".join(DRIVES)}')
    return DRIVES.index(drive)


def format_disks(result):
    if not result.get('disk'):
        return 'Firmware has no disk support.'
    lines = []
    for drive in result['drives']:
        if drive['present']:
            flags = ' (read-only)' if drive['write_protect'] else ''
            lines.append(f"{drive['drive']}: {drive['name']}  {drive['size']} bytes{flags}")
        else:
            lines.append(f"{drive['drive']}: empty")
    if result.get('uploading', -1) >= 0:
        lines.append(f"Uploading to {DRIVES[result['uploading']]}: {result['received']} bytes")
    if result.get('dirty'):
        lines.append('Unsaved sector writes are pending (flushed after 0.5 s of drive inactivity).')
    return '\n'.join(lines)


class MediaClient:
    def __init__(self, sock):
        self.sock = sock
        self.sequence = secrets.randbits(32)
        self.buffer = bytearray()

    def read_reply(self, op, sequence, raw=False):
        while True:
            while len(self.buffer) >= 2 and self.buffer[:2] != b'ZT':
                del self.buffer[0]
            if len(self.buffer) >= HEADER.size:
                magic, version, response_op, response_seq, size = HEADER.unpack_from(self.buffer)
                if version != 1 or size > MAX_REPLY:
                    del self.buffer[0]
                    continue
                total = HEADER.size + size + 4
                if len(self.buffer) >= total:
                    data = bytes(self.buffer[:total])
                    del self.buffer[:total]
                    if zlib.crc32(data[:-4]) != int.from_bytes(data[-4:], 'little'):
                        continue
                    if response_op == op | 0x80 and response_seq == sequence:
                        payload = data[HEADER.size:-4]
                        return payload if raw else json.loads(payload)
                    continue
            data = self.sock.recv(4096)
            if not data:
                raise ConnectionError('RTT server disconnected')
            self.buffer.extend(data)

    def request(self, op, payload=b'', raw=False):
        """Send with retries; a JSON reply must say ok. raw returns the bytes."""
        self.sequence = (self.sequence + 1) & 0xffffffff
        data = frame(op, self.sequence, payload)
        for attempt in range(3):
            self.sock.sendall(data)
            try:
                result = self.read_reply(op, self.sequence, raw)
                if raw:
                    return result
                if not result.get('ok'):
                    raise ValueError(f'RP rejected command: {result}')
                return result
            except socket.timeout:
                if attempt == 2:
                    raise TimeoutError('No media response. Load/resume the current firmware and '
                                       'start RTT channel 2 on port 9092.') from None

    def pipelined(self, op, payloads, total):
        """Keep DISK_WINDOW requests in flight; the RP answers them in order.

        No retransmission: a lost reply aborts, and the upload is restarted."""
        pending, sent = [], 0
        try:
            for payload in payloads:
                self.sequence = (self.sequence + 1) & 0xffffffff
                self.sock.sendall(frame(op, self.sequence, payload))
                pending.append((self.sequence, len(payload) - 4))
                while len(pending) >= DISK_WINDOW or (pending and sent + sum(n for _, n in pending) == total):
                    sequence, size = pending.pop(0)
                    result = self.read_reply(op, sequence)
                    if not result.get('ok'):
                        raise ValueError(f'RP rejected upload at byte {sent}: {result}')
                    sent += size
                    print(f'\rUploaded {sent}/{total} bytes', end='', flush=True)
        except socket.timeout:
            raise TimeoutError(f'Upload stalled at byte {sent}; run the command again') from None
        finally:
            print()

    def tape(self, filename):
        data, _ = media_file(filename, ('.tap',))
        blocks = validate_tap(data)
        status = self.request(6)
        if len(data) > status['capacity']:
            raise ValueError(f'TAP is {len(data)} bytes; RP capacity is {status["capacity"]} bytes')
        self.request(1, struct.pack('<II', len(data), zlib.crc32(data)))
        for offset in range(0, len(data), 512):
            self.request(2, struct.pack('<I', offset) + data[offset:offset+512])
            print(f'\rUploaded {min(offset+512,len(data))}/{len(data)} bytes', end='', flush=True)
        print()
        result = self.request(3)
        print(f'{blocks} blocks buffered. Armed for the Spectrum ROM loader.')
        return result

    def disk(self, filename, drive=0, write_protect=False, image=None, name=None):
        if image is None:
            image, inner = disk_image(filename)
            name = name or inner
        data = image
        name = (name or Path(filename).name)[:24].encode('ascii', 'replace')
        started = time.monotonic()
        self.request(0x10, struct.pack('<BBII', drive, int(write_protect), len(data), zlib.crc32(data)) + name)
        self.pipelined(0x11, [struct.pack('<I', offset) + data[offset:offset+DISK_CHUNK]
                              for offset in range(0, len(data), DISK_CHUNK)], len(data))
        result = self.request(0x12)
        elapsed = time.monotonic() - started
        print(f'Mounted in drive {DRIVES[drive]} in {elapsed:.1f} s ({len(data)/1024/elapsed:.1f} KiB/s).')
        return result

    def screenshot(self, filename=None):
        """Save the displayed screen: .scr is the raw 6912 bytes, otherwise PNG.
        Offset 0 makes the RP snapshot the screen; later chunks read that copy."""
        if filename is None:
            filename = time.strftime('zx-%Y%m%d-%H%M%S.png')
        path = Path(filename).expanduser()
        if path.suffix.lower() not in ('.png', '.scr'):
            raise ValueError('Usage: scrshot [file.png|file.scr]')
        screen = bytearray()
        for offset in range(0, SCREEN_SIZE, SCREEN_CHUNK):
            reply = self.request(0x20, struct.pack('<H', offset), raw=True)
            if len(reply) < 6 or not reply[0]:
                raise ValueError('RP rejected the screenshot (firmware without scrshot support?)')
            border, bank, reply_offset = reply[1], reply[2], int.from_bytes(reply[4:6], 'little')
            if reply_offset != offset or len(reply) != 6 + min(SCREEN_CHUNK, SCREEN_SIZE - offset):
                raise ValueError(f'Bad screenshot reply at offset {offset}')
            screen += reply[6:]
        path.write_bytes(bytes(screen) if path.suffix.lower() == '.scr' else screen_png(screen, border))
        print(f'Saved {path} (screen bank {bank}, border {border}).')

    def command(self, arguments):
        if not arguments:
            return
        name, *rest = arguments
        if name == 'disk' and 1 <= len(rest) <= 3:
            options = [word.lower() for word in rest[1:]]
            write_protect = 'ro' in options
            drives = [word for word in rest[1:] if word.lower() != 'ro']
            if len(drives) > 1 or options.count('ro') > 1:
                raise ValueError('Usage: disk <trd|scl|zip-file> [A|B|C|D] [ro]')
            self.disk(rest[0], parse_drive(drives[0]) if drives else 0, write_protect)
            print(format_disks(self.request(0x14)))
            return
        if name == 'blank' and len(rest) <= 2:
            drive = parse_drive(rest[0]) if rest else 0
            label = rest[1] if len(rest) > 1 else 'BLANK'
            self.disk(label, drive, image=blank_trd(label), name=f'blank {label}')
            print(format_disks(self.request(0x14)))
            return
        if name == 'eject' and len(rest) <= 1:
            print(format_disks(self.request(0x13, bytes([parse_drive(rest[0]) if rest else 0]))))
            return
        if name == 'disks' and not rest:
            print(format_disks(self.request(0x14)))
            return
        if name == 'scrshot' and len(rest) <= 1:
            self.screenshot(rest[0] if rest else None)
            return
        if name == 'tape' and len(rest) == 1:
            result = self.tape(rest[0])
        elif name == 'mode' and rest in (['normal'], ['fast']):
            result = self.request(7, bytes([rest[0] == 'fast']))
        elif name in ('stop', 'rewind', 'status', 'reset') and not rest:
            result = self.request({'stop': 4, 'rewind': 5, 'status': 6, 'reset': 8}[name])
        else:
            raise ValueError('Commands: ' + COMMANDS)
        print(json.dumps(result, indent=2))
        if name == 'status':
            print(format_disks(self.request(0x14)))


# ---------------------------------------------------------------- keyboard

MAX_KEYS = 16


def packet(keys):
    values = sorted(set(keys) - {0})
    if len(values) > MAX_KEYS:
        raise ValueError("At most 16 simultaneous host keys")
    payload = struct.pack('<16H', *(values + [0] * (MAX_KEYS - len(values))))
    return b'ZK' + payload + bytes([sum(payload) & 255])


def connect_keyboard(host, port):
    """Open the RTT keyboard socket and wait for the RP2350 to acknowledge."""
    sock = socket.create_connection((host, port), timeout=2)
    try:
        sock.sendall(packet([]))
        sock.settimeout(3)
        try:
            if b'K' not in sock.recv(64):
                raise RuntimeError('No keyboard acknowledgement from RP2350.')
        except socket.timeout:
            raise RuntimeError('RTT connected, but RP2350 did not acknowledge input. '
                               'Load the latest firmware, resume the CPU, and check RTT channel 1.') from None
    except BaseException:
        sock.close()
        raise
    sock.setblocking(False)
    return sock


SPECIAL = {
    'Shift_L': 0x100, 'Shift_R': 0x100, 'F1': 0x100,
    'Control_L': 0x101, 'Control_R': 0x101, 'F2': 0x101,
    'Left': 0x102, 'Down': 0x103, 'Up': 0x104, 'Right': 0x105,
    'BackSpace': 0x106, 'Delete': 0x106, 'Escape': 0x107,
    'Return': 0x108, 'KP_Enter': 0x108, 'Tab': 0x10a, 'F10': 0x10b,
    'space': 0x20,
}
# Keysym name -> character on the *unshifted* physical key (US layout), so a
# key keeps one identity whether or not Shift was down at press/release time.
PUNCT = {
    'minus': '-', 'equal': '=', 'bracketleft': '[', 'bracketright': ']',
    'backslash': '\\', 'semicolon': ';', 'apostrophe': "'", 'comma': ',',
    'period': '.', 'slash': '/', 'grave': '`',
    'exclam': '1', 'at': '2', 'numbersign': '3', 'dollar': '4', 'percent': '5',
    'asciicircum': '6', 'ampersand': '7', 'asterisk': '8', 'parenleft': '9',
    'parenright': '0', 'underscore': '-', 'plus': '=', 'braceleft': '[',
    'braceright': ']', 'bar': '\\', 'colon': ';', 'quotedbl': "'",
    'less': ',', 'greater': '.', 'question': '/', 'asciitilde': '`',
}
SHIFTED_CHARS = dict(zip('!@#$%^&*()_+{}|:"<>?~', "1234567890-=[]\\;',./`"))
# Windows virtual-key codes are physical and layout-stable for these keys.
WIN_OEM = {0xBA: ';', 0xBB: '=', 0xBC: ',', 0xBD: '-', 0xBE: '.', 0xBF: '/',
           0xC0: '`', 0xDB: '[', 0xDC: '\\', 0xDD: ']', 0xDE: "'"}
NAMES = {0x100: 'CAPS', 0x101: 'SYM', 0x102: '←', 0x103: '↓', 0x104: '↑',
         0x105: '→', 0x106: 'DEL', 0x107: 'ESC', 0x108: 'ENTER', 0x10a: 'TAB',
         0x10b: 'RESET', 0x20: 'SPACE'}


def host_code(keysym, char, keycode, windows):
    """Map a Tk key event to the host key identity the RP expects (or None)."""
    if keysym in SPECIAL:
        return SPECIAL[keysym]
    if windows:
        if 0x30 <= keycode <= 0x39 or 0x41 <= keycode <= 0x5A:
            return ord(chr(keycode).lower())
        if keycode in WIN_OEM:
            return ord(WIN_OEM[keycode])
    if keysym in PUNCT:
        return ord(PUNCT[keysym])
    for c in (keysym, char):
        if c and len(c) == 1 and 32 < ord(c) <= 126:
            return ord(SHIFTED_CHARS.get(c, c).lower())
    return None  # Cmd/Alt/Caps Lock/unmapped keys are ignored.


class KeyState:
    """Held-key set with autorepeat suppression.

    Windows repeats as extra presses (ignored while held). X11 and macOS (Tk
    inserts a KeyRelease before each repeated KeyPress) repeat as release+press
    pairs. Releases are therefore confirmed only after a short grace period and
    cancelled if the same key is pressed again within it; otherwise every
    repeat would briefly release the key on the Spectrum.
    """

    def __init__(self, release_grace=0.04):
        self.grace = release_grace
        self.held = {}            # keycode -> host code
        self.pending = {}         # keycode -> time of tentative release

    def press(self, keycode, code, now):
        # macOS keycodes embed the character, so a repeat may arrive under a
        # different keycode if a modifier changed; match pending by host code.
        repeat = next((k for k in self.pending
                       if k == keycode or self.held.get(k) == code), None)
        if repeat is not None:
            del self.pending[repeat]
            return False          # Autorepeat release+press pair
        if keycode in self.held:
            return False          # Windows autorepeat
        self.held[keycode] = code
        return True

    def release(self, keycode, code, now):
        if keycode not in self.held:
            # macOS packs the character into keycode, which can change if a
            # modifier changed mid-hold; fall back to the host identity.
            keycode = next((k for k, v in self.held.items() if v == code), None)
            if keycode is None:
                return False
        if self.grace:
            self.pending[keycode] = now
            return False
        del self.held[keycode]
        return True

    def tick(self, now):
        done = [k for k, t in self.pending.items() if now - t >= self.grace]
        for k in done:
            del self.pending[k]
            del self.held[k]
        return bool(done)

    def clear(self):
        changed = bool(self.held)
        self.held.clear()
        self.pending.clear()
        return changed

    def keys(self):
        return sorted(set(self.held.values()))[:MAX_KEYS]


class KeyboardWindow:
    """The RZ80 keyboard window (Tk owns the main thread of its process)."""

    def __init__(self, sock):
        import tkinter as tk  # Only the keyboard needs Tk.
        self.sock = sock
        self.root = root = tk.Tk()
        self.windows = root.tk.call('tk', 'windowingsystem') == 'win32'
        self.state = KeyState()
        self.alive = True
        self.last_send = 0.0
        self.last_ack = time.monotonic()
        self.sent = None

        root.title('RZ80 keyboard')
        root.geometry('420x130')
        root.configure(bg='#202020')
        self.status = tk.Label(root, text='Focus this window and play.  Shift=CAPS  Ctrl=SYM  F10=reset',
                               fg='#9c9', bg='#202020', font=('TkDefaultFont', 11))
        self.status.pack(pady=(14, 6))
        self.view = tk.Label(root, text='—', fg='white', bg='#202020', font=('TkFixedFont', 18, 'bold'))
        self.view.pack()
        root.bind('<KeyPress>', self.on_press)
        root.bind('<KeyRelease>', self.on_release)
        root.bind('<FocusOut>', lambda e: self.update(self.state.clear()))
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(1, self.tick)
        root.focus_force()

    def on_press(self, e):
        code = host_code(e.keysym, e.char, e.keycode, self.windows)
        if code is not None:
            self.update(self.state.press(e.keycode, code, time.monotonic()))
        return 'break'            # Stop Tab focus traversal, F10 menu, etc.

    def on_release(self, e):
        code = host_code(e.keysym, e.char, e.keycode, self.windows)
        if code is not None:
            self.update(self.state.release(e.keycode, code, time.monotonic()))
        return 'break'

    def update(self, changed):
        if not self.alive:
            return
        keys = self.state.keys()
        if changed and keys != self.sent:
            self.send(keys)
            self.view.config(text=' '.join(NAMES.get(k, chr(k).upper()) for k in keys) or '—')

    def send(self, keys):
        try:
            self.sock.sendall(packet(keys))
        except OSError as error:
            self.fail(f'Send failed: {error}')
            return
        self.sent, self.last_send = keys, time.monotonic()

    def tick(self):
        if self.alive:
            self.poll()
        if self.alive:
            self.root.after(5, self.tick)

    def poll(self):
        now = time.monotonic()
        try:
            while True:
                data = self.sock.recv(4096)
                if not data:
                    return self.fail('RTT server disconnected.')
                if b'K' in data:
                    self.last_ack = now
        except (BlockingIOError, InterruptedError):
            pass
        except OSError as error:
            return self.fail(f'Receive failed: {error}')
        if now - self.last_ack > 3:
            return self.fail('RP2350 stopped acknowledging keyboard input.')
        self.update(self.state.tick(now))
        if now - self.last_send >= 0.1:      # Keepalive; firmware times out at 500 ms.
            self.send(self.state.keys())

    def fail(self, message):
        self.alive = False
        self.state.clear()
        self.status.config(text=message, fg='#f66')
        self.view.config(text='disconnected')
        self.root.unbind('<KeyPress>')
        self.root.unbind('<KeyRelease>')

    def close(self):
        try:
            self.sock.sendall(packet([]))
        except OSError:
            pass
        self.root.destroy()


# ---------------------------------------------------------------- main

def run_prompt(client):
    setup_terminal()
    print('Commands: ' + COMMANDS)
    print('Tab completes filenames and commands; Up/Down recalls history.')
    print('Leaving this tool keeps the buffered tape and mounted disks on the RP.')
    client.command(['status'])
    while True:
        try:
            words = shlex.split(input(PROMPT), posix=os.name != 'nt')
            if os.name == 'nt':
                words = [w[1:-1] if len(w)>1 and w[0]==w[-1] and w[0] in '\"\'' else w for w in words]
            if words in (['quit'], ['exit']):
                break
            client.command(words)
        except (ValueError, OSError) as error:
            print(error)
        except (EOFError, KeyboardInterrupt):
            print()
            break


def run_keyboard(sock):
    window = KeyboardWindow(sock)
    # SIGTERM from the zx> prompt (or anyone) closes the window cleanly, so
    # the RP gets an empty key state rather than waiting for its timeout.
    signal.signal(signal.SIGTERM, lambda *_: window.close())
    print(KEYBOARD_READY, flush=True)
    window.root.mainloop()


KEYBOARD_READY = 'RP2350 keyboard acknowledged.'


def start_keyboard_window(args):
    """Open the keyboard window in a child process of this script: tkinter's
    input hook would otherwise run Tk from the prompt's input() call. The
    child shares the terminal, so Ctrl-C reaches both."""
    child = subprocess.Popen([sys.executable, os.path.abspath(__file__), '--keyboard-only',
                              '--host', args.host, '--keyboard-port', str(args.keyboard_port)],
                             stdout=subprocess.PIPE, text=True)
    if not child.stdout.readline().startswith(KEYBOARD_READY):
        child.wait()   # It printed its error to the shared stderr.
        raise RuntimeError('The keyboard window did not start (see above); '
                           'use --media-only for the zx> prompt alone.')
    print(KEYBOARD_READY + ' Focus the RZ80 keyboard window to type on the Spectrum.')
    return child


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--keyboard-port', type=int, default=9091, help='RTT channel 1 server (default 9091)')
    parser.add_argument('--media-port', type=int, default=9092, help='RTT channel 2 server (default 9092)')
    only = parser.add_mutually_exclusive_group()
    only.add_argument('--keyboard-only', action='store_true', help='just the keyboard window')
    only.add_argument('--media-only', action='store_true', help='just the zx> prompt')
    parser.add_argument('command', nargs='*', help='run one media command and exit (no window)')
    args = parser.parse_args()
    if args.command and args.keyboard_only:
        parser.error('a command needs the media channel; drop --keyboard-only')

    if args.keyboard_only:
        sock = connect_keyboard(args.host, args.keyboard_port)
        try:
            run_keyboard(sock)
        finally:
            sock.close()
        return
    # The prompt quitting closes the window; closing the window leaves the prompt.
    window = None if args.media_only or args.command else start_keyboard_window(args)
    try:
        with socket.create_connection((args.host, args.media_port), timeout=3) as sock:
            sock.settimeout(3)
            client = MediaClient(sock)
            if args.command:
                client.command(args.command)
            else:
                run_prompt(client)
    finally:
        if window is not None and window.poll() is None:
            window.terminate()
            try:
                window.wait(2)
            except subprocess.TimeoutExpired:
                window.kill()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, RuntimeError) as error:
        raise SystemExit(str(error))
