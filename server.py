#!/usr/bin/env python3
"""model-launcher server: web UI + JSON API over a registry of engines.

v0.2.0: the feature graft of llm-launcher/server.py (the as-running launcher) onto this
repo's registry architecture. Each machine-specific piece of the production tree became
either an environment knob (with a documented default) or optional per-engine data in the
registry (a "display" block), so a friend's engines.json drives everything:

  - live inference meters + the Maya-style hardware/history/tiers metrics block (ONE
    /metrics fetch per status poll, shared with the busy parse), gated on shape
  - host sensors: CPU package temperature, CPU load, NVMe composite temperatures (sysfs,
    never fabricated: no sensor means None)
  - restart-as-itself with a rollback ladder, and refusal-projection toggles for engines
    whose display block declares an "ablate" profile (env-configured config/vector paths)
  - sampling-parameter editor (sampling_cfg.py) + self-hosted service discovery
    (discovery.py + services.json), both already generic
  - the supervised switch worker (systemd transient units, survives launcher restarts),
    enabled with LAUNCHER_SUPERVISED=1; the default stays the direct in-process runner
  - the production web UI (with the registry token injected as __UI_TOKEN__) and the
    PyQt6 desktop app (gui.py)

The registry (engines.json) stays the single source of truth for WHAT can be switched.
All switching is delegated to bin/llm-switch (the single source of truth for the lifecycle
and the Hermes profile); this server only drives it, tracks the job, reports progress, and
exposes the registry + a Tailscale-only, token-authenticated API.

Stdlib only. Binds to 127.0.0.1 + the detected Tailscale IP (never the LAN).
  GET  /                  web UI (registry token injected)
  GET  /api/detect        hardware/prereq probe (read-only; the wizard's first screen)
  GET  /api/engines       registered engines + live status
  POST /api/engines       register an engine (token)
  PATCH/DELETE /api/engines/<id>
  POST /api/validate      run the three-step gate on one engine (token)
  GET  /api/status        active engine, job, progress, GPUs, RAM, sensors, metrics, Hermes
  POST /api/switch        trigger a switch (token)
  POST /api/effort        set Hermes thinking effort now (token)
  POST /api/hermes-sync   match Hermes to whatever is serving (token)
  GET  /api/journal       switch log since a cursor
  GET  /api/log           the full switch log (llm-launcher compatibility)
  GET  /api/services      self-hosted services on this box (read-only, discovery.py)
  GET  /api/sampling      the current sampling params (providers.custom.extra_body)
  POST /api/sampling      {"values":{...}} | {"clear":true} | {"probe":true} (token)
  POST /api/power         GPU power cap, when LAUNCHER_GPU_POWER is configured (token)
  POST /api/restart       restart the ACTIVE engine as itself (token)
  POST /api/ablate        toggle an engine's refusal projection (token)
  POST /api/config        set the bind list + the bearer token (token)
Auth: read endpoints open; mutating endpoints require the bearer token (Authorization or
X-Launcher-Token), or the X-Launcher: 1 header the bundled UI sends (same-host UI trust;
the bind is loopback + Tailscale only). Tailscale is the trust boundary.
"""
import glob
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import registry

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("LAUNCHER_PORT", "8799"))
BIND = os.environ.get("LAUNCHER_BIND", "127.0.0.1").split(",")
SWITCH = os.path.join(HERE, "bin", "llm-switch")
REGPATH = os.environ.get("LAUNCHER_REGISTRY",
                         os.path.expanduser("~/.config/model-launcher/engines.json"))
LOGF = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "model-launcher-switch.log")
SERVE_PORT = int(os.environ.get("LAUNCHER_SERVE_PORT", "8091"))   # the port the serving engine exposes
SMOKE_MODEL = os.environ.get("LAUNCHER_SMOKE_MODEL", "local-model")    # the OpenAI /v1 model name to smoke-test
SUPERVISED = os.environ.get("LAUNCHER_SUPERVISED", "1") != "0"    # run switches as systemd transient units (LAUNCHER_SUPERVISED=0 for in-process)
# Root-owned power-cap helper with a NOPASSWD sudoers entry (e.g. /etc/sudoers.d/gpu-power);
# the GPU power panel is off until this is configured.
GPU_POWER = os.environ.get("LAUNCHER_GPU_POWER", "/usr/local/bin/gpu-power")
# SUDO prefix for the power helper; LAUNCHER_SUDO="" runs it directly (tests, non-root boxes)
SUDO = os.environ.get("LAUNCHER_SUDO", "sudo -n").split()
# Refusal-projection data paths, per engine via the registry's display.ablate.cfg_key.
# Empty defaults: the feature simply stays unavailable until configured.
MAYA_CFG = os.environ.get("MAYA_CFG", "")
MAYA_VEC = os.environ.get("MAYA_VEC", "")
UPSTREAM_CFG = os.environ.get("UPSTREAM_CFG", "")
DS4_CFG = os.environ.get("DS4_CFG", "")
DS4_VEC = os.environ.get("DS4_VEC", "")
DS4_ABLATE_LAYER = os.environ.get("DS4_ABLATE_LAYER", "17")      # any layer 1..32 is valid for a cvec
DS4_ABLATE_SCALE = os.environ.get("DS4_ABLATE_SCALE", "1.2245")
MAYA_UNIT = os.environ.get("MAYA_UNIT", "glm-maya.service")
# The executables verified to carry the ablate hook in-process; comma-separated in MAYA_ABLATE_EXES.
ABLATE_EXES = frozenset(exe for exe in
                        os.environ.get("MAYA_ABLATE_EXES",
                                       "/mnt/fastdata/project-maya/build-ablate/strata,"
                                       "/mnt/fastdata/paged-maya-build2/strata,"
                                       "/mnt/fastdata/maya-port-v1.1.46/build/maya").split(",") if exe)

EFFORTS = [
    {"id": "off", "label": "Off", "hint": "No thinking; answers immediately"},
    {"id": "low", "label": "Low", "hint": "Brief thinking"},
    {"id": "medium", "label": "Medium", "hint": "Normal thinking"},
    {"id": "xhigh", "label": "XHigh", "hint": "Deepest thinking; slowest (the model's own default)"},
]
_EFFORT_IDS = {e["id"] for e in EFFORTS}
# Hermes profiles say "none"/"high"; the launcher's effort ids are "off"/"xhigh" (the raw
# "high" string once crashed the desktop app with KeyError, 2026-11-02, so map, never pass through).
_HERMES_EFFORT = {"none": "off", "": "medium", None: "medium", "max": "xhigh", "default": "medium"}

# Generic loading stages shown on the progress bar for engines whose display block has no
# per-engine stages (the engine-specific regex detail is registry data; we never advance on
# time alone).
GENERIC_STAGES = [("Waiting for the engine API", None, None)]

# registry (the single source of truth) loaded at boot; re-read when its mtime changes.
_reg_cache = {"mtime": None, "engines": [], "cfg": {}, "raw": []}
_lock = threading.RLock()
job = {"running": False, "target": None, "effort": None, "started": None, "ended": None,
       "exit": None, "proc": None, "gen": None, "changed_from": None, "leg_started": None,
       "kind": None}   # kind: "switch"|"ablate"|"restart"
start_gen = {"cur": None}

# Derived display structures, rebuilt in place whenever the registry changes (tests patch
# these names, so never rebind them: mutate the contents instead).
TARGETS = []          # card data for the UI: id, unit, name, engine, blurb, facts, primary...
UNITS = {}            # id -> systemd unit
DEFAULT_EFFORT = {}   # id -> launcher effort id for the first switch
ENGINE_STAGES = {}    # id -> [(label, regex, sub-signal)]
STAGED = set()        # ids gated behind LAUNCHER_STAGED_APPROVED=1
ABLATE_PROFILES = {}  # id -> {cfg_key, unit, kind, exe_policy, label}


def _display_from(d):
    """The card/stage/ablate data an engine record may carry; synthesized when absent."""
    disp = d.get("display") or {}
    hermes = (d.get("hermes") or {})
    effort = disp.get("default_effort") or _HERMES_EFFORT.get(str(hermes.get("reasoning_effort", "")).lower(), "medium")
    effort = effort if effort in _EFFORT_IDS else "medium"
    ablate = disp.get("ablate") or None
    out = {
        "id": d.get("id", ""),
        "unit": d.get("unit", ""),
        "name": disp.get("name") or d.get("label") or d.get("id", ""),
        "engine": disp.get("engine") or (f"unit {d.get('unit', '')}" if d.get("unit") else ""),
        "blurb": disp.get("blurb", ""),
        "facts": disp.get("facts") or ([f"port {d.get('port', 8091)}"] if d.get("port") else []),
        "model": disp.get("model") or d.get("api_name", ""),
        "extra": disp.get("extra", ""),
        "primary": bool(disp.get("primary", True)),
        "staged": bool(disp.get("staged", False)),
        "default_effort": effort,
        "stages": [(s[0], s[1], s[2] if len(s) > 2 else None) for s in disp.get("stages") or []]
                  or [(l, r, sub) for l, r, sub in GENERIC_STAGES],
    }
    if ablate:
        out["ablate"] = ablate
        out["ablate"].setdefault("vec_key", "MAYA_VEC")     # module global holding the vector path
        out["ablate"].setdefault("layer_key", None)        # module global holding the default layer arg
        out["ablate"].setdefault("scale_key", None)        # module global holding the default scale arg
    return out


def _rebuild_display(raw_engines):
    """Rebuild TARGETS/UNITS/DEFAULT_EFFORT/ENGINE_STAGES/STAGED/ABLATE_PROFILES in place."""
    targets, units, efforts, stages, staged, ablates = [], {}, {}, {}, set(), {}
    for d in raw_engines:
        t = _display_from(d)
        targets.append(t)
        tid = t["id"]
        units[tid] = t["unit"]
        efforts[tid] = t["default_effort"]
        stages[tid] = t["stages"]
        if t["staged"]:
            staged.add(tid)
        if t.get("ablate"):
            prof = dict(t["ablate"])
            prof.setdefault("unit", t["unit"])
            prof.setdefault("label", t["name"])
            ablates[tid] = prof
    TARGETS[:] = targets
    UNITS.clear(); UNITS.update(units)
    DEFAULT_EFFORT.clear(); DEFAULT_EFFORT.update(efforts)
    ENGINE_STAGES.clear(); ENGINE_STAGES.update(stages)
    STAGED.clear(); STAGED.update(staged)
    ABLATE_PROFILES.clear(); ABLATE_PROFILES.update(ablates)


def _load_registry(force=False):
    mt = os.path.getmtime(REGPATH) if os.path.exists(REGPATH) else None
    if mt != _reg_cache["mtime"] or force:
        raw = []
        engines = []
        cfg = {}
        try:
            if os.path.exists(REGPATH):
                payload = json.load(open(REGPATH))
                raw = payload.get("engines", []) if isinstance(payload, dict) else payload
                cfg = payload.get("config", {}) or {} if isinstance(payload, dict) else {}
                engines = registry.load(REGPATH)
        except (ValueError, OSError):
            engines = []
        _reg_cache.update(mtime=mt, engines=engines, cfg=cfg, raw=raw)
        _rebuild_display(raw)
    return _reg_cache["engines"], _reg_cache["cfg"]


def reload_registry(path=None):
    """Re-read the registry from `path` (default: LAUNCHER_REGISTRY, then REGPATH) and
    rebuild the display structures. Test seams patch the module names, so this must be
    the only writer."""
    global REGPATH
    REGPATH = path or os.environ.get("LAUNCHER_REGISTRY", REGPATH)
    _reg_cache["mtime"] = None
    return _load_registry(force=True)


# Import-time load: tests import server and read TARGETS/UNITS directly, and the API/UI
# need the roster before the first request. If the production registry is missing AND no
# explicit LAUNCHER_REGISTRY is set, fall back to the committed fixture (tests/fixtures/
# engines.json) so a fresh clone boots with a realistic roster and the copied production
# suites see the real roster shape. installer/install.sh writes the real one.
if not os.path.exists(REGPATH) and not os.environ.get("LAUNCHER_REGISTRY"):
    _fixture_reg = os.path.join(HERE, "tests", "fixtures", "engines.json")
    if os.path.exists(_fixture_reg):
        REGPATH = _fixture_reg
_load_registry()


def _raw_by_id():
    return {d.get("id"): d for d in _reg_cache["raw"]}


def _save_registry(engines, cfg=None, raw_extras=None):
    """Atomic write of engines + config; raw_extras carries registry data the Engine
    dataclass does not model (e.g. display blocks), merged back per id."""
    raw_extras = raw_extras or _raw_by_id()
    out = []
    for e in engines:
        rec = _engine_dicts([e])[0]
        extra = raw_extras.get(e.id) or {}
        for k, v in extra.items():
            if k not in rec:
                rec[k] = v
        out.append(rec)
    payload = {"engines": out}
    if cfg is not None:
        payload["config"] = cfg
    d = os.path.dirname(os.path.abspath(REGPATH))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".engines.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        os.replace(tmp, REGPATH)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    _load_registry(force=True)


def _engine_dicts(engines):
    return [{"id": e.id, "label": e.label, "unit": e.unit, "container": e.container,
             "port": e.port, "api_name": e.api_name, "health_url": e.health_url,
             "boot_budget_s": e.boot_budget_s, "gpu_free_mib": e.gpu_free_mib,
             "require_mount": e.require_mount,
             "served_name": e.served_name, "verify_script": e.verify_script,
             "hermes": {"reasoning_effort": e.hermes.reasoning_effort,
                        "max_concurrent_children": e.hermes.max_concurrent_children,
                        "child_timeout_seconds": e.hermes.child_timeout_seconds,
                        "stale_timeout_seconds": e.hermes.stale_timeout_seconds},
             "default": e.default} for e in engines]


def registry_payload(engines):
    return {"engines": _engine_dicts(engines)}


# ---- low-level helpers ----
def sh(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def _http_get_json(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def unit_state(u):
    return sh(["systemctl", "--user", "is-active", u]) or "unknown"


def hermes_settings():
    """The Hermes keys llm-switch manages, read straight from config.yaml (cached by mtime)."""
    path = os.path.expanduser("~/.hermes/config.yaml")
    try:
        mt = os.path.getmtime(path)
        if mt != hermes_settings._cache.get("mtime"):
            import yaml
            c = yaml.safe_load(open(path)) or {}
            d, pr = c.get("delegation") or {}, (c.get("providers") or {}).get("custom") or {}
            ag = c.get("agent") or {}
            hermes_settings._cache.update(mtime=mt, val={
                "reasoning": ag.get("reasoning_effort"), "children": d.get("max_concurrent_children"),
                "child_timeout": d.get("child_timeout_seconds"), "stale_timeout": pr.get("stale_timeout_seconds"),
                "base_url": pr.get("api"), "model": (c.get("model") or {}).get("default")})
    except Exception as e:
        return {"error": str(e)[:200]}
    return hermes_settings._cache["val"]
hermes_settings._cache = {}


def gpus():
    out = []
    for line in sh(["nvidia-smi", "--query-gpu=index,memory.used,memory.total,temperature.gpu,power.draw",
                    "--format=csv,noheader,nounits"]).splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) == 5:
            out.append({"index": int(p[0]), "used": int(p[1]), "total": int(p[2]), "temp": int(p[3]),
                        "power": float(p[4]) if p[4] not in ("[N/A]", "") else None})
    return out


def ram():
    m = {}
    with open("/proc/meminfo") as f:
        for line in f:
            m[line.split(":")[0]] = int(line.split()[1])
    return {"total_gb": round(m["MemTotal"] / 1048576, 1),
            "used_gb": round((m["MemTotal"] - m["MemAvailable"]) / 1048576, 1)}


def ram_used_gib():
    m = {}
    with open("/proc/meminfo") as f:
        for line in f:
            m[line.split(":")[0]] = int(line.split()[1])
    return (m["MemTotal"] - m["MemAvailable"]) / 1048576


def tail(n):
    try:
        with open(LOGF) as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


def journal_since(unit, since):
    if not unit:
        return tail(200)
    args = ["journalctl", "--user", "-u", unit, "-n", "200", "-o", "cat", "--no-pager"]
    if since:
        args += ["--since", f"@{int(since)}"]
    return sh(args, timeout=15)


def detect():
    """Hardware + prerequisite probe. The wizard's first screen and the agent's first call."""
    import shutil
    tailscale_ip = None
    try:
        out = sh(["tailscale", "ip", "-4"], timeout=5)
        tailscale_ip = out.strip() or None
    except Exception:
        pass
    gpu_lines = sh(["nvidia-smi", "--query-gpu=index,name,memory.total", "--format=csv,noheader"]).splitlines()
    gpus_info = []
    for line in gpu_lines:
        p = [x.strip() for x in line.split(",")]
        if len(p) == 3:
            gpus_info.append({"index": int(p[0]), "name": p[1], "vram_mib": int(p[2])})
    def has(prog):
        return shutil.which(prog) is not None
    docker_nvidia = False
    if has("docker"):
        docker_nvidia = "nvidia" in sh(["docker", "info", "--format", "{{.RuntimeName}} {{.Runtimes}}"], timeout=5)
    hermes_cfg = os.path.exists(os.path.expanduser("~/.hermes/config.yaml"))
    return {
        "os": os.uname().sysname,
        "nvidia_gpus": gpus_info,
        "tailscale_ip": tailscale_ip,
        "docker": has("docker"),
        "docker_nvidia_runtime": docker_nvidia,
        "systemd_user": has("systemctl") and sh(["systemctl", "--user", "is-system-running"], timeout=5) != "",
        "ollama": has("ollama"),
        "hermes_config": hermes_cfg,
        "free_ports_sample": _free_ports(),
    }


def _free_ports():
    import socket
    free = []
    for port in (8091, 8082, 11434, 1234, 8799):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            free.append(port)
        except OSError:
            pass
        finally:
            s.close()
    return free


# ------------------------------------------------------------------
# CPU temperature / load / NVMe temperatures: the engine's JSON block does not carry
# them, so the launcher samples the host's own sensors. A package temperature is a slow
# signal (a second or two of lag costs nothing) and the ring buffer means a sparkline
# with no engine cooperation at all. k10temp's Tctl is what `sensors` calls the package;
# coretemp/zenpower name the same sensor differently, so all three are accepted. Never
# returns a fabricated value: no sensor means None, and the card says so.
# ------------------------------------------------------------------
CPU_RING = 60            # samples kept; one per status poll
_cpu_hist = []
_cpu_hist_lock = threading.Lock()
_cpu_load_hist = []
_cpu_load_lock = threading.Lock()
_cpu_load_last = None      # (busy, total) jiffies of the previous sample
_nvme_hist = []
_nvme_lock = threading.Lock()


def cpu_temp_readings():
    """(package_C, [per-CCD C...]) from sysfs hwmon, or (None, []). Never raises."""
    for name_path in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        try:
            with open(name_path) as f:
                chip = f.read().strip()
            if chip not in ("k10temp", "coretemp", "zenpower"):
                continue
            base = os.path.dirname(name_path)
            pkg, ccds = None, []
            for lbl_path in sorted(glob.glob(os.path.join(base, "temp*_label"))):
                try:
                    with open(lbl_path) as f:
                        lbl = f.read().strip()
                    with open(lbl_path.replace("_label", "_input")) as f:
                        c = round(int(f.read().strip()) / 1000, 1)
                except (OSError, ValueError):
                    continue
                if lbl in ("Tctl", "Tcctl", "Package id 0", "Physical id 0"):
                    pkg = c
                elif lbl.startswith(("Tccd", "Core ")) or lbl in ("Tdie",):
                    ccds.append(c)
            if pkg is None:
                try:
                    with open(os.path.join(base, "temp1_input")) as f:
                        pkg = round(int(f.read().strip()) / 1000, 1)
                except (OSError, ValueError):
                    pass
            if pkg is not None:
                return pkg, ccds
        except OSError:
            continue
    return None, []


def cpu_temp():
    """CPU package temperature (C) from sysfs hwmon: k10temp/coretemp/zenpower Tctl/Pkg.
    Returns None when no CPU sensor is exposed (e.g. inside a container)."""
    for name_path in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        try:
            with open(name_path) as f:
                chip = f.read().strip()
            if chip not in ("k10temp", "coretemp", "zenpower"):
                continue
            base = os.path.dirname(name_path)
            # Prefer the labelled package sensor (Tctl / Package id 0), else temp1.
            for lbl_path in sorted(glob.glob(os.path.join(base, "temp*_label"))):
                with open(lbl_path) as f:
                    lbl = f.read().strip()
                if lbl in ("Tctl", "Tcctl", "Package id 0", "Physical id 0"):
                    with open(lbl_path.replace("_label", "_input")) as f:
                        return round(int(f.read().strip()) / 1000, 1)
            with open(os.path.join(base, "temp1_input")) as f:
                return round(int(f.read().strip()) / 1000, 1)
        except (OSError, ValueError):
            continue
    return None


def cpu_temp_note():
    """One sample into the ring, returning the current card values."""
    pkg, ccds = cpu_temp_readings()
    with _cpu_hist_lock:
        if pkg is not None:
            _cpu_hist.append(pkg)
        del _cpu_hist[:-CPU_RING]
        hist = list(_cpu_hist)
    return {"temp_c": pkg, "ccd_c": [round(c, 1) for c in ccds], "history": list(hist)}


def cpu_load_note():
    """Host CPU busy percent since the previous poll, plus a ring for the sparkline.

    Reading /proc/stat twice is the only honest way to get a rate: the deltas are what
    happened between polls, so the first call (no previous sample) returns None rather
    than a fabricated instantaneous number.
    """
    global _cpu_load_last
    try:
        with open("/proc/stat") as f:
            parts = f.readline().split()
        nums = [int(x) for x in parts[1:9]]
    except (OSError, ValueError, IndexError):
        return {"pct": None, "history": []}
    idle, total = nums[3] + nums[4], sum(nums)
    pct = None
    prev = _cpu_load_last
    _cpu_load_last = (idle, total)
    if prev and total > prev[1]:
        d_total = total - prev[1]
        d_idle = idle - prev[0]
        pct = round(100.0 * (d_total - d_idle) / d_total, 1)
    with _cpu_load_lock:
        if pct is not None:
            _cpu_load_hist.append(pct)
        del _cpu_load_hist[:-CPU_RING]
        hist = list(_cpu_load_hist)
    return {"pct": pct, "history": hist}


def nvme_temp_note():
    """Hottest NVMe Composite temperature, plus the per-drive list, plus a ring.

    Worth a card when the box holds the model store and streams tens of GB of weights
    past every switch: these drives publish a crit threshold around 85 C, the one number
    that tells you a big model load is thermally throttling the disk.
    """
    drive_temps = []
    for name_path in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        try:
            with open(name_path) as f:
                chip = f.read().strip()
            if chip != "nvme":
                continue
            base = os.path.dirname(name_path)
            # temp1 is the drive's Composite sensor; temp2/temp3 are per-controller sensors
            # that read close to ambient and would understate the drive.
            for lbl_path in sorted(glob.glob(os.path.join(base, "temp*_label"))):
                with open(lbl_path) as f:
                    if f.read().strip() != "Composite":
                        continue
                with open(lbl_path.replace("_label", "_input")) as f:
                    drive_temps.append(round(int(f.read().strip()) / 1000, 1))
        except (OSError, ValueError):
            continue
    hottest = max(drive_temps) if drive_temps else None
    with _nvme_lock:
        if hottest is not None:
            _nvme_hist.append(hottest)
        del _nvme_hist[:-CPU_RING]
        hist = list(_nvme_hist)
    return {"temp_c": hottest, "drives_c": drive_temps, "history": hist}


# ------------------------------------------------------------------
# Live inference telemetry + the Maya-style metrics block. The engine may publish a JSON
# GET <serve-port>/metrics with an "engine" block and a "live" block (idle | reading
# prompt | generating, tokens, elapsed, tok/s window) plus hardware/history/tiers. Polling
# it during decode is safe for ThreadingHTTPServer engines; other engines differ wildly
# (vLLM serves Prometheus text at the same path, TabbyAPI serves nothing), so gate on
# shape, not path: only a JSON body with the expected keys counts as published. ONE fetch
# per status poll feeds the busy parse, the live block and the metrics block; when the
# fetch fails or the engine wedges, the last-good snapshot is served with stale: true and
# its age, never a hang, and never "stale" for a downed engine (no model serving = no
# live data at all).
# ------------------------------------------------------------------
LIVE_TIMEOUT_S = 2
_live_cache = {"snapshot": None}
_NO_TEXT = object()   # sentinel: no body given -> probe ourselves (one-arg callers)
SPARK_POINTS = 60
HW_KEYS = ("gpu_util", "gpu_mem_used", "gpu_mem_total", "gpu_temp", "gpu_power", "gpu_power_limit",
           "gpu_pcie_gen", "gpu_pcie_gen_max", "gpu_pcie_width", "gpu_pcie_rx_mb", "gpu_pcie_tx_mb",
           "cpu", "ram_used", "ram_total", "disk_read_mb", "disk_write_mb",
           "tok_s", "tok_s_mean", "prefill_tok_s_mean")
HW_HISTORY = ("gpu_util", "gpu_mem_used", "gpu_temp", "gpu_power", "gpu_pcie_rx_mb",
              "cpu", "ram_used", "disk_read_mb", "tok_s", "prefill_tok_s_mean")
TIER_KEYS = ("vram_used", "ram_used", "cpu_n", "vram_gb", "ram_gb", "disk_mb", "disk",
             "ram_fetch", "promo", "engram_ms", "vram_hit", "ms_tok", "tok_s", "time",
             "drafts")


def _num(x):
    """A JSON number, or None. Bools are excluded (True is not 1 for a gauge)."""
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _series(values, points=SPARK_POINTS):
    """The tail of a series as numbers-or-None, capped at `points` samples."""
    if not isinstance(values, list):
        return None
    out = [_num(v) for v in values[-points:]]
    return out if any(v is not None for v in out) else None


def metrics_text(port=None):
    """The one /metrics fetch of a status poll. Returns the raw body as text, or None on
    failure. Consumers: the Prometheus busy-parse in status(), live_telemetry(text) and
    metrics_block(text)."""
    port = port if port is not None else SERVE_PORT
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=LIVE_TIMEOUT_S) as r:
            return r.read().decode(errors="replace")
    except Exception:
        return None


def live_telemetry(text=_NO_TEXT):
    """Parse the serving engine's JSON /metrics (text= the shared fetch's body; None =
    that fetch already failed -> stop, never a second fetch) or, when called one-arg,
    probe it ourselves. Returns the flattened live block (engine field names verbatim)
    or None on failure/unknown shape."""
    if text is _NO_TEXT:
        text = metrics_text()
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    eng, lv = data.get("engine"), data.get("live")
    if not isinstance(eng, dict) or not isinstance(lv, dict):
        return None
    return {"available": True, "model": eng.get("model"), "stale": False,
            "time": data.get("time"), **lv}


def live_snapshot(up, text=_NO_TEXT):
    """The /api/status payload's "live" value: fresh when the engine answers, else the
    last-good snapshot marked stale (only while a model is actually up), else
    {"available": False}. Freshness age is computed at serve time, from the engine's own
    metrics build timestamp. text= the shared /metrics body (None = fetch already failed)."""
    snap = live_telemetry(text)
    with _lock:
        if snap is not None:
            snap["stale"] = False
        else:
            cached = _live_cache["snapshot"]
            snap = dict(cached, stale=True) if (cached and up) else None
        if snap is not None and isinstance(snap.get("time"), (int, float)):
            snap["age_s"] = round(max(0.0, time.time() - snap["time"]), 1)
        if snap is not None:
            _live_cache["snapshot"] = dict(snap)   # complete (age included): cache == payload
    return snap if snap is not None else {"available": False}


def metrics_block(text=_NO_TEXT):
    """The /api/status "metrics" value: the engine's hardware + history + tiers, whitelisted.

    Returns {"available": False} for engines that do not publish the JSON block. Never
    raises: a malformed body degrades to unavailable instead of 500-ing the whole poll.
    """
    if text is _NO_TEXT:
        text = metrics_text()
    if text is None:
        return {"available": False}
    try:
        data = json.loads(text)
    except ValueError:
        return {"available": False}
    if not isinstance(data, dict):
        return {"available": False}
    hw, eng = data.get("hardware"), data.get("engine")
    static_ = data.get("hardware_static") if isinstance(data.get("hardware_static"), dict) else {}
    totals = data.get("totals") if isinstance(data.get("totals"), dict) else {}
    tiers = data.get("tiers") if isinstance(data.get("tiers"), dict) else {}
    hist = data.get("history") if isinstance(data.get("history"), dict) else {}
    out = {"available": False}
    if isinstance(hw, dict):
        # per-GPU rows keep their own values: the tiles show "mean of 2 cards" and the
        # sub-line lists each card, exactly like the engine's own dashboard
        gpus_list = []
        for g in (hw.get("gpus") or []):
            if isinstance(g, dict):
                gpus_list.append({k: _num(g.get(k)) for k in
                                  ("index", "util", "mem_used", "mem_total", "temp", "power",
                                   "power_limit", "pcie_gen", "pcie_gen_max", "pcie_width", "pcie_rx_mb")})
        out.update({k: _num(hw.get(k)) for k in HW_KEYS if k in hw})
        out["gpus"] = gpus_list
        out["history"] = {k: s for k in HW_HISTORY if (s := _series(hist.get(k))) is not None}
        out["available"] = True
    if isinstance(eng, dict):
        out["engine"] = {k: eng.get(k) for k in
                         ("model", "model_label", "engine_kind", "max_context", "context",
                          "kv_resident", "expert_slots", "cpu_experts", "ram_experts", "gpu_count")
                         if k in eng}
        # the engine reports CPU topology in its static block, not engine: the CPU card's
        # sub-line ("32 cores · 64 threads") comes from here
        for k in ("cores", "threads", "gpu_count", "gpu_name", "cpu_name"):
            if k in static_:
                out["engine"].setdefault(k, static_[k])
    # request totals: "Requests served" is the engine's own counter since it started
    if "requests" in totals:
        out["requests"] = _num(totals.get("requests"))
    # the newest answer: this is where "Prefill · last request" comes from
    rows = data.get("requests")
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        r = rows[0]
        out["last_request"] = {
            "time": _num(r.get("time")),
            "prompt_tokens": _num(r.get("prompt_tokens")),
            "reused": _num(r.get("reused")),
            "output_tokens": _num(r.get("output_tokens")),
            "prefill_tok_s": _num(r.get("prefill_tok_s")),
            "decode_tok_s": _num(r.get("decode_tok_s")),
            "duration_s": _num(r.get("duration_s")),
        }
    now = tiers.get("now")
    if isinstance(now, dict):
        out["tiers"] = {"now": {k: _num(now.get(k)) for k in TIER_KEYS if k in now},
                        "history": {k: s for k in ("ram_fetch", "disk", "promo", "engram_ms")
                                    if (s := _series((tiers.get("history") or {}).get(k))) is not None}}
        out["available"] = True
    return out


def busy_count(mt):
    """None means telemetry unavailable or unrecognized, never idle."""
    if mt is None:
        return None
    if mt.lstrip().startswith('{'):
        try:
            live = json.loads(mt)['live']
            return int(live['active']) + int(live['queued'])
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
    counts = re.findall(r"^vllm:num_requests_(?:running|waiting)\{[^\n]*?\}\s+([\d.]+)", mt, re.M)
    return int(sum(map(float, counts))) if counts else None


def gpu_power():
    """Power-cap state from gpu-power, or available=False when the helper is not installed."""
    if not os.access(GPU_POWER, os.X_OK):
        return {"available": False}
    try:
        return dict(json.loads(sh([GPU_POWER, "status"])), available=True)
    except ValueError:
        return {"available": False, "error": "gpu-power status failed"}


def set_gpu_power(action, watts=None):
    if not GPU_POWER:
        return 501, {"error": "no power helper configured (set LAUNCHER_GPU_POWER)"}
    if action not in ("on", "off", "set"):
        return 400, {"error": f"unknown action {action}"}
    args = SUDO + [GPU_POWER, action]
    if action == "set":
        if not isinstance(watts, int) or isinstance(watts, bool):
            return 400, {"error": "watts must be an integer"}
        args.append(str(watts))
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except Exception as e:
        return 500, {"error": str(e)[:200]}
    if r.returncode:
        return 400, {"error": (r.stderr or r.stdout).strip()[:300] or f"gpu-power exit {r.returncode}"}
    return 200, {"ok": True, "power": json.loads(r.stdout)}


# ---- refusal projection (ablate) ----
# Two mechanisms exist in the wild, both declared per engine in the registry's
# display.ablate block and read by the engine ONLY at start:
#   kind "env"  - the engine reads a config env key naming a raw-float32 direction vector
#                 (the GLM fork reads STRATA_GLM_ABLATE; Project Maya v1.1.46+ renamed the
#                 setting MAYA_*, and a config may legitimately carry either spelling)
#   kind "args" - the engine takes --ablate FILE [--ablate-layer N] [--ablate-scale F] on
#                 the command line (DeepSeek), so the toggle rewrites the config's ARGS
# Either way the toggle is a config write, then a direct unit restart (with a rollback
# ladder) when that engine is the one serving.
ABLATE_KEY_SUFFIXES = ("GLM_ABLATE", "GLM_ABLATE_LAYERS", "GLM_ABLATE_SCALE")


def ablate_keys(env):
    """[(prefix, key, value)] for the refusal keys present in `env` under either spelling.

    MAYA_ is 5 characters and STRATA_ is 7, so the prefix is matched, never sliced by offset.
    """
    out = []
    for k, v in (env or {}).items():
        k = str(k)
        for prefix in ("MAYA_", "STRATA_"):
            if k.startswith(prefix) and k[len(prefix):] in ABLATE_KEY_SUFFIXES:
                out.append((prefix, k, v))
                break
    return out


def ablate_env_on(env):
    """(is_on, vector path) for a config/env dict, under either spelling (MAYA_ wins)."""
    found = {k: v for _, k, v in ablate_keys(env)}
    vec = found.get("MAYA_GLM_ABLATE") or found.get("STRATA_GLM_ABLATE") or ""
    return bool(vec), vec


def ablate_env_set(env, on, vec_path):
    """Turn the refusal keys on/off in `env` without leaving a stale name behind.

    Off removes BOTH spellings (an old config would otherwise keep steering after the
    toggle); on writes the spelling the config already used, else the newer name.
    """
    env = dict(env or {})
    keys = ablate_keys(env)
    prefix = "MAYA_" if any(p == "MAYA_" for p, _, _ in keys) or not keys else "STRATA_"
    for _, k, _ in keys:
        env.pop(k, None)
    if on:
        env[prefix + "GLM_ABLATE"] = vec_path
        env[prefix + "GLM_ABLATE_LAYERS"] = "45"
    return env


def profile_cfg(prof):
    """The profile's config path, resolved when called, never captured at import.

    A literal path in a profile dict made the module-level config globals unreachable:
    tests patched server.MAYA_CFG to a temp file and set_ablate still wrote the LIVE
    config (it did, on 2026-10-28 - the leak stripped production's args and env).
    Resolving through the module global keeps patching meaningful and is idempotent in
    production. Registry display blocks carry the GLOBAL NAME (cfg_key), not the path.
    """
    key = prof.get("cfg_key")
    if key:
        return globals()[key]
    return prof.get("cfg")           # a caller that built its own profile dict


def profile_val(prof, kind):
    """The profile's vector/layer/scale module global by name (vec_key/layer_key/scale_key),
    resolved when called so tests can patch server.MAYA_VEC etc.; None when unset."""
    key = prof.get({"vec": "vec_key", "layer": "layer_key", "scale": "scale_key"}[kind])
    return globals()[key] if key and key in globals() else None


def ablate_exe_ok(exe):
    """Only executables verified to carry the hook (MAYA_ABLATE_EXES), not an arbitrary binary."""
    return exe in ABLATE_EXES and os.path.isfile(exe) and os.access(exe, os.X_OK)


def ablate_exe_policy_ok(cfg, prof):
    """A "patched" engine must be one of the verified builds. An "upstream" engine carries
    the same hook from a local source patch, so for it we only require the binary the
    config names to exist."""
    exe = cfg.get("exe", "")
    if prof.get("exe_policy") == "upstream":
        return bool(exe) and os.path.isfile(exe) and os.access(exe, os.X_OK)
    return ablate_exe_ok(exe)


def running_exe(pid):
    """The executable a process is running, normalised for a binary replaced underneath it.

    readlink(2) appends the literal ' (deleted)' once a relink replaces the inode, so a
    straight realpath comparison against the config's exe fails and the live probe returns
    None - which also silently disables the `pending` detector, since pending is only
    computed when live is not None. Strip the suffix: the process is still that binary,
    just an older build of it (a rebuild is exactly when pending matters most).
    """
    try:
        path = os.readlink(f"/proc/{pid}/exe")
    except (FileNotFoundError, ProcessLookupError):
        return None
    if path.endswith(" (deleted)"):
        path = path[: -len(" (deleted)")]
    return os.path.realpath(path)


def ablate_live_env(exe):
    """Find the engine process under the unit's MainPID, never a global pgrep match."""
    main = int(sh(["systemctl", "--user", "show", "-p", "MainPID", "--value", MAYA_UNIT]))
    todo, seen = [main], set()
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        if os.path.realpath(f"/proc/{pid}/exe") == os.path.realpath(exe):
            with open(f"/proc/{pid}/environ", "rb") as f:
                env = dict(kv.split(b"=", 1) for kv in f.read().split(b"\0") if b"=" in kv)
            return env.get(b"STRATA_GLM_ABLATE", b"").decode()
        with open(f"/proc/{pid}/task/{pid}/children") as f:
            todo.extend(int(child) for child in f.read().split())
    return None


def ablate_live_state(cfg, prof):
    """What the RUNNING engine actually has loaded, read from its own /proc entries."""
    main = int(sh(["systemctl", "--user", "show", "-p", "MainPID", "--value", prof["unit"]]))
    todo, seen, found = [main], set(), None
    exe = cfg.get("exe", "")
    want = os.path.realpath(exe) if exe else ""
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            if want and running_exe(pid) == want:
                if prof["kind"] == "env":
                    with open(f"/proc/{pid}/environ", "rb") as f:
                        env = dict(kv.split(b"=", 1) for kv in f.read().split(b"\0") if b"=" in kv)
                    dec = {k.decode("utf-8", "replace"): v.decode("utf-8", "replace")
                           for k, v in env.items()}
                    on_live, vec_live = ablate_env_on(dec)      # (either spelling: MAYA_ wins)
                    found = {"on": on_live, "vec": vec_live}
                else:
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
                    vec = argv[argv.index("--ablate") + 1] if "--ablate" in argv[:-1] else ""
                    found = {"on": bool(vec), "vec": vec}
                break
            with open(f"/proc/{pid}/task/{pid}/children") as f:
                todo.extend(int(child) for child in f.read().split())
        except (FileNotFoundError, ProcessLookupError):
            continue
    return found


def ablate_status(target="glm-maya"):
    """Refusal-projection state for an engine: the config's requested state plus whether the
    RUNNING engine actually matches it. The engine reads its switch only at start (env for
    kind "env", args for kind "args"), so a config written after the unit started is
    pending until the next restart."""
    prof = ABLATE_PROFILES.get(target)
    if prof is None:
        return {"available": False, "error": f"no refusal projection for {target}"}
    try:
        cfg = json.load(open(profile_cfg(prof)))
        if prof["kind"] == "env":
            on, _cfg_vec = ablate_env_on(cfg.get("env"))
            # the vector is one physical file shared by every env-kind profile: the
            # MAYA_VEC global decides (tests patch it), the config only carries the key
            vec_ok = os.path.exists(MAYA_VEC)
            exe_ok = ablate_exe_policy_ok(cfg, prof)
        else:
            args_vec = ablate_args_vec(cfg.get("args") or [], prof)
            on = bool(args_vec)
            vec_ok = bool(args_vec) and os.path.exists(args_vec)
            # the args kind needs no patched binary: --ablate is in the stock engine's own usage
            exe_ok = bool(cfg.get("exe")) and os.path.isfile(cfg.get("exe", ""))
        out = {"available": bool(exe_ok and vec_ok), "on": on, "exe_ok": exe_ok, "vec_ok": vec_ok,
               "unit": unit_state(prof["unit"]), "target": target, "kind": prof["kind"],
               "label": prof.get("label", "")}
        unit_active = out["unit"] == "active"
        # authoritative live state: the running engine's own environment. Both mechanisms
        # surface there - kind "env" carries the key in the process environ, and for
        # kind "args" the flags are in /proc/<pid>/cmdline. Fall back to the
        # config+mtime heuristic only when unprobeable.
        live = None
        if unit_active:
            try:
                live = ablate_live_state(cfg, prof)
                out["live_vec"] = live.get("vec")
            except Exception:
                live = None
        out["live"] = None if live is None else bool(live.get("on"))
        out["pending"] = bool(unit_active and out["live"] is not None and out["live"] != out["on"])
        return out
    except Exception as e:
        return {"available": False, "error": str(e)[:200], "target": target}


def write_engine_cfg(cfg, path=None):
    """Replace an engine config atomically, keeping its permissions."""
    path = path or MAYA_CFG
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".launcher-cfg-", dir=directory)
    try:
        os.fchmod(fd, os.stat(path).st_mode & 0o777)
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def ablate_args_vec(args, prof=None):
    """The vector path the projection args would use (the profile's own vec_key global when
    present, else the DS4 default). Empty for an args list with no --ablate flag."""
    prof = prof or {}
    return profile_val(prof, "vec") or DS4_VEC


def ablate_args_on(args, prof=None):
    """The args with the projection set, in the order the engine's usage lists them.
    Vector/layer/scale come from the profile's own module globals (vec_key etc.), so a
    registry engine can name its own; the MAYA_/DS4_* defaults keep the original behavior."""
    prof = prof or {}
    vec = profile_val(prof, "vec") or DS4_VEC
    layer = profile_val(prof, "layer") or DS4_ABLATE_LAYER
    scale = profile_val(prof, "scale") or DS4_ABLATE_SCALE
    out = list(args or [])
    for flag in ("--ablate", "--ablate-layer", "--ablate-scale"):
        if flag in out[:-1]:
            i = out.index(flag)
            del out[i:i + 2]
        elif flag in out:
            out.remove(flag)
    return out + ["--ablate", vec, "--ablate-layer", layer, "--ablate-scale", scale]


def ablate_args_off(args):
    """The args with every projection flag removed (the pre-toggle shape)."""
    out = list(args or [])
    for flag in ("--ablate", "--ablate-layer", "--ablate-scale"):
        while flag in out:
            i = out.index(flag)
            if i + 1 < len(out):
                del out[i:i + 2]
            else:
                del out[i]
    return out


def set_ablate(on, target="glm-maya"):
    """Toggle the refusal projection in an engine's config. The engine reads it only at start."""
    prof = ABLATE_PROFILES.get(target)
    if prof is None:
        return 400, {"error": f"no refusal projection for {target}"}
    try:
        cfg = json.load(open(profile_cfg(prof)))
    except Exception as e:
        return 500, {"error": f"cannot read {profile_cfg(prof)}: {e}"}
    if prof["kind"] == "env":
        if on:
            if not ablate_exe_policy_ok(cfg, prof):
                return 409, {"error": "the engine binary is not in place; cannot enable"}
            vec = profile_val(prof, "vec") or MAYA_VEC
            if not os.path.exists(vec):
                return 409, {"error": "the refusal vector file is missing; cannot enable"}
            env = ablate_env_set(cfg.get("env"), True, vec)
        else:
            env = ablate_env_set(cfg.get("env"), False, "")
        cfg["env"] = env
    else:
        if on:
            vec = profile_val(prof, "vec") or DS4_VEC
            if not os.path.exists(vec):
                return 409, {"error": "the refusal control vector is missing; cannot enable"}
            cfg["args"] = ablate_args_on(cfg.get("args"), prof)
        else:
            cfg["args"] = ablate_args_off(cfg.get("args"))
    write_engine_cfg(cfg, profile_cfg(prof))
    return 200, {"ok": True, "on": on, "target": target}


# ---- switch lifecycle ----
def run_switch(target, force, effort=None, preempt=False, gen=None):
    """Direct in-process switch runner (the default). LAUNCHER_SUPERVISED=1 swaps this
    for a systemd transient unit (switch_worker.py) that survives a launcher restart."""
    if SUPERVISED:
        import switch_worker
        args = ["systemd-run", "--user", f"--unit=llm-launcher-switch-{int((gen or time.time()) * 1000000)}",
                "--collect", "--no-block", "--property=Restart=no", "/usr/bin/python3",
                os.path.join(HERE, "switch_worker.py"), str(gen or time.time()), target]
        args += (["--force"] if force else []) + ([f"--effort={effort}"] if effort else [])
        args += (["--preempt"] if preempt else [])
        subprocess.run(args, capture_output=True, text=True, timeout=15)
        return
    args = [SWITCH, target] + (["--force"] if force else []) + ([f"--effort={effort}"] if effort else []) + (["--preempt"] if preempt else [])
    with open(LOGF, "a" if preempt else "w") as log:
        if preempt:
            log.write(f"\n--- changed mind: switching to {target} instead ---\n")
        log.write(f"$ {' '.join(a)}   ({time.strftime('%H:%M:%S')})\n"); log.flush()
        p = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, text=True)
        with _lock:
            job["proc"] = p
        rc = p.wait()
        log.write(f"[exit {rc}] {time.strftime('%H:%M:%S')}\n")
    with _lock:
        if job.get("gen") == gen:
            job.update(running=False, ended=time.time(), exit=rc, proc=None)


def sync_job():
    """Rehydrate a supervised switch after a launcher restart; detect failed transient starts."""
    if not SUPERVISED:
        return
    import switch_worker
    state = switch_worker.load()
    if not state or state.get('kind') != 'switch':
        return
    with _lock:
        if job.get('kind') not in (None, 'switch') and job['running']:
            return
        if state.get('gen', 0) < (job.get('gen') or 0):
            return
        if state['running'] and time.time() - state['leg_started'] > 8:
            unit = state.get('unit')
            if unit and sh(['systemctl', '--user', 'show', unit, '-p', 'ActiveState', '--value']) not in ('active', 'activating'):
                # A failed systemd-run must never leave a permanent phantom job.
                # Do not claim restoration: a worker killed after stopping the model
                # needs operator attention, visible in the log and status.
                switch_worker.finish_if_current(state['gen'], 1)
                state = switch_worker.load() or state
        job.update(state)


def start_switch(target, force, effort=None, preempt=False):
    engines, _ = _load_registry()
    ids = {e.id for e in engines}
    if target not in ids:
        return 400, {"error": f"unknown engine {target} (registered: {sorted(ids)})"}
    if target in STAGED and not _staged_gate_open():
        return 409, {"error": "this engine is staged but its live trial needs separate approval; switching is locked"}
    if effort and effort not in _EFFORT_IDS:
        return 400, {"error": f"unknown effort {effort}"}
    sync_job()
    with _lock:
        taking_over = job["running"]
        if taking_over and not preempt:
            return 409, {"error": f"a switch to {job['target']} is already running"}
        if taking_over and job["target"] == target:
            return 200, {"ok": True, "target": target, "note": "already switching to that engine"}
        gen = time.time()
        started = job["started"] if taking_over else gen
        default_effort = "medium"
        for e in engines:
            if e.id == target:
                default_effort = DEFAULT_EFFORT.get(target, "medium")
        # snapshot BEFORE the running update: a failed dispatch must restore exactly this
        previous = {k: v for k, v in job.items() if k != 'proc'}
        job.update(running=True, target=target, effort=effort or default_effort, started=started, ended=None,
                   exit=None, gen=gen, changed_from=job["target"] if taking_over else None, leg_started=gen,
                   kind="switch")
        if SUPERVISED:
            import switch_worker
            unit = f"llm-launcher-switch-{int(gen * 1000000)}"
            state = dict(previous)
            state.update(running=True, target=target, effort=effort or default_effort,
                         started=started, ended=None, exit=None, gen=gen,
                         changed_from=job["target"] if taking_over else None,
                         leg_started=gen, kind="switch", unit=unit)
            try:
                switch_worker.save(state)
                args = ["systemd-run", "--user", f"--unit={unit}", "--collect", "--no-block",
                        "--property=Restart=no", "/usr/bin/python3",
                        os.path.join(HERE, "switch_worker.py"), str(gen), target]
                args += (["--force"] if force else []) + ([f"--effort={effort}"] if effort else [])
                args += (["--preempt"] if taking_over else [])
                launch = subprocess.run(args, capture_output=True, text=True, timeout=15)
                if launch.returncode:
                    raise RuntimeError((launch.stderr or launch.stdout).strip())
            except subprocess.TimeoutExpired:
                # systemd-run may have accepted the job before its client timed out.
                # Keep the reserved state so a retry cannot start a second switch.
                job.update(state)
                return 202, {"ok": True, "target": target, "unit": unit,
                             "note": "dispatch timed out; checking the supervised unit before another switch"}
            except (OSError, RuntimeError) as exc:
                switch_worker.save(previous)
                job.update(previous)
                return 500, {"error": f"supervised switch did not start: {str(exc)[:240]}"}
            job.update(state)
            return 202, {"ok": True, "target": target, "unit": unit}
        else:
            threading.Thread(target=run_switch, args=(target, force, effort, taking_over, gen), daemon=True).start()
    return 202, {"ok": True, "target": target}


def _wait_models_up(port=None, tries=150, delay=10):
    """Poll the serve port /v1/models until it answers or the budget (tries x delay s) runs out."""
    port = port if port is not None else SERVE_PORT
    for _ in range(tries):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=3) as r:
                json.load(r); return True
        except Exception:
            time.sleep(delay)
    return False


def _smoke_answer(port=None, model=None):
    """One real completion; a model listing alone does not prove readiness."""
    port = port if port is not None else SERVE_PORT
    model = model or SMOKE_MODEL
    try:
        body = json.dumps({"model": model, "messages": [{"role": "user", "content": "Reply with exactly: ready"}],
                           "max_tokens": 8, "temperature": 0}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            answer = json.load(r)["choices"][0]["message"]["content"].strip()
        return True, answer
    except Exception as e:
        return False, f"FAILED: {e}"


def _ablate_smoke():
    """Confirm a real answer; a model listing alone does not prove readiness."""
    ok, answer = _smoke_answer()
    return ok and answer.casefold().rstrip(".!") == "ready", answer


# ---- restart-as-itself + ablate restart (both with rollback ladders) ----
def run_ablate_restart(target, previous_cfg):
    """Restart the target engine directly (systemctl restart), NOT via bin/llm-switch:
    llm-switch short-circuits 'already serving' for the same target and never restarts.
    Job bookkeeping mirrors start_switch so the UI's progress machinery works. On a failed
    start, a rollback ladder restores a working model (pre-toggle config -> projection off
    -> the default engine): an agent may be served by this engine and must not be left down."""
    prof = ABLATE_PROFILES[target]
    unit, cfg_path = prof["unit"], profile_cfg(prof)
    recovered = False
    with open(LOGF, "w") as log:
        def w(msg):
            log.write(msg + "\n"); log.flush()
        w(f"$ restart {target} (refusal-projection toggle)   ({time.strftime('%H:%M:%S')})")
        w(f"starting {unit}")
        p = subprocess.Popen(["systemctl", "--user", "restart", unit],
                             stdout=log, stderr=subprocess.STDOUT, text=True)
        with _lock:
            job["proc"] = p
            job["gen"] = time.time()
        rc = p.wait()
        up = _wait_models_up()
        if up:
            up, smoke = _ablate_smoke()
            # progress-parser contract lines (same shapes bin/llm-switch writes; progress()
            # keys on "^UP after", "^smoke:" and "DONE:" and misreports success without DONE:)
            w(f"UP after restart\nsmoke: {smoke}")
            w(f"DONE: {target} is serving" if up else "FAILED: smoke did not answer")
        if not up:
            # ---- rollback ladder: restore a working model before giving up
            w(f"[exit {rc}] model did not answer after restart; entering the rollback ladder")
            # step 1: restore the exact pre-toggle config, including the executable
            try:
                write_engine_cfg(previous_cfg, cfg_path)
                w("RECOVER: exact pre-toggle config restored; restarting")
            except Exception as e:
                w(f"RECOVER: could not rewrite config: {e}")
            subprocess.run(["systemctl", "--user", "restart", unit], capture_output=True, text=True)
            if _wait_models_up() and _ablate_smoke()[0]:
                w(f"RECOVER: pre-toggle {target} is UP")
                w(f"DONE: {target} recovered with pre-toggle config")
                recovered = True
            else:
                # step 2: keep the executable; remove only the projection switch
                try:
                    cfg = json.load(open(cfg_path))
                    if prof["kind"] == "env":
                        cfg["env"] = ablate_env_set(cfg.get("env"), False, "")
                    else:
                        cfg["args"] = ablate_args_off(cfg.get("args"))
                    write_engine_cfg(cfg, cfg_path)
                    w("RECOVER: projection switch removed; keeping the original executable")
                except Exception as e:
                    w(f"RECOVER: could not remove the projection switch: {e}")
                subprocess.run(["systemctl", "--user", "restart", unit], capture_output=True, text=True)
                if _wait_models_up() and _ablate_smoke()[0]:
                    w(f"RECOVER: {target} is UP with projection off")
                    w(f"DONE: {target} recovered on original executable")
                    recovered = True
                else:
                    # step 3: last resort, the default engine
                    default = next((e.id for e in _load_registry()[0] if e.default), None)
                    w(f"RECOVER: {target} still down; falling back to the default engine ({default})")
                    if default:
                        subprocess.run([SWITCH, default], capture_output=True, text=True)
                    w("RECOVER: default-engine fallback launched (see bin/llm-switch's own log for its progress)")
    exit_code = 0 if (up or recovered) else 1
    with _lock:
        job.update(running=False, ended=time.time(), exit=exit_code, proc=None)


def start_ablate_restart(target, previous_cfg):
    """Bookkeeping wrapper around run_ablate_restart (mirrors start_switch's job shape)."""
    with _lock:
        if job["running"]:
            return 409, {"error": "a switch is already running"}
        gen = time.time()
        job.update(running=True, target=target, effort=DEFAULT_EFFORT.get(target, "medium"), started=gen,
                   ended=None, exit=None, gen=gen, changed_from=None, leg_started=gen, kind="ablate")
    threading.Thread(target=run_ablate_restart, args=(target, previous_cfg), daemon=True).start()
    return 202, {"ok": True, "target": target}


def run_restart(target):
    """Restart the ACTIVE engine as itself (no config change, no model change): systemctl
    restart directly, NOT via bin/llm-switch (llm-switch short-circuits 'already serving'
    and never restarts). One plain retry (nothing to revert in a restart), then the
    default engine as last resort. Progress bookkeeping mirrors start_ablate_restart so
    the UI's progress machinery works; the log carries the same contract lines the
    progress parser keys on ('^UP after', '^smoke:', 'DONE:')."""
    unit = UNITS[target]
    recovered = False
    with open(LOGF, "w") as log:
        def w(msg):
            log.write(msg + "\n"); log.flush()
        w(f"$ restart {unit} (restart as itself)   ({time.strftime('%H:%M:%S')})")
        w(f"starting {unit}")
        p = subprocess.Popen(["systemctl", "--user", "restart", unit],
                             stdout=log, stderr=subprocess.STDOUT, text=True)
        with _lock:
            job["proc"] = p
        rc = p.wait()
        up = _wait_models_up()
        if not up:
            w(f"RECOVER: API did not come up; retrying {unit} once")
            subprocess.run(["systemctl", "--user", "restart", unit], capture_output=True, text=True)
            up = _wait_models_up()
        if up:
            ok, smoke = _smoke_answer()
            w(f"UP after restart\nsmoke: {smoke}")
            w("DONE: " + UNITS[target].replace(".service", "") + " is serving" if ok and "ready" in smoke.lower()
              else "FAILED: smoke did not answer")
        else:
            # ---- rollback ladder: restore a working model before giving up
            default = next((e.id for e in _load_registry()[0] if e.default), None)
            w(f"RECOVER: {target} still down; falling back to the {(default or 'default engine').upper()}"
              f" (llm-switch {default or ''})")
            if default:
                subprocess.run([SWITCH, default], capture_output=True, text=True)
            w("RECOVER: default-engine fallback launched (see bin/llm-switch's own log for its progress)")
    exit_code = 0 if (up or recovered) else 1
    with _lock:
        if job.get("gen") == start_gen.get("cur"):   # a newer job owns the bookkeeping now
            job.update(running=False, ended=time.time(), exit=exit_code, proc=None)


def start_restart(target):
    if target not in UNITS:
        return 400, {"error": f"unknown target {target}"}
    with _lock:
        if job["running"]:
            return 409, {"error": f"a switch to {job['target']} is already running"}
        gen = time.time()
        start_gen["cur"] = gen
        job.update(running=True, target=target, effort=DEFAULT_EFFORT.get(target, "medium"), started=gen,
                   ended=None, exit=None, gen=gen, changed_from=None, leg_started=gen, kind="restart")
    threading.Thread(target=run_restart, args=(target,), daemon=True).start()
    return 202, {"ok": True, "target": target, "kind": "restart"}


def progress(j, gpus_list=None):
    """Factual loading progress for a switch: the last milestone the engine itself has
    logged (registry stages), a live sub-signal (GPU memory / RAM filling toward what that
    engine measurably holds when loaded), and whether the model has actually answered a
    test prompt. Never advances on time alone."""
    if not j.get("target"):
        return None
    tid, log = j["target"], "\n".join(tail(400))
    if "--- changed mind" in log:
        log = log.rsplit("--- changed mind", 1)[1]
    stages = ENGINE_STAGES.get(tid) or [(l, r, sub) for l, r, sub in GENERIC_STAGES]
    steps = ["Stopping the current model"] + [x[0] for x in stages] + ["Answering a test prompt", "Updating Hermes", "Ready"]
    idx, sub, detail = 0, None, ""
    if re.search(r"^starting \S+", log, re.M):
        idx = 1
        leg = j.get("leg_started") or j["started"]
        unit = UNITS.get(tid)
        jr = journal_since(unit, leg) if unit else ""
        for k, (_, rx, _) in enumerate(stages):
            if rx and re.search(rx, jr, re.M):
                idx = 1 + k
        sig = stages[idx - 1][2] if 0 <= idx - 1 < len(stages) else None
        if sig and not re.search(r"^UP after", log, re.M):
            gpus_list = gpus_list if gpus_list is not None else gpus()
            vram = sum(g["used"] for g in gpus_list)
            baseline = _ram_base.get(leg)
            ram = ram_used_gib() - baseline if baseline is not None else None
            parts, fr = [], []
            if sig[0] in ("ram", "ram+vram") and ram is not None:
                fr.append(max(0.0, min(1.0, ram / sig[1]))); parts.append(f"RAM +{max(0, ram):.0f} of ~{sig[1]} GB")
            if sig[0] in ("vram", "ram+vram"):
                target = sig[-1]
                fr.append(max(0.0, min(1.0, vram / target))); parts.append(f"GPU {vram/1024:.1f} of ~{target/1024:.0f} GB")
            sub, detail = (sum(fr) / len(fr) if fr else None), " · ".join(parts)
    if re.search(r"^UP after", log, re.M):
        idx = len(steps) - 3
    if re.search(r"^smoke:", log, re.M):
        idx = len(steps) - 2
    ready = "DONE:" in log and j.get("exit") == 0
    if ready:
        idx = len(steps) - 1
    if re.search(r"rolling back|restoring previous target|restoring .* fallback|default-engine fallback", log, re.I):
        detail = "New model failed; restoring the previous model (or the default engine)"
    pct = (idx + (sub or 0)) / (len(steps) - 1) * 100
    return {"steps": steps, "index": idx, "sub": sub, "pct": round(pct, 1), "detail": detail, "ready": ready}


_ram_base = {}   # switch start time -> RAM used (GiB) when the new unit started (old model already stopped)


def _staged_gate_open():
    """Two names for the same approval knob: LAUNCHER_STAGED_APPROVED (the launcher's own
    knob) or ORCA_LIVE_TRIAL (the original Orca-trial knob the production tree set)."""
    return os.environ.get("LAUNCHER_STAGED_APPROVED") == "1" or os.environ.get("ORCA_LIVE_TRIAL") == "1"


def status():
    engines, _ = _load_registry()
    sync_job()
    states = {e.id: unit_state(e.unit) for e in engines if e.unit}
    active = next((k for k, v in states.items() if v in ("active", "activating")), None)
    serve_port = SERVE_PORT
    for e in engines:
        if e.id == active:
            serve_port = e.port
            break
    models, up = [], False
    active_eng = next((e for e in engines if e.id == active), None)
    # try the engine's own health_url first (works for Ollama /api/tags, vLLM /v1/models, etc.)
    if active_eng and active_eng.health_url:
        try:
            data = _http_get_json(active_eng.health_url)
            up = True
            if isinstance(data, dict):
                # OpenAI-style /v1/models -> {"data":[{"id":..}]}
                if "data" in data and isinstance(data["data"], list):
                    models = [m.get("id") for m in data["data"] if isinstance(m, dict)]
                # Ollama /api/tags -> {"models":[{"name":..}]}
                elif "models" in data and isinstance(data["models"], list):
                    models = [m.get("name") for m in data["models"] if isinstance(m, dict)]
                # fallback: use the engine's registered api_name
                if not models:
                    models = [active_eng.api_name]
            elif isinstance(data, list):
                models = [data]
        except Exception:
            pass
    if not up:
        # last resort: the OpenAI endpoint on the serve port
        try:
            models = [m["id"] for m in _http_get_json(f"http://127.0.0.1:{serve_port}/v1/models")["data"]]
            up = True
        except Exception:
            pass
    mt = metrics_text(serve_port)   # the ONE /metrics fetch of this poll (None on failure)
    busy = busy_count(mt)
    live = live_snapshot(up, mt)    # best-effort JSON live block; None -> cached/False inside
    metrics = metrics_block(mt)     # same body: hardware + sparkline history + expert tiers
    cpu_t = cpu_temp_note()         # host sensor: the engine's block has no CPU temperature
    cpu_l = cpu_load_note()         # host load: this engine publishes no CPU utilisation
    nvme = nvme_temp_note()         # the drives the model store lives on
    hermes = hermes_settings()
    with _lock:
        j = {k: v for k, v in job.items() if k != "proc"}
    j["tail"] = tail(40)
    j["progress"] = progress(j) if (j["running"] or j["target"]) else None
    out = {"time": time.time(), "active": active, "states": states, "up": up, "models": models,
           "busy": busy, "live": live, "metrics": metrics,
           "gpus": gpus(), "cpu": cpu_t["temp_c"], "cpu_temp": cpu_t, "cpu_load": cpu_l, "nvme_temp": nvme,
           "ram": ram(), "hermes": hermes, "job": j, "targets": TARGETS, "efforts": EFFORTS,
           "engines": _engine_dicts(engines),
           "effort_now": {"none": "off", None: "default (xhigh)"}.get(hermes.get("reasoning"), hermes.get("reasoning")),
           "staged_approved": _staged_gate_open(),
           "orca_trial_approved": _staged_gate_open(),   # kept for older clients
           "ablates": {tid: ablate_status(tid) for tid in ABLATE_PROFILES}}
    if GPU_POWER:
        out["power"] = gpu_power()
    if active:
        out["ablate"] = ablate_status(active)   # kept for older clients
    return out


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        """Mutating endpoints require the bearer token from the registry config, or the
        X-Launcher: 1 header the bundled UI sends (same-host UI trust; the bind is
        loopback + Tailscale only)."""
        _, cfg = _load_registry()
        tok = cfg.get("token")
        if self.headers.get("X-Launcher") == "1":
            return True
        # No token configured: the UI header alone authorizes (same-host UI trust; the bind
        # is loopback + Tailscale only) and a bare API mutation is refused (403), exactly
        # like the production tree. Once a token is set, the bearer token also authorizes.
        auth = self.headers.get("Authorization", "")
        hdr = self.headers.get("X-Launcher-Token", "")
        return bool(tok) and (auth == f"Bearer {tok}" or hdr == tok)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            p = os.path.join(HERE, "index.html")
            if os.path.exists(p):
                with open(p, "rb") as f:
                    html = f.read().decode("utf-8", "replace")
                # the browser UI authenticates its own mutating calls with the registry
                # token, injected into the page (only reachable over 127.0.0.1 + Tailscale).
                # Direct/API callers still send the token themselves; the page-bound copy
                # is never logged.
                _, cfg = _load_registry()
                tok = cfg.get("token", "")
                html = html.replace("__UI_TOKEN__", tok)
                return self.send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return self.send(200, b"<h1>model-launcher</h1><p>web UI not built yet; use the JSON API.</p>",
                             "text/html; charset=utf-8")
        if self.path == "/api/detect":
            return self.send(200, detect())
        if self.path == "/api/engines":
            engines, _ = _load_registry()
            states = {e.id: unit_state(e.unit) for e in engines if e.unit}
            return self.send(200, {"engines": _engine_dicts(engines), "states": states})
        if self.path == "/api/status":
            return self.send(200, status())
        if self.path.split("?")[0] == "/api/services":
            ts_ip = TS_IP()
            try:
                import discovery
                return self.send(200, discovery.services_payload(ts_ip, force="nocache" in self.path))
            except Exception as e:      # discovery must never take the launcher down
                return self.send(500, {"error": "discovery failed: %s" % str(e)[:200]})
        if self.path == "/services_client.js":
            p = os.path.join(HERE, "services_client.js")
            if os.path.exists(p):
                with open(p, "rb") as f:
                    return self.send(200, f.read(), "text/javascript; charset=utf-8")
        if self.path.startswith("/fonts/"):
            # the UI's bundled variable font (SIL OFL 1.1, fonts/OFL.txt). Fixed whitelist:
            # no traversal, no arbitrary file reads off a URL.
            name = self.path[len("/fonts/"):].split("?")[0]
            p = os.path.join(HERE, "fonts", name)
            if os.path.exists(p) and name.endswith(".woff2"):
                with open(p, "rb") as f:
                    return self.send(200, f.read(), "font/woff2")
            return self.send(404, {"error": "no such font"})
        if self.path.split("?")[0] == "/api/sampling":
            import sampling_cfg
            return self.send(200, {"values": sampling_cfg.get()})
        if self.path.startswith("/api/journal"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            tgt = q.get("target", [None])[0]
            if tgt:
                engines, _ = _load_registry()
                eng = next((e for e in engines if e.id == tgt), None)
                return self.send(200, {"log": journal_since(eng.unit if eng else None, None)})
            return self.send(200, {"log": tail(100000)})
        if self.path == "/api/log":
            return self.send(200, {"log": tail(100000)})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/api/config":
            body = self._body()
            engines, cfg = _load_registry()
            if body.get("token"):
                cfg["token"] = body["token"]
            if body.get("bind"):
                cfg["bind"] = body["bind"]
            _save_registry(engines, cfg)
            return self.send(200, {"ok": True})
        if not self._authorized():
            return self.send(403, {"error": "missing or invalid bearer token"})
        try:
            body = self._body()
        except ValueError:
            return self.send(400, {"error": "bad json"})
        if self.path == "/api/switch":
            return self.send(*start_switch(body.get("target"), bool(body.get("force")),
                                           body.get("effort"), bool(body.get("preempt"))))
        if self.path == "/api/effort":
            e = body.get("effort")
            if e not in _EFFORT_IDS:
                return self.send(400, {"error": f"unknown effort {e}"})
            with _lock:
                if job["running"]:
                    return self.send(409, {"error": "a switch is running; choose the effort for it instead"})
            out = sh([SWITCH, "effort", e], timeout=30)
            return self.send(200, {"ok": True, "message": out})
        if self.path == "/api/hermes-sync":
            out = sh([SWITCH, "hermes-sync"], timeout=60)
            return self.send(200, {"ok": True, "message": out})
        if self.path == "/api/validate":
            eid = body.get("id")
            engines, _ = _load_registry()
            eng = next((e for e in engines if e.id == eid), None)
            if not eng:
                return self.send(404, {"error": f"unknown engine {eid}"})
            ok, detail = _validate_one(eng)
            return self.send(200 if ok else 503, {"id": eid, "ok": ok, "detail": detail})
        if self.path == "/api/engines":
            # register a new engine
            rec = body
            try:
                eng = registry._engine_from_dict(rec)
            except Exception as e:
                return self.send(400, {"error": f"invalid engine record: {e}"})
            engines, cfg = _load_registry()
            if any(e.id == eng.id for e in engines):
                return self.send(409, {"error": f"engine {eng.id} already exists"})
            if eng.default and any(e.default for e in engines):
                for e in engines:
                    e.default = False
            engines.append(eng)
            _save_registry(engines, cfg)
            return self.send(201, {"ok": True, "id": eng.id})
        if self.path == "/api/power":
            return self.send(*set_gpu_power(body.get("action"), body.get("watts")))
        if self.path == "/api/restart":
            # Restart the serving engine as itself. Default target = the active engine;
            # explicit target must BE the active one (a restart of a non-serving unit is
            # meaningless here and would leave the agent down for nothing).
            t = body.get("target")
            states = {tid: unit_state(u) for tid, u in UNITS.items()}
            active = next((tid for tid, st in states.items() if st in ("active", "activating")), None)
            if t is not None and t != active:
                return self.send(400, {"error": f"{t} is not the active engine" if active
                                       else "no engine is active; cannot restart"})
            if not active:
                return self.send(400, {"error": "no engine is active; nothing to restart"})
            return self.send(*start_restart(active))
        if self.path == "/api/ablate":
            # Refusal-projection toggle. If the target IS the active profile, the toggle
            # restarts the unit DIRECTLY (systemctl restart; bin/llm-switch short-circuits
            # on the same-target 'already serving' path and would never restart) and the
            # thread's rollback ladder restores a working model if the start fails.
            on = body.get("on")
            target = body.get("target") or (active and active) or next(iter(ABLATE_PROFILES), None)
            if not isinstance(on, bool):
                return self.send(400, {"error": "on must be true or false"})
            if target not in ABLATE_PROFILES:
                return self.send(400, {"error": f"no refusal projection for {target}"})
            # the whole flip (job check + config write + registration) is atomic
            with _lock:
                if job["running"]:
                    return self.send(409, {"error": "a switch is running; try again when it's done"})
                st = ablate_status(target)
                if on and not st.get("available"):
                    return self.send(409, {"error": "the engine or refusal vector is not in place; cannot enable"})
                prof = ABLATE_PROFILES[target]
                try:
                    with open(profile_cfg(prof)) as f:
                        previous_cfg = json.load(f)
                except Exception as e:
                    return self.send(500, {"error": f"cannot back up the {target} config: {e}"})
                code, res = set_ablate(on, target)
                if code != 200:
                    return self.send(code, res)
                active_now = sh(["systemctl", "--user", "is-active", prof["unit"]]) == "active"
                if active_now:
                    # bin/llm-switch short-circuits same-target; register before unlocking.
                    code, res = start_ablate_restart(target, previous_cfg)
                    return self.send(code, res)
            return self.send(200, {"ok": True, "on": on, "target": target,
                                   "note": f"config updated; applies on the next {target} start"})
        if self.path == "/api/sampling":
            import sampling_cfg
            with _lock:
                if job["running"]:
                    return self.send(409, {"error": "a switch is running; try again when it's done"})
            if body.get("probe"):
                return self.send(200, {"probe": sampling_cfg.probe_all()})
            if body.get("clear"):
                res = sampling_cfg.set_values({}, clear=True)
                return self.send(200 if res.get("ok") else 400, res)
            values = body.get("values")
            if not isinstance(values, dict) or not values:
                return self.send(400, {"error": "values must be a non-empty object"})
            res = sampling_cfg.set_values(values)
            return self.send(200 if res.get("ok") else 400, res)
        self.send(404, {"error": "not found"})

    def do_PATCH(self):
        if not self._authorized():
            return self.send(403, {"error": "missing or invalid bearer token"})
        m = re.match(r"^/api/engines/([a-z0-9_-]+)$", self.path)
        if not m:
            return self.send(404, {"error": "not found"})
        eid = m.group(1)
        body = self._body()
        engines, cfg = _load_registry()
        eng = next((e for e in engines if e.id == eid), None)
        if not eng:
            return self.send(404, {"error": f"unknown engine {eid}"})
        # merge allowed fields
        for k in ("label", "unit", "container", "api_name", "health_url"):
            if k in body:
                setattr(eng, k, body[k])
        for k in ("port", "boot_budget_s", "gpu_free_mib"):
            if k in body:
                setattr(eng, k, int(body[k]))
        if "hermes" in body and isinstance(body["hermes"], dict):
            for hk in ("reasoning_effort", "max_concurrent_children", "child_timeout_seconds", "stale_timeout_seconds"):
                if hk in body["hermes"]:
                    setattr(eng.hermes, hk, body["hermes"][hk])
        if "display" in body and isinstance(body["display"], dict):
            raw = _raw_by_id()
            rec = dict(raw.get(eid) or {})
            merged = dict(rec.get("display") or {})
            merged.update(body["display"])
            rec["display"] = merged
            raw[eid] = rec
            _save_registry(engines, cfg, raw_extras=raw)
            return self.send(200, {"ok": True, "id": eid})
        if "default" in body:
            if body["default"]:
                for e in engines:
                    e.default = False
            eng.default = bool(body["default"])
        _save_registry(engines, cfg)
        self.send(200, {"ok": True, "id": eid})

    def do_DELETE(self):
        if not self._authorized():
            return self.send(403, {"error": "missing or invalid bearer token"})
        m = re.match(r"^/api/engines/([a-z0-9_-]+)$", self.path)
        if not m:
            return self.send(404, {"error": "not found"})
        eid = m.group(1)
        engines, cfg = _load_registry()
        before = len(engines)
        engines = [e for e in engines if e.id != eid]
        if len(engines) == before:
            return self.send(404, {"error": f"unknown engine {eid}"})
        if not any(e.default for e in engines) and engines:
            engines[0].default = True
        raw = _raw_by_id()
        raw.pop(eid, None)
        _save_registry(engines, cfg, raw_extras=raw)
        self.send(200, {"ok": True, "id": eid})


def TS_IP():
    """The Tailscale address to advertise for self-hosted service links; LAUNCHER_TS_IP
    wins when set, else the first non-loopback bind, else empty."""
    env = os.environ.get("LAUNCHER_TS_IP")
    if env:
        return env
    for b in BIND:
        b = b.strip()
        if b and not b.startswith("127."):
            return b
    return ""


def _validate_one(eng):
    """Three-step gate: launch, probe health, one smoke completion. Returns (ok, detail)."""
    # launch (best-effort; a failure here means the unit won't come up)
    if eng.unit:
        sh(["systemctl", "--user", "start", eng.unit], timeout=30)
    # probe health
    try:
        _http_get_json(eng.health_url)
    except Exception as e:
        return False, f"health probe failed: {e}"
    # smoke completion
    try:
        body = json.dumps({"model": eng.api_name,
                           "messages": [{"role": "user", "content": "Reply with exactly: ready"}],
                           "max_tokens": 8, "temperature": 0}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{eng.port}/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            out = json.load(r)["choices"][0]["message"]["content"].strip()
        return True, f"smoke: {out}"
    except Exception as e:
        return False, f"smoke completion failed: {e}"


def main():
    # fail loudly at boot if the registry is missing or malformed (Foundation 2)
    if not os.path.exists(REGPATH):
        print(f"model-launcher: registry not found: {REGPATH} (run install.sh first)", flush=True)
        raise SystemExit(1)
    try:
        _load_registry(force=True)
    except Exception as e:
        print(f"model-launcher: registry invalid: {e}", flush=True)
        raise SystemExit(1)
    # on login/reboot, make Hermes match whatever is serving
    env = dict(os.environ, LAUNCHER_REGISTRY=REGPATH, LAUNCHER_HERMES_CFG=os.path.join(HERE, "hermes_cfg.py"))
    def _sync():
        try:
            subprocess.run([SWITCH, "hermes-sync"], timeout=60, env=env, capture_output=True)
        except Exception as e:
            print(f"hermes-sync at boot: {e}", flush=True)
    threading.Thread(target=_sync, daemon=True).start()
    servers = []
    for addr in BIND:
        try:
            s = ThreadingHTTPServer((addr.strip(), PORT), H)
        except OSError as e:
            print(f"cannot bind {addr}:{PORT}: {e}", flush=True); continue
        threading.Thread(target=s.serve_forever, daemon=True).start()
        servers.append(s); print(f"model-launcher on http://{addr.strip()}:{PORT}", flush=True)
    if not servers:
        print("model-launcher: no bind address succeeded", flush=True); raise SystemExit(1)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
