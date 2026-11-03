#!/usr/bin/env python3
"""Sampler editor for ~/.hermes/config.yaml (used by llm-switch and llm-launcher).

Writes the agent's OpenAI sampling params into `providers.custom.extra_body`, which Hermes
merges into every chat request it sends to the endpoint (verified 2026-10-07: the merge lands
in the request's extra_body and the OpenAI SDK flattens it to top-level JSON, where vLLM and
ExLlamaV3 read it). `extra_body` therefore controls temperature/top_p/top_k/penalties/seed
WITHOUT touching `agent.reasoning_effort`, which rides a separate top-level `reasoning_effort`
wire field (the thinking-effort control keeps working; the two never clobber each other).

Why a hand-rolled line editor (not `hermes config set` / yaml round-trip):
  - the file is ~900 lines of hand-maintained YAML; a full re-dump would reformat it and lose comments;
  - `hermes_cfg.py` (the effort editor) only *replaces* an existing key line, and extra_body does not
    exist as a line yet, so it would KeyError on first use; this module inserts the block when absent.

Safety model:
  - type-checked values only; nothing user-string-shaped ever reaches the file text;
  - every write is followed by a re-parse and a whole-config diff against the original parse
    (only providers.custom.extra_body may change) before the file is touched;
  - atomic tmp + os.replace, plus a timestamped backup copy first;
  - the block is written with a marker comment so repeated writes replace it cleanly in place.

usage: sampling_cfg.py get
       sampling_cfg.py set [--no-probe] [--model M] [--base-url U] key=value ...
       sampling_cfg.py set --clear
       sampling_cfg.py probe [--model M] [--base-url U]
       sampling_cfg.py prune [--no-probe] [--model M] [--base-url U]
"""
import json, os, re, shutil, sys, time, urllib.request, urllib.error

PATH = os.path.expanduser(os.environ.get("SAMPLING_CFG_PATH", "~/.hermes/config.yaml"))
BACKUP = PATH + ".bak-llm-switch-sampling-%Y%m%d-%H%M%S"

# key -> (type, lo, hi); float keys are written with 2 decimals
PARAMS = {
    "temperature": (float, 0.0, 2.0),
    "top_p": (float, 0.0, 1.0),
    "top_k": (int, 1, 4096),
    "min_p": (float, 0.0, 1.0),
    "repetition_penalty": (float, 0.0, 2.0),
    "presence_penalty": (float, -2.0, 2.0),
    "frequency_penalty": (float, -2.0, 2.0),
    "seed": (int, 0, 2**32 - 1),
}

def _load_yaml():
    import ruamel.yaml
    y = ruamel.yaml.YAML(typ="safe", pure=True)
    y.preserve_quotes = True
    return y


def _cfg_path():
    return os.path.expanduser(PATH)


def get():
    """Current effective sampling values as {key: number} (only keys that are present)."""
    data = _load_yaml().load(open(_cfg_path()))
    eb = ((data.get("providers") or {}).get("custom") or {}).get("extra_body") or {}
    out = {}
    for k, (typ, _, _) in PARAMS.items():
        if k in eb:
            v = eb[k]
            if typ is int and isinstance(v, bool):
                continue
            if isinstance(v, typ) and not isinstance(v, bool) or (typ is int and isinstance(v, int)):
                out[k] = v
    return out


def _fmt_val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    s = "%.2f" % v
    if s.endswith(".00"):
        s = s[:-3]
    return s


def _block_lines(values):
    """Block-style YAML, children of the `providers.custom:` entry (4-space indent, matching the
    file's existing `api:`/`name:` siblings). Block style (not flow `{}`) so multi-key values
    parse; the marker comment keeps repeated writes idempotent."""
    lines = ["    # llm-switch sampling (managed block; replaced in place on each write)",
             "    extra_body:"]
    for k in PARAMS:
        if k in values:
            lines.append("      %s: %s" % (k, _fmt_val(values[k])))
    return lines


def _remove_block(lines):
    """Remove a previously-written managed block: the marker comment line, the `    extra_body:`
    line, and every following line indented deeper than it (its children). Stops at the first
    sibling at the same or shallower indent."""
    out, i = [], 0
    while i < len(lines):
        l = lines[i]
        if (l.strip() == "# llm-switch sampling (managed block; replaced in place on each write)" and
                re.match(r"^ {4}extra_body:.*$", lines[i + 1] if i + 1 < len(lines) else "")):
            i += 1
            key_indent = len(lines[i]) - len(lines[i].lstrip(" "))
            i += 1
            while i < len(lines):
                n = lines[i]
                if not n.strip():
                    i += 1
                    continue
                if len(n) - len(n.lstrip(" ")) <= key_indent:
                    break
                i += 1
            continue
        if re.match(r"^ {4}extra_body:", l) and "llm-switch sampling" in (lines[i - 1] if i else ""):
            # marker already removed but block left (should not happen; defensive)
            key_indent = 4
            i += 1
            while i < len(lines):
                n = lines[i]
                if n.strip() and (len(n) - len(n.lstrip(" ")) <= key_indent):
                    break
                i += 1
            continue
        out.append(l)
        i += 1
    return out


def _ensure_custom_block(lines):
    """Guarantee a `providers:` block with a `  custom:` child; returns (lines, custom_indent) or None."""
    start = None
    for i, l in enumerate(lines):
        if re.match(r"^providers:\s*(#.*)?$", l):
            start = i
            break
    if start is None:
        lines += ["", "providers:"]
        start = len(lines) - 1
    # find the custom child (2-space indent under providers:)
    j = start + 1
    while j < len(lines):
        if re.match(r"^\S", lines[j]) or re.match(r"^ [^ ]", lines[j]):
            break  # left the providers block
        m = re.match(r"^  custom:\s*(#.*)?$", lines[j])
        if m:
            return lines, j
        j += 1
    # insert `  custom:` right after the providers: line
    lines.insert(start + 1, "  custom:")
    return lines, start + 1


def _indent_of_line(lines, idx):
    return len(lines[idx]) - len(lines[idx].lstrip(" "))


def set_values(pairs, probe=True, model=None, base_url=None, clear=False):
    """Validate + probe + write `pairs` ({key: number}) into providers.custom.extra_body.
    Returns dict: {ok, final: {k: v}, dropped: {k: reason}, message}."""
    # --- protect a hand-authored extra_body: never clobber keys this tool doesn't manage ---
    data = _load_yaml().load(open(_cfg_path()))
    cur_eb = ((data.get("providers") or {}).get("custom") or {}).get("extra_body")
    _has_marker = "llm-switch sampling" in open(_cfg_path()).read()
    if not _has_marker and isinstance(cur_eb, dict) and cur_eb:
        # a human (or another tool) put extra_body here without our marker: refuse to build a
        # duplicate key on top of it
        return {"ok": False,
                "error": "refusing: providers.custom.extra_body already holds hand-authored keys %s that this tool does not manage; edit config.yaml by hand first"
                % ", ".join(sorted(cur_eb))}
    if clear and isinstance(cur_eb, dict) and cur_eb:
        unknown = {k: v for k, v in cur_eb.items() if k not in PARAMS}
        if unknown:
            return {"ok": False,
                    "error": "refusing to clear: providers.custom.extra_body contains keys this tool does not manage: %s (edit config.yaml by hand to remove those first)"
                    % ", ".join(sorted(unknown))}
    if clear:
        values = {}
    else:
        values = {}
        for k, raw in pairs.items():
            spec = PARAMS.get(k)
            if spec is None:
                return {"ok": False, "error": "unknown parameter %r (known: %s)" % (k, ", ".join(PARAMS))}
            typ, lo, hi = spec
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return {"ok": False, "error": "%s: not a number (%r)" % (k, raw)}
            if typ is int:
                if isinstance(raw, float) and not raw.is_integer():
                    return {"ok": False, "error": "%s: must be an integer" % k}
                raw = int(raw)
            if not (lo <= raw <= hi):
                return {"ok": False, "error": "%s: %s out of range [%s, %s]" % (k, raw, lo, hi)}
            values[k] = raw

    # --- resolve the live endpoint (same one Hermes sends to) ---
    data = _load_yaml().load(open(_cfg_path()))
    if model is None:
        model = ((data.get("model") or {}).get("default")) or "local-model"
    if base_url is None:
        base_url = ((data.get("providers") or {}).get("custom") or {}).get("api") or "http://127.0.0.1:8091/v1"

    # --- probe the engine for the non-default params (so a rejected key never lands in config) ---
    dropped = {}
    if probe:
        for k in values:
            ok, why = _probe_param(base_url, model, k)
            if not ok:
                dropped[k] = why

    final = {k: v for k, v in values.items() if k not in dropped}

    # probe-unreachable (the live engine could not serve the probe completion: mid-decode
    # with VRAM slots full, or genuinely down) is an environment stall, not a rejected
    # param: reported separately so callers can skip value assertions without failing.
    unreachable = any(w.startswith("unreachable (") for w in dropped.values())

    # --- edit the text (re-read at the last moment so a concurrent change can't be clobbered) ---
    text = open(_cfg_path()).read()
    if ("llm-switch sampling" in text) != _has_marker:
        # the managed marker appeared or vanished between the guard read and now: a human or
        # another tool touched this region mid-call; refuse rather than clobber it.
        return {"ok": False, "error": "config changed during this call; re-run"}
    lines = text.split("\n")
    before = json.dumps(data, sort_keys=True, default=str)
    lines = _remove_block(lines)
    if final:
        lines, _ci = _ensure_custom_block(lines)
        # place the block at the start of the custom: child (before any nested keys); the nested
        # keys (api/name/default_model/...) sit one indent deeper, so insert right after the `custom:` line
        ci = _find_custom_child(lines)
        lines[ci + 1:ci + 1] = _block_lines(final)
    elif not final and values:
        pass  # everything was dropped by the probe: leave the file untouched
    new = "\n".join(lines)

    # --- verify before touching the file ---
    after = _load_yaml().load(new)
    if after is None:
        return {"ok": False, "error": "verify failed: rewritten file does not parse as YAML"}
    after_eb = ((after.get("providers") or {}).get("custom") or {}).get("extra_body")
    if final:
        if after_eb != final:
            return {"ok": False, "error": "verify failed: parsed extra_body %r != intended %r" % (after_eb, final)}
    else:
        if after_eb not in (None, {}):
            return {"ok": False, "error": "verify failed: expected no extra_body, got %r" % after_eb}
    b2, a2 = _strip_eb(data), _strip_eb(after)
    if json.dumps(b2, sort_keys=True, default=str) != json.dumps(a2, sort_keys=True, default=str):
        return {"ok": False, "error": "verify failed: something other than providers.custom.extra_body changed"}

    # --- commit: no-op if identical (repeated clears/sets must not churn backups or mtimes) ---
    if new == text:
        return {"ok": True, "final": final, "dropped": dropped, "unreachable": unreachable,
                "message": "sampler unchanged: %s" % (json.dumps(final, sort_keys=True) if final else "(empty)")}
    bak = _cfg_path() + ".bak-llm-switch-sampling-%s" % time.strftime("%Y%m%d-%H%M%S")
    tmpb = bak + ".tmp"
    with open(tmpb, "w") as f:
        f.write(text)
    os.replace(tmpb, bak)
    tmp = _cfg_path() + ".tmp-sampling"
    with open(tmp, "w") as f:
        f.write(new)
    os.replace(tmp, _cfg_path())

    msg = "sampler written to providers.custom.extra_body: %s" % (
        json.dumps(final, sort_keys=True) if final else "(cleared)")
    if dropped:
        msg += "  DROPPED by engine probe: " + "; ".join("%s (%s)" % (k, v) for k, v in dropped.items())
    msg += "  [applies from NEW Hermes sessions: new chats, cron runs, subagents]"
    return {"ok": True, "final": final, "dropped": dropped, "unreachable": unreachable, "message": msg}


def _find_custom_child(lines):
    start = None
    for i, l in enumerate(lines):
        if re.match(r"^providers:\s*(#.*)?$", l):
            start = i
            break
    j = start + 1
    while j < len(lines):
        if re.match(r"^\S", lines[j]) or re.match(r"^ [^ ]", lines[j]):
            break
        if re.match(r"^  custom:\s*(#.*)?$", lines[j]):
            return j
        j += 1
    raise ValueError("providers.custom block not found (expected after _ensure_custom_block)")


def _strip_eb(data):
    d = json.loads(json.dumps(data, default=str))
    try:
        del d["providers"]["custom"]["extra_body"]
    except (KeyError, TypeError):
        pass
    return d


def _probe_param(base_url, model, key):
    """One 1-token completion with only the candidate param, to learn whether the engine accepts it."""
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "x"}],
                       "max_tokens": 1, key: _probe_val(key)}).encode()
    req = urllib.request.Request(base_url + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
            return True, ""
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode(errors="replace")).get("error", {}).get("message", "")
        except Exception:
            detail = ""
        return False, "HTTP %s %s" % (e.code, detail[:90] or "(no message)")
    except Exception as e:
        return False, "unreachable (%s); not written" % type(e).__name__


def _probe_val(key):
    return {"temperature": 0.7, "top_p": 0.9, "top_k": 50, "min_p": 0.05,
            "repetition_penalty": 1.05, "presence_penalty": 0.1,
            "frequency_penalty": 0.1, "seed": 42}[key]


def probe_and_prune(model=None, base_url=None, probe=True):
    """Re-probe the engine for whatever is currently written, and drop what it rejects.

    Used after a model switch: a param accepted by one engine can 400 on another, and a 400 in
    extra_body would fail every request in every new session. Returns the prune result."""
    cur = get()
    if not cur:
        return {"ok": True, "changed": False, "final": {}, "dropped": {}, "message": "no sampling params set; nothing to check"}
    if probe:
        data = _load_yaml().load(open(_cfg_path()))
        if model is None:
            model = ((data.get("model") or {}).get("default")) or "local-model"
        if base_url is None:
            base_url = ((data.get("providers") or {}).get("custom") or {}).get("api") or "http://127.0.0.1:8091/v1"
        dropped = {}
        for k in cur:
            ok, why = _probe_param(base_url, model, k)
            if not ok:
                dropped[k] = why
    else:
        dropped = {}
    final = {k: v for k, v in cur.items() if k not in dropped}
    if final == cur:
        return {"ok": True, "changed": False, "final": cur, "dropped": {}, "message": "all current params accepted by this engine"}
    res = set_values(final, probe=False, model=model, base_url=base_url)
    if not res.get("ok"):
        return res
    res["changed"] = True
    res["dropped"] = dropped
    res["message"] = "pruned %s for this engine: %s; kept %s" % (
        ", ".join(dropped) or "nothing",
        "; ".join("%s (%s)" % (k, v) for k, v in dropped.items()) if dropped else "",
        json.dumps(final, sort_keys=True) if final else "(cleared)")
    return res


def probe_all(model=None, base_url=None):
    data = _load_yaml().load(open(_cfg_path()))
    if model is None:
        model = ((data.get("model") or {}).get("default")) or "local-model"
    if base_url is None:
        base_url = ((data.get("providers") or {}).get("custom") or {}).get("api") or "http://127.0.0.1:8091/v1"
    out = {}
    for k in PARAMS:
        ok, why = _probe_param(base_url, model, k)
        out[k] = {"supported": ok, "why": why}
    return {"model": model, "base_url": base_url, "params": out}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("get", "set", "probe", "prune"):
        print(__doc__)
        sys.exit(2)
    cmd = sys.argv[1]
    if cmd == "get":
        print(json.dumps(get(), sort_keys=True))
        return
    if cmd == "probe":
        model = bu = None
        for a in sys.argv[2:]:
            if a.startswith("--model="):
                model = a.split("=", 1)[1]
            elif a.startswith("--base-url="):
                bu = a.split("=", 1)[1]
        print(json.dumps(probe_all(model, bu), indent=1, sort_keys=True))
        return
    if cmd == "prune":
        model = bu = None
        no_probe = False
        for a in sys.argv[2:]:
            if a.startswith("--model="):
                model = a.split("=", 1)[1]
            elif a.startswith("--base-url="):
                bu = a.split("=", 1)[1]
            elif a == "--no-probe":
                no_probe = True
        print(json.dumps(probe_and_prune(model, bu, probe=not no_probe), sort_keys=True))
        return
    # set
    no_probe = "--no-probe" in sys.argv
    clear = "--clear" in sys.argv
    model = bu = None
    pairs = {}
    for a in sys.argv[2:]:
        if a.startswith("--model="):
            model = a.split("=", 1)[1]
        elif a.startswith("--base-url="):
            bu = a.split("=", 1)[1]
        elif a in ("--no-probe", "--clear"):
            continue
        elif "=" in a:
            k, v = a.split("=", 1)
            v = v.strip()
            try:
                pairs[k] = int(v) if re.match(r"^-?\d+$", v) else float(v)
            except ValueError:
                pairs[k] = v  # let set_values report the type error
    if clear and pairs:
        print(json.dumps({"ok": False, "error": "--clear cannot be combined with key=value pairs"}, sort_keys=True))
        sys.exit(1)
    res = set_values(pairs, probe=not no_probe and not clear and bool(pairs), model=model, base_url=bu, clear=clear)
    print(json.dumps(res, sort_keys=True))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
