#!/usr/bin/env python3
"""Two staged Maya choices in the launcher without touching a live service."""
import json
import os
import sys
import tempfile
import io
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import server


class _Models:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return b'{"data":[{"id":"local-model"}]}'


class MayaChoiceTests(unittest.TestCase):
    def test_live_ablation_reads_only_service_engine_descendant(self):
        exe = "/mnt/fastdata/paged-maya-build2/strata"
        original_open = open
        def fake_open(path, *args, **kwargs):
            if path == "/proc/100/task/100/children":
                return io.StringIO("101 102")
            if path == "/proc/101/task/101/children":
                return io.StringIO("")
            if path == "/proc/102/environ":
                return io.BytesIO(b"STRATA_GLM_ABLATE=/vectors/approved.f32\0")
            if path == "/proc/102/task/102/children":
                return io.StringIO("")
            return original_open(path, *args, **kwargs)
        original_realpath = os.path.realpath
        def fake_realpath(path):
            if path == "/proc/102/exe":
                return exe
            if path.startswith("/proc/"):
                return "/other-binary"
            return original_realpath(path)
        with mock.patch.object(server, "sh", return_value="100"), \
             mock.patch("builtins.open", side_effect=fake_open), \
             mock.patch.object(server.os.path, "realpath", side_effect=fake_realpath):
            self.assertEqual(server.ablate_live_env(exe), "/vectors/approved.f32")

    def test_failed_toggle_restores_paged_config_without_starting_old_exe(self):
        previous = {"exe": "/mnt/fastdata/paged-maya-build2/strata", "env": {"OTHER": "keep"}}
        with tempfile.TemporaryDirectory() as d:
            cfg, log = os.path.join(d, "maya.json"), os.path.join(d, "restart.log")
            with open(cfg, "w") as f:
                json.dump({**previous, "env": {**previous["env"], "STRATA_GLM_ABLATE": "vector"}}, f)
            fake_proc = mock.Mock(); fake_proc.wait.return_value = 0
            # MAYA_CFG is resolved through profile_cfg() at call time (server.py), so patching it
            # is enough: before that fix these tests wrote /mnt/fastdata/project-maya's live file.
            with mock.patch.object(server, "MAYA_CFG", cfg), \
                 mock.patch.object(server, "LOGF", log), \
                 mock.patch.object(server.subprocess, "Popen", return_value=fake_proc), \
                 mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                 mock.patch.object(server, "_wait_models_up", side_effect=[False, True]), \
                 mock.patch.object(server, "_ablate_smoke", return_value=(True, "ready")), \
                 mock.patch.object(server, "job", {"proc": None, "gen": 1, "running": True}):
                server.run_ablate_restart("glm-maya", previous)
            with open(cfg) as f:
                self.assertEqual(json.load(f), previous)
            with open(log) as f:
                self.assertIn("pre-toggle config restored", f.read())

    def test_paged_build_keeps_projection_toggle_available(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "maya.json")
            with open(cfg, "w") as f:
                json.dump({"exe": "/mnt/fastdata/paged-maya-build2/strata", "env": {}}, f)
            with mock.patch.object(server, "MAYA_CFG", cfg), \
                 mock.patch.object(server, "MAYA_VEC", __file__), \
                 mock.patch.object(server, "unit_state", return_value="inactive"):
                self.assertTrue(server.ablate_status()["available"])
                code, result = server.set_ablate(True)
                self.assertEqual(code, 200, result)
                # a config with no env gets the current (v1.1.46) name; either spelling is read back
                env = json.load(open(cfg))["env"]
                self.assertEqual(server.ablate_env_on(env), (True, __file__))

    def test_choices_are_distinct_and_safe(self):
        targets = {t["id"]: t for t in server.TARGETS}
        for tid, unit, name in (
            ("glm-maya", "glm-maya.service", "GLM Maya (paged, current)"),
            ("glm-maya-upstream", "glm-maya-upstream.service", "GLM Maya (upstream)"),
            ("deepseek-v41-maya", "deepseek-v41-maya.service", "DeepSeek V4.1 Flash 1017"),
        ):
            self.assertEqual(targets[tid]["unit"], unit)
            self.assertEqual(targets[tid]["name"], name)
            self.assertIn(tid, server.DEFAULT_EFFORT)
            self.assertIn(tid, server.ENGINE_STAGES)
        # all three Maya engines are staged first-class choices since 2026-10-28; a target that is
        # not primary does not render in the launcher's main grid, which is how upstream and DS4
        # were hidden before. Guards against silently demoting one of them again.
        self.assertTrue(targets["glm-maya"]["primary"])
        self.assertTrue(targets["glm-maya-upstream"]["primary"])
        self.assertTrue(targets["deepseek-v41-maya"]["primary"])
        self.assertEqual(len(server.UNITS), len(set(server.UNITS.values())))

    def test_status_reads_the_refusal_keys_under_either_name(self):
        """v1.1.46 renamed STRATA_* to MAYA_* on disk; a config with the new name is ON.

        The launcher read STRATA_GLM_ABLATE only and reported "off" for a v1.1.46 config that
        had the vector loaded, which made the UI show the projection as disabled.
        """
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "maya.json")
            with open(cfg, "w") as f:
                json.dump({"exe": "/mnt/fastdata/maya-port-v1.1.46/build/maya",
                           "env": {"MAYA_GLM_ABLATE": "/v/vec.f32", "MAYA_GLM_ABLATE_LAYERS": "45"}}, f)
            with mock.patch.object(server, "MAYA_CFG", cfg), \
                 mock.patch.object(server, "unit_state", return_value="inactive"):
                st = server.ablate_status("glm-maya")
            self.assertTrue(st["on"], st)

    def test_live_state_survives_a_rebuilt_binary(self):
        """A relink replaces the inode, and readlink then says '<path> (deleted)'.

        Comparing that string to the config's exe failed, so the live probe returned None -
        which also disabled the `pending` detector, since pending is only computed when live
        is not None. A rebuild is exactly when pending matters most.
        """
        with mock.patch.object(server.os, "readlink",
                               return_value="/mnt/fastdata/x/build/maya-ds4 (deleted)"):
            self.assertEqual(server.running_exe(1200),
                             os.path.realpath("/mnt/fastdata/x/build/maya-ds4"))
        with mock.patch.object(server.os, "readlink", return_value="/mnt/fastdata/x/build/maya-ds4"):
            self.assertEqual(server.running_exe(1201),
                             os.path.realpath("/mnt/fastdata/x/build/maya-ds4"))

    def test_toggle_off_removes_both_spellings_and_on_writes_one(self):
        """Off must not leave the other name behind (it would keep steering after the toggle)."""
        self.assertEqual(server.ablate_env_set(
            {"MAYA_GLM_ABLATE": "/v", "MAYA_GLM_ABLATE_LAYERS": "45", "KEEP": "1"}, False, ""), {"KEEP": "1"})
        self.assertEqual(server.ablate_env_set(
            {"STRATA_GLM_ABLATE": "/v", "STRATA_GLM_ABLATE_LAYERS": "45", "KEEP": "1"}, False, ""), {"KEEP": "1"})
        # on keeps the spelling the config already uses
        self.assertIn("STRATA_GLM_ABLATE", server.ablate_env_set({"STRATA_GLM_ABLATE": "/old"}, True, "/new"))
        self.assertIn("MAYA_GLM_ABLATE", server.ablate_env_set({}, True, "/new"))

    def test_tests_never_write_the_live_maya_config(self):
        """Guard for the 2026-10-28 leak: ABLATE_PROFILES held literal paths captured at import,
        so patching server.MAYA_CFG left set_ablate writing production. Every profile path must
        resolve through the module global at call time."""
        for tid, prof in server.ABLATE_PROFILES.items():
            self.assertNotIn("cfg", prof, f"{tid} captured its path at import; use cfg_key")
            self.assertIn("cfg_key", prof)
        with mock.patch.object(server, "MAYA_CFG", "/tmp/probe-maya.json"):
            self.assertEqual(server.profile_cfg(server.ABLATE_PROFILES["glm-maya"]), "/tmp/probe-maya.json")
        self.assertEqual(server.profile_cfg(server.ABLATE_PROFILES["glm-maya"]), server.MAYA_CFG)

    def test_status_reports_current_unit_and_real_maya_busy_count(self):
        metrics = json.dumps({"engine": {"model": "local-model"}, "live": {
            "state": "reading", "active": 2, "queued": 1}, "time": 123.0})
        def state(unit):
            return "active" if unit == "glm-maya.service" else "inactive"
        with mock.patch.object(server, "unit_state", side_effect=state), \
             mock.patch.object(server.urllib.request, "urlopen", return_value=_Models()), \
             mock.patch.object(server, "metrics_text", return_value=metrics), \
             mock.patch.object(server, "sh", return_value=""), \
             mock.patch.object(server, "cpu_temp", return_value=None), \
             mock.patch.object(server, "gpu_power", return_value={}), \
             mock.patch.object(server, "ablate_status", return_value={}), \
             mock.patch.object(server, "hermes_settings", return_value={}), \
             mock.patch.object(server, "tail", return_value=[]):
            data = server.status()
        self.assertEqual(data["active"], "glm-maya")
        self.assertEqual(data["busy"], 3)
        self.assertEqual(data["models"], ["local-model"])
        self.assertEqual(data["states"]["deepseek-v41-maya"], "inactive")


if __name__ == "__main__":
    unittest.main()
