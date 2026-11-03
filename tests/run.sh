#!/usr/bin/env bash
# Every gate for the launcher in one command: compile, syntax, unit tests, live check.
# Usage: bash tests/run.sh [--no-live]
set -uo pipefail
cd "$(dirname "$0")/.."
fail=0
run(){ printf '%-34s' "$1"; shift; if "$@" >/tmp/llm-gate.log 2>&1; then echo "PASS  $(tail -1 /tmp/llm-gate.log)"; else echo "FAIL"; tail -20 /tmp/llm-gate.log; fail=1; fi; }

run "python compile"      python3 -m py_compile server.py discovery.py hermes_cfg.py sampling_cfg.py gui.py
run "discovery unit tests" python3 tests/test_discovery.py
run "sampler editor unit"  python3 tests/test_sampling.py
run "switcher safety unit" python3 tests/test_switcher.py
run "maya choices unit"   python3 tests/test_maya_choices.py
run "restart worker unit" python3 tests/test_restart.py
run "live telemetry unit"  python3 tests/test_live.py
run "metrics block unit"   python3 tests/test_metrics_block.py
run "host sensors unit"    python3 tests/test_host_sensors.py
run "js syntax"            node --check services_client.js
run "reachability matrix"  node tests/test_services_client.js
run "js/py url parity"     node tests/test_parity.js
[ "${1:-}" = "--no-live" ] || run "live end-to-end" python3 tests/live_check.py
# mobile audit needs playwright (global); skip cleanly when absent
if NODE_PATH=$(npm root -g) node -e "require('playwright')" 2>/dev/null; then
  run "mobile viewports" env NODE_PATH=$(npm root -g) node tests/mobile_audit.js
else
  printf '%-34s%s\n' "mobile viewports" "SKIP (playwright not installed)"
fi
[ $fail -eq 0 ] && echo "ALL GATES PASS" || { echo "GATES FAILED"; exit 1; }