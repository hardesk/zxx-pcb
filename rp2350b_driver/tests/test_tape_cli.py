#!/usr/bin/env python3
"""Check tape filename completion, shell quoting, real terminal keys and
media inside .zip archives."""
import importlib.util
import os
from pathlib import Path
import pty
import select
import shlex
import subprocess
import sys
import tempfile
import time
import zipfile
root=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('zx_media',root/'tools/zx_media.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
with tempfile.TemporaryDirectory() as folder:
    path=Path(folder)
    (path/'game file.tap').touch()
    (path/'levels with spaces').mkdir()
    (path/'levels with spaces'/'part 2.tap').touch()
    (path/'taps').mkdir()
    for n in ('one.tap','two.tap','pack.zip'):(path/'taps'/n).touch()
    # First matching entry in archive order, in a subdirectory, macOS junk skipped.
    tap=bytes([3,0,0xff,1,2]);(path/'zips').mkdir()
    with zipfile.ZipFile(path/'zips'/'game.zip','w') as z:
        z.writestr('__MACOSX/Game/._a.tap',b'x');z.writestr('Game/readme.txt',b'')
        z.writestr('Game/Tapes/A.TAP',tap);z.writestr('Game/Tapes/b.tap',b'')
    assert module.media_file(path/'zips'/'game.zip',('.tap',))==(tap,'A.TAP')
    with zipfile.ZipFile(path/'zips'/'disk.zip','w') as z:z.writestr('d/demo.trd',b'boot    B'+bytes(4096))
    image,name=module.disk_image(path/'zips'/'disk.zip')
    assert name=='demo.trd' and image[:9]==b'boot    B'
    try:module.media_file(path/'zips'/'disk.zip',('.tap',));raise AssertionError('no TAP in disk.zip')
    except ValueError as error:assert 'd/demo.trd' in str(error)
    previous=Path.cwd();os.chdir(path)
    try:
        assert module.command_completions('tape ga')==["tape 'game file.tap'"]
        assert shlex.split(module.command_completions('tape "game f')[0])==['tape','game file.tap']
        directory=module.command_completions('tape lev')[0]
        assert shlex.split(directory)==['tape','levels with spaces/']
        assert shlex.split(module.command_completions(directory+'pa')[0])==['tape','levels with spaces/part 2.tap']
        assert module.command_completions('tape nonexistent/')==[]
        assert module.command_completions('mo')==['mode normal','mode fast']
        assert shlex.split(module.command_completions('tape '+str(path)+'/ga')[0])==['tape',str(path/'game file.tap')]
        if module.readline is not None:
            # A PTY exercises actual Tab and Up-arrow handling, not just the callback.
            master,slave=pty.openpty()
            code=f"import runpy; m=runpy.run_path({str(root/'tools/zx_media.py')!r}); m['setup_terminal'](); print('FIRST='+input('first> ')); print('SECOND='+input('second> '))"
            child=subprocess.Popen([sys.executable,'-c',code],stdin=slave,stdout=slave,stderr=slave,cwd=path)
            os.close(slave);output=bytearray()
            def until(marker):
                end=time.monotonic()+5
                while marker not in output:
                    if time.monotonic()>end:raise AssertionError(output.decode(errors='replace'))
                    if select.select([master],[],[],.1)[0]:output.extend(os.read(master,4096))
            try:
                until(b'first> ');os.write(master,b'tape taps/\t')
                # One Tab on a directory lists its entries by name.
                until(b'one.tap');assert b'two.tap' in output and b'pack.zip' in output
                assert b'tape taps/one.tap' not in output
                os.write(master,b'\x15tape ga\t\n')
                until(b'second> ');os.write(master,b'\x1b[A\n')
                until(b"SECOND=tape 'game file.tap'")
                child.wait(timeout=2)
                assert child.returncode==0 and b"FIRST=tape 'game file.tap'" in output
            finally:
                if child.poll() is None:child.kill();child.wait()
                os.close(master)
    finally:os.chdir(previous)
print('PASS: filename/directory completion, one-Tab directory listing, spaces, open quotes, command completion, Tab and Up history, TAP/TRD in .zip')
