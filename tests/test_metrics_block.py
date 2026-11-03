#!/usr/bin/env python3
"""The /api/status "metrics" contract: Maya's hardware, history and tier blocks.

Why this test exists: the launcher shows the serving engine's OWN dashboard numbers
(hardware.*, history.*, tiers.*), so a silent shape change in that JSON must not turn
the meters into confident zeros. Every rule here is one the page relies on:

  * engines that publish Prometheus text only (27B vLLM, Flash-Next TabbyAPI) get
    available=False, never a broken half-block;
  * non-numeric samples become None (a gap draws a gap), never 0 (a lie);
  * booleans are not numbers (True is not 1 for a gauge);
  * the payload stays small: series are capped at SPARK_POINTS;
  * "Requests served" comes from totals.requests and prefill from requests[0];
  * a malformed body degrades to unavailable instead of 500-ing the whole poll.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


def body(**over):
    """A realistic /metrics body: the same keys the live engine publishes."""
    d = {
        "hardware": {
            "gpu_util": 61.0, "gpu_mem_used": 51144425472, "gpu_mem_total": 51514441728,
            "gpu_temp": 68, "gpu_power": 400.869, "gpu_power_limit": 500.0,
            "gpu_pcie_gen": 4, "gpu_pcie_gen_max": 4, "gpu_pcie_width": 16,
            "gpu_pcie_rx_mb": 12.39, "gpu_pcie_tx_mb": 1248.16,
            "cpu": 53.5, "ram_used": 175388717056, "ram_total": 270066388992,
            "disk_read_mb": 2.76, "disk_write_mb": 0.74,
            "tok_s": 46.01, "tok_s_mean": 39.97, "prefill_tok_s_mean": 0.0,
            "gpus": [{"index": 0, "util": 60, "mem_used": 25572212736, "mem_total": 25757220864,
                      "temp": 68, "power": 200.4, "pcie_gen": 1, "pcie_width": 16,
                      "pcie_rx_mb": 6.2}],
        },
        "hardware_static": {"cores": 32, "threads": 64, "gpu_count": 2},
        "engine": {"model": "local-model", "model_label": "DeepSeek V4.1 · Maya-S",
                   "engine_kind": "ds4", "max_context": 262144, "expert_slots": 2218},
        "tiers": {
            "now": {"vram_used": 2218.0, "ram_used": 13142.0, "cpu_n": 13142.0,
                    "vram_gb": 24.27, "ram_gb": 144.75, "disk_mb": 0.086, "disk": 0.008,
                    "ram_fetch": 100.896, "promo": 0.353, "engram_ms": 0.63,
                    "vram_hit": 0.6026, "ms_tok": 24.97, "tok_s": 40.05,
                    "time": 1793513422.76, "drafts": 0.849, "not_whitelisted": 1},
            "history": {"ram_fetch": [1.0, None, 3.0], "disk": [0, 1]},
        },
        "history": {"gpu_util": [0, 50, 51.5], "tok_s": [0, 47.5, 50.4],
                    "prefill_tok_s_mean": [0, 0, 0]},
        "totals": {"requests": 210, "output_tokens": 207669},
        "requests": [{"time": 1793514065.79, "prompt_tokens": 99055.0, "reused": 98678.0,
                      "output_tokens": 282.0, "prefill_tok_s": 112.1,
                      "decode_tok_s": 54.0, "duration_s": 8.6}],
    }
    d.update(over)
    return json.dumps(d)


class MetricsBlockTests(unittest.TestCase):
    def test_hardware_and_history_are_flattened(self):
        m = server.metrics_block(body())
        self.assertTrue(m["available"])
        self.assertEqual(m["gpu_util"], 61.0)          # top-level, not nested under "hardware"
        self.assertNotIn("hardware", m)                # the page reads flat fields
        self.assertEqual(set(m["history"]),
                         {"gpu_util", "tok_s", "prefill_tok_s_mean"})
        # a gap stays a gap: the tiers series carries a None through, never a zero
        self.assertIn(None, m["tiers"]["history"]["ram_fetch"])
        self.assertEqual(m["history"]["gpu_util"], [0.0, 50.0, 51.5])
        self.assertEqual(m["engine"]["cores"], 32)     # CPU card sub-line source
        self.assertEqual(m["engine"]["threads"], 64)

    def test_tiers_whitelisted_and_drafts_kept(self):
        m = server.metrics_block(body())
        now = m["tiers"]["now"]
        self.assertEqual(now["vram_used"], 2218.0)
        self.assertEqual(now["drafts"], 0.849)     # the Speculation stat
        self.assertNotIn("not_whitelisted", now)
        self.assertEqual(m["tiers"]["history"]["ram_fetch"], [1.0, None, 3.0])

    def test_requests_prefill_and_totals(self):
        m = server.metrics_block(body())
        self.assertEqual(m["requests"], 210.0)
        self.assertEqual(m["last_request"]["prefill_tok_s"], 112.1)
        self.assertEqual(m["last_request"]["reused"], 98678.0)

    def test_prometheus_engine_is_unavailable(self):
        text = "# HELP vllm:gpu_util GPU\nvllm:gpu_util{gpu=\"0\"} 0.5\n"
        self.assertEqual(server.metrics_block(text), {"available": False})

    def test_malformed_degrades_without_raising(self):
        for bad in ("", "{nope", "[]", "null", json.dumps({"hardware": [], "tiers": 3})):
            self.assertEqual(server.metrics_block(bad), {"available": False}, bad)

    def test_booleans_are_not_numbers(self):
        m = server.metrics_block(body(hardware={"gpu_temp": True, "cpu": False}))
        self.assertIsNone(m["gpu_temp"])
        self.assertIsNone(m["cpu"])

    def test_series_capped_at_spark_points(self):
        long = list(range(500))
        m = server.metrics_block(body(history={"tok_s": long}))
        self.assertEqual(len(m["history"]["tok_s"]), server.SPARK_POINTS)
        self.assertEqual(m["history"]["tok_s"][-1], 499)

    def test_all_none_series_is_dropped(self):
        m = server.metrics_block(body(history={"tok_s": [None, None]}))
        self.assertNotIn("tok_s", m.get("history") or {})

    def test_engine_without_json_has_no_engine_key(self):
        m = server.metrics_block(body(engine=None))
        self.assertNotIn("engine", m)
        self.assertTrue(m["available"])                # hardware alone is still usable


if __name__ == "__main__":
    unittest.main(verbosity=2)
