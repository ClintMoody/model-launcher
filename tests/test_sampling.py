#!/usr/bin/env python3
"""Unit tests for sampling_cfg.py against a TEMP config (SAMPLING_CFG_PATH), never the live one.
All `set` calls use --no-probe so no engine is touched and the suite is fast and deterministic.
Covers: insert, in-place re-set (no duplicate key), clear, no-op clear, clear refusal on
hand-authored keys, set refusal when an unmarked non-empty extra_body exists, type/range
rejection, and YAML comment preservation of the rest of the file."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "..", "sampling_cfg.py")

# A minimal-but-realistic config: providers with a `custom:` child that has NO extra_body yet,
# plus an unrelated auxiliary extra_body: {} that must survive every edit, plus comments.
TEMPLATE = """model:
  default: local-model
  provider: custom
  base_url: http://127.0.0.1:8091/v1
  api_mode: chat_completions
providers:
  nous:
    api: https://inference-api.nousresearch.com/v1
    name: Nous Portal
    default_model: stepfun/step-3.7-flash:free
  custom:
    # a human comment that must survive the sampler's edits
    api: http://127.0.0.1:8091/v1
    name: vLLM Local
    default_model: local-model
    stale_timeout_seconds: 900
fallback_providers: []
agent:
  reasoning_effort: xhigh
aux:
  session_search:
    extra_body: {}
"""

fails = []
TMP = tempfile.mkdtemp(prefix="sampling_test_")
CFGPATH = os.path.join(TMP, "config.yaml")


def write_cfg(text):
    with open(CFGPATH, "w") as f:
        f.write(text)


def read_cfg():
    with open(CFGPATH) as f:
        return f.read()


def custom_extra_body_keys(text):
    """Only the extra_body lines INSIDE providers.custom (the auxiliary session_search one,
    at the same 4-space indent, is deliberately excluded)."""
    keys = []
    in_prov = False
    in_custom = False
    for l in text.split("\n"):
        if re.match(r"^providers:\s*(#.*)?$", l):
            in_prov = True
            continue
        if in_prov and re.match(r"^\S", l):
            in_prov = in_custom = False
            continue
        if in_prov and re.match(r"^  custom:\s*(#.*)?$", l):
            in_custom = True
            continue
        if in_custom and re.match(r"^ {1,3}\S", l):
            in_custom = False
            continue
        if in_custom and re.match(r"^    extra_body:", l):
            keys.append(l)
    return keys


def run(*args):
    env = dict(os.environ, SAMPLING_CFG_PATH=CFGPATH)
    r = subprocess.run([sys.executable, CFG, *args], capture_output=True, text=True, env=env)
    try:
        return r.returncode, json.loads(r.stdout)
    except ValueError:
        return r.returncode, {"_raw": r.stdout, "_err": r.stderr}


def check(label, cond):
    print(("  PASS  " if cond else "  FAIL  ") + label)
    if not cond:
        fails.append(label)


print("sampling_cfg unit tests (temp config, --no-probe)")
write_cfg(TEMPLATE)

# 1. baseline get = empty
rc, d = run("get")
check("get on fresh config returns {}", rc == 0 and d == {})

# 2. insert temperature+top_p+min_p (no probe) -> all three written
rc, d = run("set", "--no-probe", "temperature=0.7", "top_p=0.9", "min_p=0.05")
check("set inserts 3 keys", rc == 0 and d["ok"] and d["final"] == {"temperature": 0.7, "top_p": 0.9, "min_p": 0.05})
text = read_cfg()
check("written block is block-style under providers.custom",
      re.search(r"^  custom:\n    # llm-switch sampling[^\n]*\n    extra_body:\n      temperature: 0\.70\n      top_p: 0\.90\n      min_p: 0\.05\n    # a human comment[^\n]*\n    api: http://127\.0\.0\.1:8091/v1", text, re.M) is not None)
check("human comment preserved", "# a human comment that must survive the sampler's edits" in text)
check("unrelated aux extra_body: {} preserved", "session_search:" in text and "extra_body: {}" in text)
check("exactly one marker", text.count("llm-switch sampling") == 1)
check("only one extra_body key under custom", len(custom_extra_body_keys(text)) == 1)

# 3. in-place re-set changes values without duplicating
rc, d = run("set", "--no-probe", "temperature=1.2")
check("re-set replaces in place", rc == 0 and d["ok"] and d["final"] == {"temperature": 1.2})
text = read_cfg()
check("still one marker after re-set", text.count("llm-switch sampling") == 1)
check("still one extra_body key under custom after re-set", len(custom_extra_body_keys(text)) == 1)
check("old keys dropped on re-set", "top_p" not in text and "min_p" not in text)
check("human comment still preserved", "# a human comment that must survive the sampler's edits" in text)

# 4. clear removes the block
rc, d = run("set", "--clear")
check("clear removes block", rc == 0 and d["ok"] and d["final"] == {})
text = read_cfg()
check("no marker after clear", "llm-switch sampling" not in text)
check("no extra_body under custom after clear", re.search(r"^  custom:\n    extra_body:", text, re.M) is None)
check("custom api still present", "api: http://127.0.0.1:8091/v1" in text)
check("human comment still preserved after clear", "# a human comment that must survive the sampler's edits" in text)

# 5. no-op clear on already-empty is a no-op (no new backup churn is implied by 'unchanged' msg)
rc, d = run("set", "--clear")
check("no-op clear reports unchanged", rc == 0 and d["ok"] and "unchanged" in d["message"])

# 6. type rejection
rc, d = run("set", "--no-probe", "temperature=abc")
check("non-numeric rejected, file untouched", rc != 0 and "not a number" in d["error"])
rc, d = run("set", "--no-probe", "temperature=5")
check("out-of-range rejected", rc != 0 and "out of range" in d["error"])
rc, d = run("set", "--no-probe", "seed=1.5")
check("non-integer seed rejected", rc != 0 and "integer" in d["error"])
rc, d = run("set", "--no-probe", "foo=1")
check("unknown key rejected", rc != 0 and "unknown parameter" in d["error"])
text = read_cfg()
check("file still has no custom extra_body after rejections", re.search(r"^  custom:\n    extra_body:", text, re.M) is None)

# 7. set refusal when an unmarked non-empty extra_body exists (would create a duplicate key)
write_cfg(TEMPLATE.replace("    api: http://127.0.0.1:8091/v1",
                           "    extra_body: {temperature: 0.5, reasoning: {enabled: true}}\n    api: http://127.0.0.1:8091/v1", 1))
rc, d = run("set", "--no-probe", "temperature=0.9")
check("set refuses over unmarked non-empty extra_body", rc != 0 and "refusing" in d["error"])
rc, d = run("set", "--clear")
check("clear refuses over unmarked non-empty extra_body", rc != 0 and "refusing" in d["error"])
text = read_cfg()
check("unmarked extra_body left untouched", "reasoning: {enabled: true}" in text)

# 8. clear refusal when marker present but non-managed keys are inside it
write_cfg(TEMPLATE.replace("    api: http://127.0.0.1:8091/v1",
                           "    # llm-switch sampling (managed block; replaced in place on each write)\n"
                           "    extra_body:\n      temperature: 0.5\n      mystery: 9\n    api: http://127.0.0.1:8091/v1", 1))
rc, d = run("set", "--clear")
check("clear refuses when managed block has a non-managed key", rc != 0 and "does not manage" in d["error"])
text = read_cfg()
check("mystery key survived the refused clear", "mystery: 9" in text)

# 9. clear succeeds when marker present and only managed keys inside
write_cfg(TEMPLATE.replace("    api: http://127.0.0.1:8091/v1",
                           "    # llm-switch sampling (managed block; replaced in place on each write)\n"
                           "    extra_body:\n      temperature: 0.5\n    api: http://127.0.0.1:8091/v1", 1))
rc, d = run("set", "--clear")
check("clear succeeds on all-managed block", rc == 0 and d["ok"] and d["final"] == {})

# 10. probe-unreachable stall handling (2026-10-27): a stalled param is dropped and reported
#     separately (unreachable: True) with ok: True and accepted params still written; a real
#     rejection still prunes (unreachable: False) and leaves the clean config untouched.
sys.path.insert(0, os.path.join(HERE, ".."))
import sampling_cfg as _sc
_orig_path, _orig_probe = _sc.PATH, _sc._probe_param
_sc.PATH = CFGPATH
try:
    def _reject(base_url, model, key):
        return False, "HTTP 400 param rejected"
    _sc._probe_param = _reject
    try:
        d2 = _sc.set_values({"temperature": 0.7, "top_p": 0.9}, probe=True)
    finally:
        _sc._probe_param = _orig_probe
    check("real rejection prunes without the stall flag",
          d2.get("ok") is True and d2.get("final") == {} and d2.get("unreachable") is False)
    check("all-rejected request leaves clean config untouched",
          custom_extra_body_keys(read_cfg()) == [])

    def _stall(base_url, model, key):
        if key == "temperature":
            return False, "unreachable (ConnectionError); not written"
        return True, ""
    _sc._probe_param = _stall
    try:
        d = _sc.set_values({"temperature": 0.7, "top_p": 0.9}, probe=True)
    finally:
        _sc._probe_param = _orig_probe
        _sc.PATH = _orig_path
    check("unreachable stall reported ok + flagged",
          d.get("ok") is True and d.get("unreachable") is True)
    check("accepted param kept, stalled param dropped",
          d.get("final") == {"top_p": 0.9} and "unreachable (" in d.get("dropped", {}).get("temperature", ""))
    cfg_text = read_cfg()
    check("accepted param written to config",
          len(custom_extra_body_keys(cfg_text)) == 1 and "top_p: 0.90" in cfg_text)
except Exception as e:
    _sc.PATH = _orig_path
    raise e

shutil.rmtree(TMP, ignore_errors=True)


def test_sampling_editor_checks():
    """pytest entry point: the editor checks above already ran at import."""
    assert not fails, fails


if __name__ == "__main__":
    print()
    print(("FAIL: " + "; ".join(fails) if fails else "PASS sampling editor unit tests"))
    sys.exit(1 if fails else 0)
