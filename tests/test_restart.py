#!/usr/bin/env python3
"""Unit tests for server.py's restart-as-itself path (POST /api/restart).
Never touches a live unit: UNITS, unit_state, _wait_models_up, subprocess
(Popen AND run) and the smoke-test HTTP call are all stubbed. Covers:
  - route gating: 400 when no engine is active, 400 when the explicit target is
    not the active one, 202 happy path with correct job bookkeeping (kind='restart')
  - 409 while another job is running
  - run_restart happy path: writes the contract log lines the UI progress parser
    keys on ('UP after', 'smoke:', 'DONE:') and exits 0
  - retry ladder: a failed first wait triggers exactly one retry
  - rollback ladder: still down after retry -> llm-switch 27b is invoked exactly once
  - failed smoke: API up but no answer -> exit 0, no DONE: line
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import server  # noqa: E402  (stdlib-only module; import does not bind or serve)


def fresh_job():
    server.job.clear()
    server.job.update(running=False, target=None, effort=None, started=None, ended=None,
                      exit=None, proc=None, gen=None, changed_from=None, leg_started=None, kind=None)
    server.start_gen["cur"] = None


def route_decision(body, states_map=None):
    """Mirror of do_POST's /api/restart branch, driven against the real helpers.
    states_map: {unit-name: state} overriding unit_state() when given (the mock
    side_effect in setUp is set before this call, so pass overrides as a dict of
    patched side_effects instead when more precision is needed)."""
    t = body.get("target")
    states = {tid: (states_map or {}).get(u, server.unit_state(u)) for tid, u in server.UNITS.items()}
    active = next((tid for tid, st in states.items() if st in ("active", "activating")), None)
    if t is not None and t != active:
        return 400, {"error": f"{t} is not the active engine" if active
                     else "no engine is active; cannot restart"}
    if not active:
        return 400, {"error": "no engine is active; nothing to restart"}
    return server.start_restart(active)


class RestartRouteTests(unittest.TestCase):
    def setUp(self):
        fresh_job()
        # Stub UNITS too: start_restart spawns the real worker thread, and run_restart
        # reads UNITS to build its systemctl call. Without this, a route test restarts
        # the LIVE unit (proven the hard way 2026-10-14: it took glm-maya/local-model down).
        up = mock.patch.object(server, "UNITS", {"27b": "mock-27b.service", "fn-hq": "other.service"})
        up.start(); self.addCleanup(up.stop)
        worker = mock.patch.object(server, "run_restart", side_effect=lambda t: None)
        worker.start(); self.addCleanup(worker.stop)
        # 27b unit active, fn-hq inactive (only these two matter for the tests)
        active_units = {"mock-27b.service": "active", "other.service": "inactive"}
        p = mock.patch.object(server, "unit_state",
                              side_effect=lambda u: active_units.get(u, "inactive"))
        p.start(); self.addCleanup(p.stop)

    def test_400_when_nothing_active(self):
        code, out = route_decision({}, {"mock-27b.service": "inactive"})
        self.assertEqual(code, 400)
        self.assertIn("no engine is active", out["error"])

    def test_400_when_explicit_target_not_active(self):
        code, out = route_decision({"target": "fn-hq"}, {"vllm-llm.service": "active"})
        self.assertEqual(code, 400)
        self.assertIn("not the active engine", out["error"])

    def test_202_happy_path_defaults_to_active(self):
        code, out = route_decision({}, {"vllm-llm.service": "active"})
        self.assertEqual(code, 202)
        self.assertEqual(out["target"], "27b")
        self.assertEqual(out["kind"], "restart")
        self.assertTrue(server.job["running"])
        self.assertEqual(server.job["kind"], "restart")
        self.assertEqual(server.job["effort"], server.DEFAULT_EFFORT["27b"])

    def test_409_while_a_job_runs(self):
        server.job.update(running=True, target="fn-hq")
        code, out = route_decision({}, {"vllm-llm.service": "active"})
        self.assertEqual(code, 409)
        self.assertIn("already running", out["error"])


class RestartWorkerTests(unittest.TestCase):
    """run_restart with systemctl (Popen + run), wait, and the smoke call stubbed."""

    def setUp(self):
        fresh_job()
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir))
        self.logf = os.path.join(self.tmpdir, "llm-launcher-switch.log")
        lp = mock.patch.object(server, "LOGF", self.logf)
        lp.start(); self.addCleanup(lp.stop)
        up = mock.patch.object(server, "UNITS", {"27b": "mock-27b.service"})
        up.start(); self.addCleanup(up.stop)

    def _patch_worker(self, wait_results, smoke_answer="ready"):
        calls = {"restart_run": 0, "switch27": 0, "popen": 0}
        popen = mock.patch.object(server.subprocess, "Popen",
                                  side_effect=lambda *a, **k: (
                                      calls.__setitem__("popen", calls["popen"] + 1),
                                      mock.MagicMock(wait=lambda: 0))[1])
        def run_side(*a, **k):
            argv = a[0] if a and isinstance(a[0], list) else []
            joined = " ".join(str(x) for x in argv)
            if "27b" in joined and "switch" in joined:
                calls["switch27"] += 1
            elif "restart" in joined:
                calls["restart_run"] += 1
            return mock.MagicMock()
        run = mock.patch.object(server.subprocess, "run", side_effect=run_side)
        wait = mock.patch.object(server, "_wait_models_up", side_effect=list(wait_results))
        # Smoke test: urllib.request.urlopen -> context manager whose read() returns JSON
        body = json_smoke(smoke_answer)
        urlopen = mock.patch.object(server.urllib.request, "urlopen",
                                    side_effect=lambda *a, **k: _Ctx(_Resp(body)))
        for m in (popen, run, wait, urlopen):
            m.start(); self.addCleanup(m.stop)
        return calls

    def _job_started(self, target="27b"):
        gen = 12345.0
        server.start_gen["cur"] = gen
        server.job.update(running=True, target=target, effort=server.DEFAULT_EFFORT[target],
                          started=gen, ended=None, exit=None, gen=gen, changed_from=None,
                          leg_started=gen, kind="restart")

    def _read_log(self):
        with open(server.LOGF) as f:
            return f.read()

    def test_happy_path_writes_contract_lines(self):
        calls = self._patch_worker([True])
        self._job_started()
        server.run_restart("27b")
        log = self._read_log()
        self.assertIn("UP after restart", log)
        self.assertIn("smoke: ready", log)
        self.assertIn("DONE: mock-27b is serving", log)
        self.assertEqual(calls["restart_run"], 0)     # no retry
        self.assertEqual(calls["switch27"], 0)        # no rollback
        self.assertFalse(server.job["running"])
        self.assertEqual(server.job["exit"], 0)

    def test_retry_once_on_failed_wait(self):
        calls = self._patch_worker([False, True])
        self._job_started()
        server.run_restart("27b")
        log = self._read_log()
        self.assertIn("retrying mock-27b.service once", log)
        self.assertIn("UP after restart", log)
        self.assertEqual(calls["restart_run"], 1)     # exactly one retry
        self.assertEqual(calls["switch27"], 0)        # ladder stopped at the retry
        self.assertEqual(server.job["exit"], 0)

    def test_rollback_to_27b_after_retry_fails(self):
        calls = self._patch_worker([False, False])
        self._job_started()
        server.run_restart("27b")
        log = self._read_log()
        self.assertIn("falling back to the 27B", log)
        self.assertEqual(calls["restart_run"], 1)     # one retry first
        self.assertEqual(calls["switch27"], 1)        # then exactly one llm-switch 27b
        self.assertEqual(server.job["exit"], 1)

    def test_failed_smoke_api_up_exit0_no_done(self):
        calls = self._patch_worker([True], smoke_answer="FAILED: no")
        self._job_started()
        server.run_restart("27b")
        log = self._read_log()
        self.assertIn("smoke: FAILED: no", log)
        self.assertIn("FAILED: smoke did not answer", log)
        self.assertNotIn("DONE:", log)
        self.assertEqual(calls["switch27"], 0)        # no rollback needed; API is up
        self.assertEqual(server.job["exit"], 0)


class _Resp:
    def __init__(self, body):
        self._body = body.encode()

    def read(self):
        return self._body


class _Ctx:
    def __init__(self, resp):
        self._r = resp

    def __enter__(self):
        return self._r

    def __exit__(self, *a):
        return False


def json_smoke(answer):
    return '{"choices":[{"message":{"content":%s}}]}' % json.dumps(answer)


if __name__ == "__main__":
    unittest.main()
