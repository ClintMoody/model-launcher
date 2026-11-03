#!/usr/bin/env python3
"""Sandboxed switcher tests: source definitions only, replace every side-effecting command.

Ported from the as-running launcher's suite to the registry-driven bin/llm-switch:
the harness splits the script source on its dispatch line, prepends mocks for every
side-effecting command, and points LAUNCHER_REGISTRY at the repo's fixture registry
(tests/fixtures/engines.json), so UNIT/BOOT/CONTAINER/VERIFY come from registry data
just like production.
"""
import os
import pathlib
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SWITCHER = ROOT / "bin" / "llm-switch"
FIXTURE = ROOT / "tests" / "fixtures" / "engines.json"


def run_case(case, missing_orca_marker=False):
    prefix = SWITCHER.read_text().split('case "${1:-status}" in', 1)[0]
    mocks = r'''
ORCA_INVALID=0
python3() {
  case "$1" in
    */verify_orca.py) [ "$ORCA_INVALID" = 0 ] && return 0 || return 1 ;;
    *) command python3 "$@" ;;
  esac
}
ACTIVE=glm-maya.service
STARTS=''
STOPS=''
FAIL_UNIT=''
FAIL_ANSWER_UNIT=''
WAIT_TIMEOUT=''
SC='systemctl --user'
PREEMPT=0
mountpoint() { return 0; }
docker() { return 0; }
wait_gpus_free() { return 0; }
wait_up() { [ "${UNIT[$1]}" != "$FAIL_UNIT" ] && { [ "$1" != "$WAIT_TIMEOUT" ] || { echo 'TIMEOUT after mock budget'; return 1; }; }; }
apply_hermes() { :; }
sampling_prune() { :; }
status() { :; }
systemctl() {
  [ "$1" = --user ] && shift
  case "$1" in
    is-active) [ "${3:-}" = "$ACTIVE" ] && { [ "${2:-}" = -q ] && return 0; printf 'active\n'; return 0; } || return 3 ;;
    is-failed) return 1 ;;
    stop) STOPS="$STOPS ${2:-}"; [ "$ACTIVE" = "${2:-}" ] && ACTIVE='' ;;
    start) STARTS="$STARTS ${2:-}"; ACTIVE="${2:-}" ;;
  esac
}
curl() {
  case " $* " in
    *'/v1/chat/completions'*)
      [ "$ACTIVE" = "$FAIL_ANSWER_UNIT" ] && printf '%s\n' '{"model":"local-model","choices":[{"message":{"content":""}}]}' || printf '%s\n' '{"model":"local-model","choices":[{"message":{"content":"ready"}}]}' ;;
    *) printf '%s\n' '{"data":[{"id":"local-model"}]}' ;;
  esac
}
'''.replace("@@REPO@@", str(ROOT))
    env = {**os.environ, "LAUNCHER_REGISTRY": str(FIXTURE)}
    # cwd = bin/ so the script's $0-derived HERE resolves to the repo's bin dir
    return subprocess.run(['bash', '-c', prefix + mocks + ('ORCA_INVALID=1\n' if missing_orca_marker else '') + case],
                          text=True, capture_output=True, timeout=30, env=env, cwd=str(ROOT / "bin"))


class SwitcherTests(unittest.TestCase):
    def test_orca_target_registered_without_service_side_effects(self):
        p = run_case('printf "UNIT=%s BOOT=%s CONTAINER=%s\\n" "${UNIT[27b-orca]}" "${BOOT[27b-orca]}" "${CONTAINER[qwen27-orca.service]}"; ACTIVE=qwen27-orca.service; printf "ACTIVE=%s\\n" "$(active_target)"; hermes_profile 27b-orca')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('UNIT=qwen27-orca.service BOOT=900 CONTAINER=vllm-hyperqwen-orca', p.stdout)
        self.assertIn('ACTIVE=27b-orca', p.stdout)
        self.assertIn('agent.reasoning_effort none', p.stdout)

    def test_orca_refuses_missing_integrity_marker_before_stopping_current(self):
        p = run_case('switch 27b-orca 1; rc=$?; printf "RESULT=%s ACTIVE=%s STOPS=%s\\n" "$rc" "$ACTIVE" "$STOPS"', missing_orca_marker=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=1 ACTIVE=glm-maya.service STOPS=', p.stdout)
        self.assertIn('failed its integrity gate', p.stdout)

    def test_orca_mocked_switch_and_restore(self):
        p = run_case('switch 27b-orca 1; rc=$?; printf "RESULT=%s ACTIVE=%s STARTS=%s\\n" "$rc" "$ACTIVE" "$STARTS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=0 ACTIVE=qwen27-orca.service STARTS= qwen27-orca.service', p.stdout)
        self.assertIn('smoke: ready', p.stdout)
        p = run_case('FAIL_ANSWER_UNIT=qwen27-orca.service; switch 27b-orca 1; rc=$?; printf "RESULT=%s ACTIVE=%s STARTS=%s\\n" "$rc" "$ACTIVE" "$STARTS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=1 ACTIVE=glm-maya.service', p.stdout)
        self.assertIn('STARTS= qwen27-orca.service glm-maya.service', p.stdout)

    def test_orca_start_failure_restores_previous(self):
        p = run_case('FAIL_UNIT=qwen27-orca.service; switch 27b-orca 1; rc=$?; printf "RESULT=%s ACTIVE=%s STARTS=%s\\n" "$rc" "$ACTIVE" "$STARTS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=1 ACTIVE=glm-maya.service', p.stdout)
        self.assertIn('STARTS= qwen27-orca.service glm-maya.service', p.stdout)

    def test_orca_failed_previous_restore_uses_default(self):
        p = run_case('FAIL_UNIT=glm-maya.service; FAIL_ANSWER_UNIT=qwen27-orca.service; switch 27b-orca 1; rc=$?; printf "RESULT=%s ACTIVE=%s STARTS=%s\\n" "$rc" "$ACTIVE" "$STARTS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=1 ACTIVE=vllm-llm.service', p.stdout)
        self.assertIn('qwen27-orca.service glm-maya.service vllm-llm.service', p.stdout)

    def test_orca_timeout_restores_previous(self):
        p = run_case('WAIT_TIMEOUT=27b-orca; switch 27b-orca 1; rc=$?; printf "RESULT=%s ACTIVE=%s\\n" "$rc" "$ACTIVE"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('TIMEOUT after mock budget', p.stdout)
        self.assertIn('RESULT=1 ACTIVE=glm-maya.service', p.stdout)

    def test_successful_switch(self):
        p = run_case('switch glm-maya-upstream 1; rc=$?; printf "RESULT=%s ACTIVE=%s STARTS=%s\\n" "$rc" "$ACTIVE" "$STARTS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=0 ACTIVE=glm-maya-upstream.service', p.stdout)
        self.assertIn('smoke: ready', p.stdout)

    def test_empty_completion_restores_previous_and_fails(self):
        p = run_case('FAIL_ANSWER_UNIT=deepseek-v41-maya.service; switch deepseek-v41-maya 1; rc=$?; printf "RESULT=%s ACTIVE=%s STARTS=%s\\n" "$rc" "$ACTIVE" "$STARTS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=1 ACTIVE=glm-maya.service', p.stdout)
        self.assertIn('STARTS= deepseek-v41-maya.service glm-maya.service', p.stdout)
        self.assertNotIn('DONE: deepseek-v41-maya', p.stdout)

    def test_start_failure_restores_previous(self):
        p = run_case('FAIL_UNIT=glm-maya-upstream.service; switch glm-maya-upstream 1; rc=$?; printf "RESULT=%s ACTIVE=%s\\n" "$rc" "$ACTIVE"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=1 ACTIVE=glm-maya.service', p.stdout)

    def test_failed_prior_restoration_uses_default(self):
        p = run_case('FAIL_UNIT=glm-maya.service; FAIL_ANSWER_UNIT=deepseek-v41-maya.service; switch deepseek-v41-maya 1; rc=$?; printf "RESULT=%s ACTIVE=%s STARTS=%s\\n" "$rc" "$ACTIVE" "$STARTS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('RESULT=1 ACTIVE=vllm-llm.service', p.stdout)
        self.assertIn('deepseek-v41-maya.service glm-maya.service vllm-llm.service', p.stdout)

    def test_first_smoke_failure_retries_once(self):
        # bash 5.3's set -u flags an unquoted $1 inside the mock (real llm-switch callers
        # always pass an argument); the mock must tolerate the bare call.
        p = run_case('CALLS=0; smoke_once() { CALLS=$((CALLS + 1)); [ "${1:-}" ] || true; [ "$CALLS" -eq 2 ]; }; smoke_completion dummy; printf "CALLS=%s\\n" "$CALLS"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('CALLS=2', p.stdout)

    def test_unknown_metrics_never_means_idle(self):
        p = run_case('busy_requests')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), 'unknown')


if __name__ == '__main__':
    unittest.main()
