#!/usr/bin/env python3
"""Fixture tests for discovery.py. No network, no docker, no /proc: every input is a
string captured from this box, and every probe is a fake. Run: python3 tests/test_discovery.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import discovery as D  # noqa: E402

TS = "100.64.0.1"
SS = """State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process
LISTEN 0      4096   0.0.0.0:3000   0.0.0.0:*
LISTEN 0      4096      [::]:3000      [::]:*
LISTEN 0      4096   0.0.0.0:80     0.0.0.0:*
LISTEN 0      4096   100.64.0.1:9008  0.0.0.0:*
LISTEN 0      128    127.0.0.1:8766 0.0.0.0:*   users:(("memory-mcp",pid=1488,fd=5))
LISTEN 0      4096   0.0.0.0:22     0.0.0.0:*
LISTEN 0      4096   127.0.0.53:53  0.0.0.0:*
LISTEN 0      4096   0.0.0.0:8091   0.0.0.0:*
LISTEN 0      4096   0.0.0.0:5434   0.0.0.0:*
"""
DOCKER = """karakeep-web-1\tghcr.io/karakeep-app/karakeep:0.33.2\trunning\tUp 5 days (healthy)\t0.0.0.0:3000->3000/tcp, [::]:3000->3000/tcp
chat-server\tchat-server:latest\trunning\tUp 5 days (healthy)\t8448/tcp, 100.64.0.1:9008->9008/tcp
secret-backend\tsecret-backend:latest\trunning\tUp 5 days\t443/tcp, 0.0.0.0:80->8080/tcp
app-db\tpostgres:16\trunning\tUp 4 days (healthy)\t0.0.0.0:5434->5432/tcp
ov-m2-test\tpostgis/postgis:18-3.6\trunning\tUp 4 days\t
"""

def fake_cgroup(pid):
    return ("memory-mcp.service", "") if pid == 1488 else ("", "")

def fake_cmd(pid):
    return "/usr/bin/python3 -m mempalace_mcp" if pid == 1488 else ""

def fake_probe(host, port, timeout=2.0):
    return {3000: {"status": 200, "html": True, "title": "Karakeep"},
            80: {"status": 200, "html": True, "title": "Infisical"},
            9008: {"status": 200, "html": True, "title": "Synapse"},
            8091: {"status": 404, "html": False, "title": ""},
            8766: {"error": "timed out"},
            22: {"error": "SSH-2.0-OpenSSH_10.5"},
            53: {"error": "timed out"},
            5434: {"error": "Remote end closed connection without response"}}.get(port, {"error": "nope"})

FAILS = []
NCHECK = [0]
def check(name, got, want):
    NCHECK[0] += 1
    if got != want:
        FAILS.append("%s: got %r want %r" % (name, got, want))

def by_port(svcs):
    return {s["port"]: s for s in svcs}

svcs = D.build_services(SS, DOCKER, {}, TS, cgroup=fake_cgroup, read_cmd=fake_cmd, prober=fake_probe)
p = by_port(svcs)

# --- parsing
check("ss parse count", len(D.parse_ss(SS)), 9)
check("dedup by port (3000 has two ss lines)", len([s for s in svcs if s["port"] is not None]), 8)
check("docker published", len(D.parse_docker(DOCKER)[0]["published"]), 2)
check("docker inner port", D.parse_docker(DOCKER)[2]["internal"], [443])

# --- classification
check("karakeep is web", p[3000]["kind"], "web")
check("synapse is web", p[9008]["kind"], "web")
check("8091 api (404, no page)", p[8091]["kind"], "api")
check("mcp internal (loopback+plumbing)", p[8766]["kind"], "internal")
check("ssh non-http", p[22]["kind"], "non-http")
check("dns stub internal (loopback-only)", p[53]["kind"], "internal")
check("postgres non-http", p[5434]["kind"], "non-http")

# --- attribution
check("docker source wins", p[3000]["source"], "docker")
check("docker name", p[3000]["source_name"], "karakeep-web-1")
check("systemd unit attribution kept internal", "unit" not in p[8766] and "cmd" not in p[8766], True)
check("binds dedup across v4/v6", p[3000]["binds"], ["0.0.0.0", "[::]"])
check("tailscale bind kept", p[9008]["binds"], [TS])

# --- naming
check("alias beats title", p[3000]["label"], "Karakeep")
check("title used when no alias", p[9008]["label"], "Matrix Synapse")
check("no-port container listed", any(s["source_name"] == "ov-m2-test" and s["kind"] == "no-port" for s in svcs), True)

# --- junk title must never become a label
svcs2 = D.build_services(
    "LISTEN 0 4096 0.0.0.0:8000 0.0.0.0:*\n", "", {}, TS,
    cgroup=lambda pid: ("", ""), read_cmd=lambda pid: "",
    prober=lambda h, port, timeout=2.0: {"status": 200, "html": True, "title": "Directory listing for /"})
check("junk title rejected", svcs2[0]["label"] != "Directory listing for /", True)

# --- overrides
ov = {"hide": {"22": "not a ui"}, "labels": {"9008": "My Synapse"}, "notes": {"3000": "bookmarks"},
      "extra": [{"name": "GeoLibre", "url": "https://web.geolibre.app", "kind": "web", "port": 443,
                 "binds": ["*"], "tls": True, "path": "/"}]}
svcs3 = D.build_services(SS, DOCKER, ov, TS, cgroup=fake_cgroup, read_cmd=fake_cmd, prober=fake_probe)
p3 = by_port(svcs3)
check("hide removes port 22", 22 in p3, False)
check("label override", p3[9008]["label"], "My Synapse")
check("note attached", p3[3000].get("note"), "bookmarks")
check("extra pinned", any(s["label"] == "GeoLibre" and s.get("tls") for s in svcs3), True)
# the README documents extra.url; discovery must actually pass it through
ov_url = {"extra": [{"name": "GeoLibre", "url": "https://web.geolibre.app", "tls": True}]}
svcs4 = D.build_services("", "", ov_url, TS, cgroup=lambda p: ("", ""), read_cmd=lambda p: "",
                         prober=lambda h, port, timeout=2.0: {"error": "not probed"})
gl = [s for s in svcs4 if s["label"] == "GeoLibre"]
check("extra.url survives to the payload", gl and gl[0].get("url"), "https://web.geolibre.app")
check("extra with no port still clickable", gl and gl[0]["binds"], ["*"])
check("extra carries no unit key", gl and "unit" not in gl[0], True)

# --- bad overrides never crash
for bad in [None, [], {"hide": "nope"}, {"labels": None}]:
    try:
        D.build_services(SS, DOCKER, bad if isinstance(bad, dict) else {}, TS,
                         cgroup=fake_cgroup, read_cmd=fake_cmd, prober=fake_probe)
    except Exception as e:
        FAILS.append("overrides %r raised %s" % (bad, e))

# --- classify directly
check("classify non-http", D.classify(False, False, "x", {}), "non-http")
check("classify internal by name", D.classify(True, False, "qmd-mcp", {"html": True}), "internal")
check("classify web", D.classify(True, False, "karakeep", {"html": True}), "web")

# --- probe_host: ss prints IPv6 WITH brackets; double-wrapping makes an invalid URL,
#     and probing a v6-only service on 127.0.0.1 reports a false "connection refused"
check("probe_host strips brackets", D.probe_host(["[::1]"]), "::1")
check("probe_host keeps v6 loopback as-is", D.probe_host(["::1"]), "::1")
check("probe_host prefers a real bind", D.probe_host(["[::1]", TS]), TS)
check("probe_host wildcard falls back", D.probe_host(["0.0.0.0", "[::]"]), "127.0.0.1")

# --- a probe that needs brackets must be handed a bracket-free host
seen = {}
D.build_services("LISTEN 0 511 [::1]:8181 [::]:*\n", "", {}, TS, cgroup=lambda p: ("", ""),
                 read_cmd=lambda p: "",
                 prober=lambda h, port, timeout=2.0: seen.update(host=h) or {"status": 404, "html": False, "title": "", "body": ""})
check("v6 service probed on ::1 not 127.0.0.1", seen.get("host"), "::1")

# --- root-owned service named by response fingerprint
svcs_fp = D.build_services("LISTEN 0 4096 100.64.0.1:48563 0.0.0.0:*\n", "", {}, TS,
                           cgroup=lambda p: ("", ""), read_cmd=lambda p: "",
                           prober=lambda h, port, timeout=2.0: {"status": 200, "html": True, "title": "",
                                                                "body": "<h1>hi</h1>This is my Tailscale device."})
check("fingerprint names root-owned service", svcs_fp[0]["label"], "Tailscale (local device page)")

# --- payload must never carry command lines or unit names (adversarial review, HIGH)
forbidden = {"cmd", "unit", "tailscale_ip", "loop_only", "_pr", "_probe_host"}
leaked = {k for s in svcs for k in s if k in forbidden}
check("payload leaks no internal fields", leaked, set())
check("no row carries a command line", any("cmd" in s for s in svcs), False)

# --- a 30x at / is a web app, not an api, even though we refuse to follow it
check("redirect classified web", D.classify(True, False, "app", {"status": 302, "redirect": True}), "web")
check("404 still api", D.classify(True, False, "gw", {"status": 404}), "api")

# --- sort order puts browsable first
kinds = [s["kind"] for s in svcs]
check("web before internal", kinds.index("web") < kinds.index("internal"), True)

if __name__ == "__main__":
    if FAILS:
        print("FAIL %d" % len(FAILS))
        for f in FAILS:
            print("  - " + f)
        sys.exit(1)
    print("PASS discovery: %d checks" % NCHECK[0])


def test_discovery_fixture_checks():
    """pytest entry point: the fixture checks above already ran at import."""
    assert not FAILS, FAILS