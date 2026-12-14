"""Throwaway prototype. Run `python prototype/probe.py` from the prototype branch on Windows."""
import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
USER = c.WinDLL('user32')
KERNEL = c.WinDLL('kernel32')
KERNEL.OpenProcess.restype = w.HANDLE
KERNEL.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
KERNEL.CloseHandle.argtypes = [w.HANDLE]
USER.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]


def alive(pid):
    handle = KERNEL.OpenProcess(0x100000, False, pid)
    if not handle:
        return False
    try:
        return KERNEL.WaitForSingleObject(handle, 0) == 258
    finally:
        KERNEL.CloseHandle(handle)


def close_console(host, hwnd):
    if host.poll() is not None:
        return
    if not hwnd or not USER.IsWindowVisible(w.HWND(hwnd)):
        raise RuntimeError(f'No visible test console for {host.pid}')
    if not USER.PostMessageW(hwnd, 0x0010, 0, 0):
        raise RuntimeError('WM_CLOSE failed')
    host.wait(timeout=12)


def trial(scenario):
    folder = Path(tempfile.mkdtemp(prefix=f'prototype-beat-{scenario}-'))
    env = dict(os.environ, OMP_DAEMON_DIR=str(folder), PROBE_CASE=scenario)
    env.pop('OMP_DAEMON_TCP', None)
    env.pop('OMP_BASH_SESSION', None)
    print(scenario, folder)
    host = sp.Popen(['conhost.exe', 'pwsh.exe', '-NoProfile', '-File', str(HERE / 'console.ps1')],
                    cwd=HERE, env=env, creationflags=sp.DETACHED_PROCESS)
    beats = folder / 'beats.txt'

    def wait_for(file):
        deadline = time.monotonic() + 30
        while not file.exists() or not file.stat().st_size:
            if (folder / 'error.txt').exists():
                raise RuntimeError((folder / 'error.txt').read_text()[:1400])
            if host.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f'No {file.name}, conhost exit={host.poll()}')
            time.sleep(.2)
        return file.read_text().strip()

    def inspect(*args):
        result = sp.run(['omp', 'ps', args[0], 'prototype-beat', *args[1:]], cwd=HERE,
                        env=env, capture_output=True, encoding='utf-8', errors='replace', timeout=15)
        print(args[0], result.returncode, result.stdout.strip()[:700], result.stderr.strip()[:300])

    shell, hwnd = map(int, wait_for(folder / 'pwsh.pid').split())
    try:
        state = json.loads(wait_for(folder / 'ready.json'))
        print('conhost', host.pid, 'pwsh', shell, state)
        if state['hold'] != 'persist' or state['state'] != 'ready':
            raise RuntimeError('Persistent service did not start')
        wait_for(beats)
        time.sleep(1.2)
        print('before', beats.read_text().splitlines()[-1])
        if scenario == 'exit':
            print('interactive exit code', wait_for(folder / 'exit.code'))
        else:
            if not alive(state['tui']):
                raise RuntimeError('TUI already gone before WM_CLOSE')
            close_console(host, hwnd)
        print('after action', beats.read_text().splitlines()[-1])
        time.sleep(6)
        print('after 6s', beats.read_text().splitlines()[-1], 'pwsh alive', alive(shell),
              'TUI alive', alive(state['tui']), 'daemon alive', alive(state['daemon']))
        inspect('info', '--json')
        inspect('logs', '--lines', '2')
    finally:
        if (folder / 'ready.json').exists() or beats.exists():
            inspect('stop')
        close_console(host, hwnd)


if __name__ == '__main__':
    if sys.argv[1:] == ['beat']:
        with (Path(os.environ['OMP_DAEMON_DIR']) / 'beats.txt').open('w', buffering=1) as output:
            for index in range(120):
                line = f'beat {index} pid={os.getpid()} {time.time():.3f}'
                print(line, file=output)
                print(line)
                time.sleep(1)
    else:
        for case in ('exit', 'close'):
            trial(case)
