#!/usr/bin/env python3
"""Unit tests for server.py's live telemetry (2026-10-26 meters build).

Never touches a live launcher or engine: urllib.request.urlopen is stubbed per test
(every live_* call sits inside its stub context - a stray call once hit the real
engine, 2026-10-26), and the module-level cache is reset in setUp. Covers:
  - published: JSON /metrics with engine+live -> flattened block, available: true
  - prometheus (27B): text body -> None; {"available": False} from live_snapshot
  - unknown JSON shapes -> None / {"available": False}
  - wedge: fetch fails while up -> last-good snapshot, stale: true, age grows
  - engine down: fetch fails while not up -> {"available": False} (never stale)
  - fresh poll overwrites the cache; the stale copy is a dict, not a live reference
Run: python3 tests/test_live.py
"""
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import server  # noqa: E402  (stdlib-only module; import does not bind or serve)

PUBLISHED = {
    "engine": {"model": "local-model", "max_context": 262144, "engine_kind": "glm-fast"},
    "live": {"state": "generating", "queued": 0, "active": 1, "phase": "thinking",
             "prompt_tokens": 71500, "prompt_read": None, "prompt_total": None,
             "generated": 6202, "max_tokens": 190636, "elapsed_s": 446.1,
             "tok_s": 11.9, "tok_s_mean": 13.9, "prefill_tok_s_mean": 126.8,
             "tok_s_window_s": 2.0},
    "time": 1793072779.8,
}


class _Ctx:
    """Minimal fake of urlopen's return: context manager yielding a reader whose
    .read() returns the body as JSON bytes (like a real HTTP response body)."""

    def __init__(self, body=None, raises=None):
        self.body = body
        self.raises = raises

    def __enter__(self):
        if self.raises:
            raise self.raises
        return self

    def read(self):
        if isinstance(self.body, (dict, list)):
            return json.dumps(self.body).encode()
        return self.body

    def __exit__(self, *a):
        return False


def fresh_cache():
    server._live_cache["snapshot"] = None


class LiveTelemetryTests(unittest.TestCase):
    def setUp(self):
        fresh_cache()

    def test_published_flattened(self):
        payload = {"engine": {"model": "local-model"}, "live": {"state": "generating", "tok_s": 11.9},
                   "time": 1234.5}
        with mock.patch.object(server.urllib.request, "urlopen", return_value=_Ctx(payload)):
            snap = server.live_telemetry()
        self.assertEqual(snap["state"], "generating")
        self.assertEqual(snap["tok_s"], 11.9)
        self.assertEqual(snap["model"], "local-model")
        self.assertEqual(snap["available"], True)
        self.assertEqual(snap["time"], 1234.5)

    def test_prometheus_not_published(self):
        # the 27B serves Prometheus text: not JSON, not published
        ctx = _Ctx(b"vllm:num_requests_running{} 3.0")
        with mock.patch.object(server.urllib.request, "urlopen", return_value=ctx):
            self.assertIsNone(server.live_telemetry())
            self.assertEqual(server.live_snapshot(False), {"available": False})

    def test_unknown_shape(self):
        for body in (b"{}", b'{"live": 3}', b'{"engine": "local-model"}', b"[1,2]"):
            ctx = _Ctx(body)
            with mock.patch.object(server.urllib.request, "urlopen", return_value=ctx):
                self.assertIsNone(server.live_telemetry(), body)
                self.assertEqual(server.live_snapshot(True), {"available": False})

    def test_snapshot_fresh_overwrites_cache(self):
        with mock.patch.object(server.urllib.request, "urlopen", return_value=_Ctx(PUBLISHED)):
            s1 = server.live_snapshot(True)
        self.assertEqual(s1["stale"], False)
        self.assertEqual(server._live_cache["snapshot"], s1)  # copy, not reference

    def test_wedge_serves_last_good_stale(self):
        with mock.patch.object(server.urllib.request, "urlopen", return_value=_Ctx(PUBLISHED)):
            fresh = server.live_snapshot(True)
        wedge = _Ctx(raises=ConnectionError("wedge"))
        with mock.patch.object(server.urllib.request, "urlopen", return_value=wedge):
            stale = server.live_snapshot(True)
            self.assertEqual(stale["stale"], True)
            self.assertEqual(stale["state"], fresh["state"])
            self.assertEqual(stale["generated"], fresh["generated"])
            self.assertGreaterEqual(stale["age_s"], 0.0)
            # engine down instead of wedged -> never stale
            self.assertEqual(server.live_snapshot(False), {"available": False})

    def test_stale_is_snapshot_copy(self):
        # the cache must not be the same dict the caller mutates
        with mock.patch.object(server.urllib.request, "urlopen", return_value=_Ctx(PUBLISHED)):
            s = server.live_snapshot(True)
        s["state"] = "MUTATED"
        self.assertEqual(server._live_cache["snapshot"]["state"], "generating")

    def test_fetch_down_engine_down(self):
        down = _Ctx(raises=ConnectionError("down"))
        with mock.patch.object(server.urllib.request, "urlopen", return_value=down):
            self.assertIsNone(server.live_telemetry())
            self.assertEqual(server.live_snapshot(False), {"available": False})

    def test_non_numeric_time_no_raise(self):
        # adversarial-pass regression (2026-10-26): a non-numeric metrics timestamp must
        # not raise inside live_snapshot and turn every /api/status into a 500
        bad = {"engine": {"model": "local-model"}, "live": {"state": "idle"}, "time": "not-a-number"}
        ctx = _Ctx(bad)
        with mock.patch.object(server.urllib.request, "urlopen", return_value=ctx):
            snap = server.live_snapshot(True)
        self.assertEqual(snap["available"], True)
        self.assertNotIn("age_s", snap)


    def test_shared_parse_no_extra_fetch(self):
        # adversarial-review fix 3 (2026-10-27): status() performs ONE /metrics fetch per
        # poll feeding both parsers; parsing the shared body must make NO additional call
        calls = []
        ctx = _Ctx(PUBLISHED)
        with mock.patch.object(server.urllib.request, "urlopen",
                               side_effect=lambda url, **kw: calls.append(url) or ctx):
            a = server.live_telemetry()        # one-arg: exactly one probe (the old contract)
            self.assertEqual(len(calls), 1)
            mt = server.metrics_text()         # the shared fetch a status poll performs
            self.assertEqual(len(calls), 2)
            b = server.live_telemetry(mt)      # parse only: no additional fetch
        self.assertEqual(len(calls), 2)
        self.assertEqual(a, b)

    def test_shared_failure_no_typeerror_no_refetch(self):
        # text=None means the shared fetch already failed: stop immediately - never a
        # second fetch (the one-arg contract), never a TypeError on json.loads(None),
        # which would turn every /api/status into a 500 on a wedge
        calls = []
        wedge = _Ctx(raises=ConnectionError("wedge"))
        with mock.patch.object(server.urllib.request, "urlopen",
                               side_effect=lambda url, **kw: calls.append(url) or wedge):
            self.assertIsNone(server.metrics_text())
            self.assertIsNone(server.live_telemetry(None))
            snap = server.live_snapshot(True, None)
        self.assertEqual(len(calls), 1)        # exactly one fetch attempt, no refetch
        self.assertEqual(snap, {"available": False})
        self.assertEqual(server.live_snapshot(False, None), {"available": False})


if __name__ == "__main__":
    unittest.main(verbosity=2)
