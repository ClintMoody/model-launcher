#!/usr/bin/env python3
"""Out-of-launcher switch supervisor. Run only via a transient user systemd unit.

The switcher owns rollback and cross-process flock. This process owns its log and
completion record, and survives a restart of llm-launcher.service.
"""
import fcntl
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

RUNTIME = pathlib.Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
STATE = RUNTIME / 'llm-launcher-switch-state.json'
LOG = RUNTIME / 'llm-launcher-switch.log'
SWITCH = str(pathlib.Path.home() / '.local/bin/llm-switch')

def load():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None

def save(value):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.llm-launcher-state-', dir=STATE.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(value, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, STATE)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def finish_if_current(gen, exit_code):
    """Race-safe completion against preemption and status's dead-unit detector."""
    with (RUNTIME / 'llm-launcher-switch-state.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        state = load()
        if state and state.get('gen') == gen and state.get('running'):
            state.update(running=False, ended=time.time(), exit=exit_code)
            save(state)
            return state
    return None


def run(gen, target, force=False, effort=None, preempt=False):
    args = [SWITCH, target] + (['--force'] if force else []) + ([f'--effort={effort}'] if effort else []) + (['--preempt'] if preempt else [])
    state = load()
    if not state or state.get('gen') != gen or state.get('target') != target:
        return 2
    try:
        with LOG.open('a' if preempt else 'w') as log:
            if preempt:
                log.write(f'\n--- changed mind: switching to {target} instead ---\n')
            log.write(f"$ llm-switch {target}   ({time.strftime('%H:%M:%S')})\n")
            log.flush()
            rc = subprocess.run(args, stdout=log, stderr=subprocess.STDOUT).returncode
            log.write(f"[exit {rc}] {time.strftime('%H:%M:%S')}\n")
    except Exception as exc:
        rc = 1
        with LOG.open('a') as log:
            log.write(f'[worker error] {exc}\n')
    finish_if_current(gen, rc)
    return rc

if __name__ == '__main__':
    if len(sys.argv) < 3:
        sys.exit('usage: switch_worker.py GEN TARGET [--force] [--effort=LEVEL] [--preempt]')
    sys.exit(run(float(sys.argv[1]), sys.argv[2], '--force' in sys.argv[3:],
                 next((x.split('=', 1)[1] for x in sys.argv[3:] if x.startswith('--effort=')), None),
                 '--preempt' in sys.argv[3:]))
