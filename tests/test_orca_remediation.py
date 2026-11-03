#!/usr/bin/env python3
"""Offline lifecycle and integrity regressions: never start a real model."""
import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
import server
import switch_worker as worker
import verify_orca

class TrialGateTests(unittest.TestCase):
    def test_orca_locked_without_separate_live_approval(self):
        with patch.dict('os.environ', {'ORCA_LIVE_TRIAL': ''}):
            code, out = server.start_switch('27b-orca', False)
        self.assertEqual(code, 409)
        self.assertIn('separate approval', out['error'])

class BusyTelemetryTests(unittest.TestCase):
    def test_unknown_not_zero(self):
        self.assertIsNone(server.busy_count(None))
        self.assertIsNone(server.busy_count('garbage'))
        self.assertIsNone(server.busy_count('{"live":{"active":0}}'))
        self.assertEqual(server.busy_count('{"live":{"active":0,"queued":0}}'), 0)
        self.assertEqual(server.busy_count('vllm:num_requests_running{engine="0"} 2\nvllm:num_requests_waiting{engine="0"} 1'), 3)

class IntegrityTests(unittest.TestCase):
    def test_current_bytes_not_marker_alone(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            marker = root / '.verified-c51710d7'
            expected = {}
            for name in ('model.safetensors', 'chat_template.jinja'):
                data = name.encode()
                (root / name).write_bytes(data)
                expected[name] = hashlib.sha256(data).hexdigest()
            marker.write_text('Pinned revision: ' + verify_orca.REVISION + '\n' + '\n'.join(expected.values()))
            with patch.object(verify_orca, 'EXPECTED', expected):
                self.assertTrue(verify_orca.verify(root))
                (root / 'chat_template.jinja').write_bytes(b'tampered')
                with self.assertRaisesRegex(ValueError, 'SHA256 mismatch'):
                    verify_orca.verify(root)
                (root / 'chat_template.jinja').unlink()
                with self.assertRaisesRegex(ValueError, 'missing'):
                    verify_orca.verify(root)

class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.trial_patch = patch.dict('os.environ', {'ORCA_LIVE_TRIAL': '1'})
        self.trial_patch.start(); self.addCleanup(self.trial_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.runtime_patch = patch.object(worker, 'RUNTIME', root)
        self.runtime_patch.start(); self.addCleanup(self.runtime_patch.stop)
        self.state_patch = patch.object(worker, 'STATE', root / 'state.json')
        self.log_patch = patch.object(worker, 'LOG', root / 'log.txt')
        self.state_patch.start(); self.log_patch.start()
        self.addCleanup(self.state_patch.stop); self.addCleanup(self.log_patch.stop)
        self.script = root / 'fake-switch'
        self.script.write_text('#!/bin/sh\necho "smoke: ready"\nexit 0\n')
        self.script.chmod(0o700)
        self.switch_patch = patch.object(worker, 'SWITCH', str(self.script))
        self.switch_patch.start(); self.addCleanup(self.switch_patch.stop)
        server.job.update(running=False, target=None, effort=None, started=None, ended=None, exit=None,
                          proc=None, gen=None, changed_from=None, leg_started=None, kind=None)

    def test_worker_finishes_persisted_job_and_logs(self):
        worker.save(dict(kind='switch', gen=1.0, target='27b-orca', running=True, leg_started=1.0))
        self.assertEqual(worker.run(1.0, '27b-orca'), 0)
        self.assertFalse(worker.load()['running'])
        self.assertEqual(worker.load()['exit'], 0)
        self.assertIn('smoke: ready', worker.LOG.read_text())

    def test_older_worker_cannot_overwrite_preempted_state(self):
        worker.save(dict(kind='switch', gen=2.0, target='27b', running=True, leg_started=2.0))
        self.assertEqual(worker.run(1.0, '27b-orca'), 2)
        self.assertEqual(worker.load()['target'], '27b')

    def test_failed_worker_records_failure(self):
        self.script.write_text('#!/bin/sh\necho failed\nexit 7\n')
        worker.save(dict(kind='switch', gen=3.0, target='27b-orca', running=True, leg_started=3.0))
        self.assertEqual(worker.run(3.0, '27b-orca'), 7)
        self.assertEqual(worker.load()['exit'], 7)
        self.assertFalse(worker.load()['running'])

    def test_dead_unit_does_not_leave_phantom_job(self):
        worker.save(dict(kind='switch', gen=4.0, target='27b-orca', running=True, leg_started=4.0,
                         started=4.0, ended=None, exit=None, effort='off', changed_from=None, unit='fake'))
        with patch.object(server, 'sh', return_value='inactive'):
            server.sync_job()
        self.assertFalse(server.job['running'])
        self.assertEqual(server.job['exit'], 1)

    def test_server_rehydrates_after_process_state_lost(self):
        worker.save(dict(kind='switch', gen=99.0, target='27b-orca', running=False, leg_started=99.0,
                         started=99.0, ended=100.0, exit=0, effort='off', changed_from=None, unit='fake'))
        server.sync_job()
        self.assertEqual(server.job['target'], '27b-orca')
        self.assertEqual(server.job['exit'], 0)

    def test_dispatch_failure_keeps_previous_state(self):
        with patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', 'no unit')):
            code, out = server.start_switch('27b-orca', False)
        self.assertEqual(code, 500)
        self.assertFalse(server.job['running'])
        self.assertFalse(worker.load().get('running'))
        self.assertIn('no unit', out['error'])

    def test_dispatch_uses_transient_unit_and_refuses_second_switch(self):
        with patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'Running', '')) as run:
            code, out = server.start_switch('27b-orca', False)
            self.assertEqual(code, 202)
            self.assertIn('systemd-run', run.call_args.args[0])
            self.assertEqual(server.start_switch('27b', False)[0], 409)
            self.assertTrue(worker.load()['running'])

if __name__ == '__main__':
    unittest.main()
