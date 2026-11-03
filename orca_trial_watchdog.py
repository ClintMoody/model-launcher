#!/usr/bin/env python3
"""Independent last-resort restoration if Orca trial hangs or loses its worker.

A separate systemd unit owns this watchdog, so a killed trial process cannot
leave Orca running indefinitely. It only acts when the trial is not already
verified restored. It is deliberately single-use and time-bounded.
"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

runtime = pathlib.Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
result = runtime / 'orca-trial-result.json'


def state():
    try:
        return json.loads(result.read_text())
    except (OSError, ValueError):
        return {}


def active(name):
    return subprocess.run(['systemctl', '--user', 'is-active', name], capture_output=True,
                          text=True).stdout.strip() == 'active'


def stock_healthy():
    if not active('vllm-llm.service') or active('qwen27-orca.service'):
        return False
    try:
        with urllib.request.urlopen('http://127.0.0.1:8091/v1/models', timeout=8) as r:
            ids = {x['id'] for x in json.load(r)['data']}
        return 'local-model' in ids and 'qwen3.8-27b' in ids
    except Exception:
        return False


def main():
    # The trial itself has up to 15 minutes for Orca boot and 10 minutes for
    # stock restoration; this backstop acts after 30 minutes at the latest.
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        s = state()
        if s.get('finished') and s.get('restore_ok') and stock_healthy():
            print('watchdog: verified stock restoration; no action', flush=True)
            return
        trial = active('orca-live-trial.service')
        if s.get('finished') and not s.get('restore_ok') or (not trial and s and not stock_healthy()):
            print('watchdog: trial ended without stock health; restoring', flush=True)
            break
        time.sleep(10)
    else:
        print('watchdog: deadline expired; stopping trial before restoration', flush=True)
        subprocess.run(['systemctl', '--user', 'stop', 'orca-live-trial.service'], timeout=40)
    if stock_healthy():
        print('watchdog: stock already healthy', flush=True)
        return
    for attempt in range(2):
        print('watchdog: stock restore attempt', attempt + 1, flush=True)
        try:
            job = subprocess.run([str(pathlib.Path.home() / '.local/bin/llm-switch'), '27b', '--force'],
                                 text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=780)
            print('watchdog: switch return', job.returncode, job.stdout[-2000:], flush=True)
            if stock_healthy():
                print('watchdog: stock restored', flush=True)
                return
        except Exception as exc:
            print('watchdog: error', repr(exc), flush=True)
        time.sleep(15)
    print('watchdog: FAILED to verify stock restoration', flush=True)
    sys.exit(1)


if __name__ == '__main__':
    main()
