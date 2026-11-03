#!/usr/bin/env python3
"""discovery.py: enumerate the self-hosted services listening on this box.

Stdlib only, because that is the launcher's constraint. Three sources are joined by port:

  ss -tlnp          every listening TCP socket, plus the owning pid
  docker ps         published container ports, image, health
  /proc/<pid>/...   the systemd unit or container that owns a socket, and its command line

Classification is deliberately conservative about what counts as clickable:

  web       answered HTTP with HTML or a page title
  api       answered HTTP, but it is not a page
  internal  loopback-only, or a known helper (mcp, daemon, metrics)
  no-port   a container with no published port, so it has no URL to open
  non-http  reachable off-box but not a web service (sshd, Postgres, LLMNR)

Nothing here starts, stops or restarts anything. Read-only observation.
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
OVERRIDES_PATH = os.path.join(HERE, "services.json")

TTL = 20.0            # how old the service list may get before a background refresh
TITLE_TTL = 300.0     # how long a fetched page title is trusted
PROBE_TIMEOUT = 2.0   # per-service HTTP timeout

WILDCARD = {"*", "0.0.0.0", "::", "[::]"}
LOOPBACK = {"::1", "[::1]", "localhost"}

# Names that are plumbing rather than something you would want to click. Deliberately
# narrow: matching on "watch" used to hide the traffic directory server, which is a real
# (if crude) web service on 0.0.0.0.
PLUMBING = re.compile(r"(mcp|daemon|metrics|exporter)", re.I)

# Root-owned services (tailscaled) cannot be attributed via /proc, so they are recognised
# by what they answer with instead.
FINGERPRINTS = [(re.compile(r"This is my Tailscale device", re.I), "Tailscale (local device page)")]

# Human names for things whose container or unit name is ugly and whose page has no title.
ALIASES = {
    "karakeep-web-1": "Karakeep", "karakeep-web": "Karakeep",
    "secret-backend": "Infisical", "rsshub": "RSSHub",
    "chat-server": "Matrix Synapse", "matrix-auth-service": "Matrix auth service",
    "flashnext-hq": "Model server (8091)", "vllm-llm": "Model server (8091)",
    "hermes-webui": "Hermes WebUI", "hermes-gateway": "Hermes gateway",
    "hermes-dashboard": "Hermes dashboard", "llm-launcher": "LLM Launcher",
    "deep-think-mcp": "Deep Think MCP", "memory-mcp": "MemPalace MCP",
    "qmd-mcp": "QMD MCP", "app-db": "Falcon Postgres",
    "traffic-map": "Traffic map", "traffic-watch-server": "Traffic watch",
    "ov_serve": "Oversight dev server", "opencli": "OpenCLI daemon", "sshd": "SSH",
}

# Titles that describe nothing and must never become a label.
JUNK_TITLES = re.compile(r"^(directory listing|index of|error|untitled)\b", re.I)

RANK = {"web": 0, "api": 1, "internal": 2, "no-port": 3, "non-http": 4}


def is_wild(a):
    return a in WILDCARD


def is_loop(a):
    return a.startswith("127.") or a in LOOPBACK


def sh(args, timeout=6):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


# ---------------------------------------------------------------- source parsing

def parse_ss(text):
    """`ss -tlnp` output to [{addr, port, pid, proc}]. Addresses are kept as printed."""
    out = []
    for line in text.splitlines():
        p = line.split()
        if len(p) < 4 or p[0] != "LISTEN":
            continue
        m = re.match(r"^(.*?)(?:%[^:]*)?:(\d+)$", p[3])
        if not m:
            continue
        pid = re.search(r"pid=(\d+)", line)
        proc = re.search(r'users:\(\("([^"]+)"', line)
        out.append({"addr": m.group(1) or "*", "port": int(m.group(2)),
                    "pid": int(pid.group(1)) if pid else None,
                    "proc": proc.group(1) if proc else ""})
    return out


_PORT_MAP = re.compile(r"^(?:(\[[0-9a-fA-F:.]*\]|[\d.]+):)?(\d+)->(\d+)/(tcp|udp)$")
_INNER = re.compile(r"^(\d+)(?:-\d+)?/(tcp|udp)$")


def parse_docker(text):
    """`docker ps --format '{{.Names}}\\t{{.Image}}\\t{{.State}}\\t{{.Status}}\\t{{.Ports}}'`."""
    conts = []
    for line in text.splitlines():
        if not line.strip():
            continue
        f = (line.split("\t") + [""] * 5)[:5]
        name, image, state, status, ports = f
        pub, inner = [], []
        for e in [x.strip() for x in ports.split(",") if x.strip()]:
            m = _PORT_MAP.match(e)
            if m:
                pub.append({"host_ip": m.group(1) or "*", "host_port": int(m.group(2)),
                            "container_port": int(m.group(3)), "proto": m.group(4)})
            else:
                m2 = _INNER.match(e)
                if m2:
                    inner.append(int(m2.group(1)))
        hm = re.search(r"\(([^)]*healthy[^)]*)\)", status)
        conts.append({"name": name, "image": image, "state": state,
                      "health": hm.group(1) if hm else "",
                      "published": pub, "internal": inner})
    return conts


def cgroup_of(pid):
    """(systemd unit, container id) for a pid. The last .service wins, because a user
    process sits under user@1000.service and its own unit comes after it."""
    try:
        txt = open("/proc/%d/cgroup" % pid).read()
    except OSError:
        return "", ""
    ms = [u for u in re.findall(r"/([a-zA-Z0-9_.@:-]+)\.service", txt) if u != "user@1000"]
    dm = re.search(r"/docker[/-]([0-9a-f]{12,})", txt)
    return ((ms[-1] + ".service") if ms else "", (dm.group(1)[:12] if dm else ""))


def cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Discovery asks one port one question. Following a 30x would send the probe to
    whatever that service points at, which is not the socket we are characterising."""
    def redirect_request(self, *a, **k):
        return None


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)


def probe(host, port, timeout=PROBE_TIMEOUT):
    """GET / and report what a browser would find. An HTTP error status still proves
    the socket speaks HTTP, which is what classification needs."""
    target = "[%s]" % host if ":" in host else host      # IPv6 needs brackets in a URL
    try:
        req = urllib.request.Request("http://%s:%d/" % (target, port),
                                     headers={"User-Agent": "llm-launcher/1.0 (service discovery)"})
        with _NO_REDIRECT.open(req, timeout=timeout) as r:
            body = r.read(8192).decode("utf-8", "replace")
            ct = (r.headers.get("Content-Type") or "").lower()
            t = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
            title = re.sub(r"\s+", " ", t.group(1)).strip()[:80] if t else ""
            return {"status": r.status,
                    "html": "text/html" in ct or "<html" in body[:2000].lower(),
                    "title": title, "body": body[:1200]}
    except Exception as e:
        m = re.search(r"HTTP Error (\d{3})", str(e))
        if m:
            code = int(m.group(1))
            # A redirect at / is a web-app signature (login page, SPA shell). We do not
            # follow it, but we record what it was so classification stays honest.
            return {"status": code, "html": False, "title": "", "body": "",
                    "redirect": 300 <= code < 400}
        return {"error": str(e)[:80]}


# ---------------------------------------------------------------- composition

def load_overrides(path=OVERRIDES_PATH):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def label_for(source_name, title, overrides_label):
    if overrides_label:
        return overrides_label
    a = ALIASES.get((source_name or "").lower())
    if a:
        return a
    if title and not JUNK_TITLES.match(title):
        return title
    return source_name or "unknown"


def probe_host(binds):
    """Which address to probe. ss prints IPv6 with brackets, and probe() re-adds them,
    so strip first or a v6 bind becomes [[::1]] and urllib rejects it as an invalid URL.
    A loopback-only bind must be probed as itself: an IPv6-only service refuses 127.0.0.1."""
    for b in binds:
        if not is_loop(b) and not is_wild(b):
            return b.strip("[]")
    for b in binds:
        if is_loop(b):
            return b.strip("[]")
    return "127.0.0.1"


def classify(spoke_http, loop_only, source_name, pr):
    """Local plumbing stays internal even when it never answers HTTP: a loopback MCP that
    ignores GET / is still plumbing, and 'non-http' would imply we know what it speaks.
    'non-http' is reserved for things that are neither local nor HTTP, like sshd."""
    if loop_only or PLUMBING.search(source_name or ""):
        return "internal"
    if not spoke_http:
        return "non-http"
    if pr.get("html") or pr.get("title") or pr.get("redirect"):
        return "web"
    return "api"


def build_services(ss_text, docker_text, overrides, tailscale_ip,
                   *, cgroup=cgroup_of, read_cmd=cmdline, prober=probe):
    """Pure over its inputs, so the tests can feed fixtures instead of this machine."""
    socks = parse_ss(ss_text)
    conts = parse_docker(docker_text)

    by_port = {}
    for c in conts:
        for p in c["published"]:
            by_port.setdefault(p["host_port"], []).append((c, p))

    groups = {}
    for s in socks:
        g = groups.setdefault(s["port"], {"binds": set(), "pids": set(), "procs": set()})
        g["binds"].add(s["addr"])
        if s["pid"]:
            g["pids"].add(s["pid"])
        if s["proc"]:
            g["procs"].add(s["proc"])

    hide = {str(k) for k in overrides.get("hide", {})}
    labels = overrides.get("labels", {}) or {}
    notes = overrides.get("notes", {}) or {}
    paths = overrides.get("paths", {}) or {}

    todo = []
    rows = []
    for port, g in groups.items():
        hits = by_port.get(port, [])
        unit = cmd = ""
        for pid in sorted(g["pids"]):
            u, _ = cgroup(pid)
            unit = unit or u
            cmd = cmd or read_cmd(pid)
        if hits:
            c = hits[0][0]
            source, source_name = "docker", c["name"]
            image, health = c["image"], c.get("health", "")
        elif unit:
            source, source_name = "systemd", unit[:-len(".service")]
            image, health = "", ""
        else:
            source = "process"
            source_name = (sorted(g["procs"])[0] if g["procs"] else "unknown")
            image, health = "", ""

        binds = sorted(g["binds"])
        loop_only = bool(binds) and all(is_loop(b) for b in binds)
        rows.append({"port": port, "binds": binds, "source": source, "source_name": source_name,
                     "unit": unit, "image": image, "health": health, "loop_only": loop_only,
                     "cmd": cmd, "tailscale_ip": tailscale_ip, "_probe_host": probe_host(binds)})
        todo.append(len(rows) - 1)

    if prober and todo:
        with ThreadPoolExecutor(max_workers=min(16, len(todo))) as ex:
            results = list(ex.map(lambda i: prober(rows[i]["_probe_host"], rows[i]["port"]), todo))
        for i, pr in zip(todo, results):
            rows[i]["_pr"] = pr

    out = []
    for r in rows:
        pr = r.pop("_pr", {}) or {}
        r.pop("_probe_host", None)
        spoke = "status" in pr
        kind = classify(spoke, r["loop_only"], r["source_name"], pr)
        port = r["port"]
        r["kind"] = kind
        r["title"] = pr.get("title", "")
        r["status"] = ("HTTP %s" % pr["status"]) if spoke else (pr.get("error") or "no response")
        # A root-owned socket (tailscaled) has no readable /proc, so name it by what it
        # answered with rather than leaving "unknown" in the list.
        fp = next((name for rx, name in FINGERPRINTS if rx.search(pr.get("body") or "")), None)
        if fp and r["source"] == "process":
            r["source_name"] = fp
        r["label"] = label_for(r["source_name"], r["title"], labels.get(str(port)))
        # A landing path for services whose / is a directory listing or a bare API root.
        p = paths.get(str(port))
        if p:
            r["path"] = p
        if notes.get(str(port)):
            r["note"] = notes[str(port)]
        r.pop("loop_only")
        # cmd and unit stay internal. A command line is shipped to every device that can
        # reach this page and the UI never renders one, and argv routinely carries secrets
        # (one process on this box runs with --secrets <path>). Not worth the exposure.
        r.pop("cmd")
        r.pop("unit")
        r.pop("tailscale_ip")
        if str(port) in hide:
            continue
        out.append(r)

    # containers with no published port: real services, but nothing to open. This includes
    # containers that expose ports only to other containers (karakeep-meilisearch) and ones
    # that expose nothing at all (the PostGIS test boxes); both mean "no URL".
    published_names = {c["name"] for c in conts for p in c["published"]}
    for c in conts:
        if c["name"] in published_names or str(c["name"]) in hide:
            continue
        out.append({"port": None, "binds": [], "source": "docker", "source_name": c["name"],
                    "image": c["image"], "health": c.get("health", ""),
                    "kind": "no-port", "title": "", "status": "no published port",
                    "label": label_for(c["name"], "", labels.get(c["name"]))})

    for e in overrides.get("extra", []) or []:
        # An extra may pin an off-box URL (web.geolibre.app) that has no port on this
        # machine at all. Those get binds ["*"] so they are always offered as clickable.
        row = {"port": e.get("port"), "binds": e.get("binds", ["*"]), "source": "manual",
               "source_name": e.get("name", "manual"), "image": "",
               "health": "", "kind": e.get("kind", "web"), "title": "",
               "status": "pinned", "label": e.get("name", "manual"),
               "note": e.get("note", ""),
               "path": e.get("path", "/"), "tls": e.get("tls", False)}
        if e.get("url"):
            row["url"] = e["url"]
        out.append(row)

    out.sort(key=lambda s: (RANK.get(s["kind"], 9), (s["label"] or "").lower(), s["port"] or 0))
    return out


# ---------------------------------------------------------------- cache

def url_for(svc, current_host, tailscale_ip):
    """Python twin of services_client.js url(): the desktop app composes links the same
    way the web UI does, so both surfaces always open the same working URL."""
    if svc.get("url"):
        return svc["url"]
    port = svc.get("port")
    if port is None:
        return None
    binds = [b.strip("[]").lower() for b in svc.get("binds", [])]
    if not binds:
        return None

    def loop(a):
        return a in ("::1", "localhost") or a.startswith("127.")

    h = (current_host or "").lower().strip("[]")
    if any(b in ("*", "0.0.0.0", "::") for b in binds):
        tgt = h
    elif h in binds:
        tgt = h
    elif loop(h) and any(loop(b) for b in binds):
        tgt = h
    elif tailscale_ip and tailscale_ip.lower() in binds:
        tgt = tailscale_ip.lower()
    else:
        # concrete-address fallback: the service listens on a literal address of this
        # box (e.g. the Tailscale IPv6 ULA) that no hostname rule matched
        lit = next((b for b in binds if b not in ("*", "0.0.0.0", "::") and not loop(b)), None)
        if not lit:
            return None
        tgt = "[%s]" % lit if ":" in lit else lit
    tgt = "[%s]" % tgt if ":" in tgt and not tgt.startswith("[") else tgt
    path = svc.get("path", "/")
    proto = "https" if svc.get("tls") else "http"
    return "%s://%s:%d%s" % (proto, tgt, port, path if path.startswith("/") else "/" + path)


_lock = threading.Lock()
_cache = {"t": 0.0, "data": None, "error": None}
_refreshing = [False]


def _compute(tailscale_ip):
    ss_text = sh(["ss", "-tlnp"])
    docker_text = sh(["docker", "ps", "--format",
                      "{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Status}}\t{{.Ports}}"])
    return build_services(ss_text, docker_text, load_overrides(), tailscale_ip)


def _refresh(tailscale_ip):
    try:
        data = _compute(tailscale_ip)
        with _lock:
            _cache.update(t=time.time(), data=data, error=None)
    except Exception as e:
        with _lock:
            _cache["error"] = str(e)[:200]
    finally:
        with _lock:
            _refreshing[0] = False


def services_payload(tailscale_ip, force=False):
    """Stale-while-revalidate: always answer immediately from cache, refresh in the
    background once it is stale, and only block on the very first call. force=True
    (the Refresh button) skips the TTL and re-scans now."""
    with _lock:
        data, age, err = _cache["data"], time.time() - _cache["t"], _cache["error"]
        first = data is None
        if first:
            _cache["t"] = time.time()
        spin = (force or (not first and age > TTL)) and not _refreshing[0]
        if spin:
            _refreshing[0] = True
    if force and not first:
        _refresh(tailscale_ip)          # an explicit Refresh should show new results now
        with _lock:
            data, err = _cache["data"], _cache["error"]
    elif first:
        _refresh(tailscale_ip)
        with _lock:
            data, err = _cache["data"], _cache["error"]
    elif spin:
        threading.Thread(target=_refresh, args=(tailscale_ip,), daemon=True).start()

    counts = {}
    for s in (data or []):
        counts[s["kind"]] = counts.get(s["kind"], 0) + 1
    with _lock:
        age = time.time() - _cache["t"]        # recomputed: a refresh just reset it
    return {"time": time.time(), "tailscale_ip": tailscale_ip, "services": data or [],
            "counts": counts, "age_s": round(age, 1), "error": err}


if __name__ == "__main__":
    print(json.dumps(services_payload("127.0.0.1"), indent=1))