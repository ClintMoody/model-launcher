#!/usr/bin/env python3
"""Backstop for the full Orca cutover battery.

Restores stock 27B ONLY when the battery stops without reaching a finished
state. A successful battery deliberately leaves Orca serving, so a 'done'
record with left_serving=27b-orca is not an error and must not be reverted.
"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

RUNTIME = pathlib.Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
RESULT = RUNTIME / 'orca-full-trial-result.json'
TRIAL_UNIT = 'orca-full-trial.service'
SWITCH = str(pathlib.Path.home() / '.local/bin/llm-switch')


def state():
    try:
        return json.loads(RESULT.read_text())
    except (OSError, ValueError):
        return {}


def active(name):
    return subprocess.run(['systemctl', '--user', 'is-active', name],
                          capture_output=True, text=True).stdout.strip() == 'active'


def endpoint_serving():
    try:
        with urllib.request.urlopen('http://127.0.0.1:8091/v1/models', timeout=8) as r:
            return 'local-model' in {m['id'] for m in json.load(r)['data']}
    except Exception:
        return False


def main():
    deadline = time.monotonic() + 3600          # battery includes a long-context probe
    while time.monotonic() < deadline:
        s = state()
        if s.get('finished'):
            print('watchdog: battery finished; left_serving =', s.get('left_serving'), flush=True)
            return
        if s and not active(TRIAL_UNIT):
            print('watchdog: battery unit gone before finishing; restoring stock', flush=True)
            break
        time.sleep(10)
    else:
        print('watchdog: deadline expired; stopping battery', flush=True)
        subprocess.run(['systemctl', '--user', 'stop', TRIAL_UNIT], timeout=60)

    if active('vllm-llm.service') and not active('qwen27-orca.service') and endpoint_serving():
        print('watchdog: stock already serving', flush=True)
        return
    for attempt in range(2):
        print('watchdog: restore attempt', attempt + 1, flush=True)
        try:
            job = subprocess.run([SWITCH, '27b', '--force'], text=True, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=900)
            print('watchdog: switch exit', job.returncode, job.stdout[-1500:], flush=True)
            if active('vllm-llm.service') and endpoint_serving():
                print('watchdog: stock restored', flush=True)
                return
        except Exception as exc:
            print('watchdog: error', repr(exc), flush=True)
        time.sleep(15)
    print('watchdog: FAILED to restore stock', flush=True)
    sys.exit(1)


if __name__ == '__main__':
    main()
