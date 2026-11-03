#!/usr/bin/env python3
"""LLM Launcher desktop app (PyQt6): window + tray icon. Talks to the llm-launcher service
(http://127.0.0.1:8799), which drives ~/.local/bin/llm-switch. Close the window to keep it in the tray."""
import faulthandler, json, os, subprocess, sys, time, urllib.request, webbrowser
from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QMainWindow, QMenu,
                             QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSystemTrayIcon,
                             QVBoxLayout, QWidget)

import discovery   # url_for(): same link rule the web UI uses (services_client.js twin)

API = "http://127.0.0.1:%d" % int(os.environ.get("LAUNCHER_PORT", "8799"))
WEB = API + "/"
EXPECT = {"27b": 200, "27b-orca": 900, "fn-hq": 160, "fn-exl3": 90, "fn-vllm": 470, "glm-bucko": 1200, "glm-maya": 1500,
           "glm-maya-upstream": 3600, "deepseek-v41-maya": 3600}
STAGED = {"27b-orca", "glm-maya-upstream", "deepseek-v41-maya"}

def switch_time(tid):
    return (f"up to {fmt(EXPECT[tid])} (startup limit, not a measured time)" if tid in STAGED
            else f"about {fmt(EXPECT[tid])}")
EFFORTS = [("off", "Off"), ("low", "Low"), ("medium", "Medium"), ("xhigh", "XHigh")]


def fmt(sec):
    sec = max(0, int(sec)); return f"{sec // 60}:{sec % 60:02d}"
COLORS = {"27b": "#1f8a4c", "27b-orca": "#25835e", "fn-hq": "#7a4fd6", "fn-exl3": "#7a4fd6", "fn-vllm": "#7a4fd6",
          "glm-bucko": "#0f8a8a", "glm-maya": "#0f8a8a", "glm-maya-upstream": "#16837f",
          "deepseek-v41-maya": "#4e72bd",
          "switching": "#d98a00", "down": "#c23a2b"}


def get(path):
    with urllib.request.urlopen(API + path, timeout=6) as r:
        return json.load(r)


def post(path, body):
    req = urllib.request.Request(API + path, json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "X-Launcher": "1"})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


_icon_cache = {}

def dot_icon(color):
    if color in _icon_cache:  # rebuilt up to 6x per 2s poll before; QPixmap churn is the
        return _icon_cache[color]  # classic PyQt6 tray-crash trigger, so build once per color
    pm = QPixmap(64, 64); pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm); p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#2b2b30")); p.setPen(Qt.PenStyle.NoPen); p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setBrush(QColor(color)); p.drawEllipse(18, 18, 28, 28); p.end()
    _icon_cache[color] = QIcon(pm)
    return _icon_cache[color]


class Poller(QThread):
    got = pyqtSignal(object)

    def run(self):
        while not self.isInterruptionRequested():  # lets quit() stop the thread in <1s
            try:
                self.got.emit(get("/api/status"))
            except Exception as e:
                self.got.emit({"error": str(e)})
            time.sleep(2)


class SvcPoller(QThread):
    """Services change slower than model status; own 10s loop so neither blocks the other."""
    got = pyqtSignal(object)

    def run(self):
        while not self.isInterruptionRequested():
            try:
                self.got.emit(get("/api/services"))
            except Exception as e:
                self.got.emit({"error": str(e)})
            time.sleep(10)


class Card(QFrame):
    def __init__(self, t, on_switch):
        super().__init__()
        self.t = t
        self.setObjectName("card")
        lay = QVBoxLayout(self); lay.setContentsMargins(18, 16, 18, 16); lay.setSpacing(6)
        top = QHBoxLayout()
        name = QLabel(t["name"]); f = name.font(); f.setPointSize(f.pointSize() + 3); f.setBold(True); name.setFont(f)
        self.badge = QLabel(""); self.badge.setObjectName("badge")
        top.addWidget(name); top.addStretch(); top.addWidget(self.badge)
        mdl = QLabel(t.get("model", "")); mdl.setFont(QFont("monospace", 9, QFont.Weight.Bold)); mdl.setWordWrap(True)
        mdl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        ext = QLabel(t.get("extra", "")); ext.setObjectName("muted"); ext.setFont(QFont("monospace", 8)); ext.setWordWrap(True)
        eng = QLabel(t["engine"]); eng.setObjectName("muted"); eng.setFont(QFont("monospace", 9))
        blurb = QLabel(t["blurb"]); blurb.setWordWrap(True)
        facts = QLabel("   ·   ".join(t["facts"])); facts.setObjectName("muted"); facts.setWordWrap(True)
        self.btn = QPushButton(f"Switch to {t['name']}"); self.btn.setMinimumHeight(38)
        self.btn.clicked.connect(lambda: on_switch(t))
        for w in (mdl, ext, eng, blurb, facts):
            lay.addWidget(w)
        lay.insertLayout(0, top); lay.addStretch()
        self.effLbl = QLabel(""); self.effLbl.setObjectName("muted"); lay.addWidget(self.effLbl)
        er = QHBoxLayout(); er.setSpacing(4); self.effGroup = QButtonGroup(self); self.effBtns = {}
        for eid, lbl in EFFORTS:
            b = QPushButton(lbl); b.setCheckable(True); b.setObjectName("seg"); self.effGroup.addButton(b); self.effBtns[eid] = b; er.addWidget(b)
            b.clicked.connect(lambda _, x=eid: self.on_effort(x))
        lay.addLayout(er); lay.addWidget(self.btn)
        self.picked = None; self.on_effort_now = None; self.serving = False

    def on_effort(self, eid):
        if self.serving and self.on_effort_now:
            self.on_effort_now(eid)
        else:
            self.picked = eid

    def effort(self, s):
        if self.picked:
            return self.picked
        if s["job"]["running"] and s["job"]["target"] == self.t["id"] and s["job"].get("effort"):
            return s["job"]["effort"]
        if s["active"] == self.t["id"] and s.get("effort_now") in dict(EFFORTS):
            return s["effort_now"]
        return self.t.get("default_effort", "medium")

    # "high"/"max" are xhigh aliases (same mapping llm-switch effort_value() applies); a value
    # outside the four buttons used to abort the whole GUI with KeyError: 'high' on the first
    # status poll (the Nov 2 09:54 crash), so normalize before any button lookup.
    def normalize_effort(self, eid):
        return {"high": "xhigh", "max": "xhigh", "minimal": "low", "none": "off"}.get(eid, eid)

    def update_state(self, s):
        j = s["job"]; running = j["running"]
        loading_this = running and j["target"] == self.t["id"]
        active = loading_this if running else s["active"] == self.t["id"]
        self.serving = (not running) and s["active"] == self.t["id"] and s["up"]
        booting = (not running) and s["active"] == self.t["id"] and not s["up"]
        cur = self.normalize_effort(self.effort(s))
        self.effBtns[cur].setChecked(True)
        for b in self.effBtns.values():
            b.setEnabled(not (loading_this or booting))
        self.effLbl.setText("Hermes thinking effort · " + ("applies now" if self.serving else "after switching"))
        self.setProperty("active", active); self.style().unpolish(self); self.style().polish(self)
        self.badge.setText("Serving" if self.serving else ("Loading…" if (loading_this or booting) else ""))
        if self.serving:
            self.btn.setText("✓ Active"); self.btn.setEnabled(False); self.btn.setObjectName("")
        elif loading_this or booting:
            self.btn.setText("Loading…"); self.btn.setEnabled(False); self.btn.setObjectName("")
        elif running:
            self.btn.setText(f"Switch to {self.t['name']} instead"); self.btn.setEnabled(True); self.btn.setObjectName("danger")
        else:
            self.btn.setText(f"Switch to {self.t['name']}"); self.btn.setEnabled(True); self.btn.setObjectName("")
        self.btn.style().unpolish(self.btn); self.btn.style().polish(self.btn)


class ServicePanel(QFrame):
    """Self-hosted services list, same data and same link rule as the web UI panel.
    Rows are rebuilt only when the payload changes, so a 10s poll never flickers."""
    def __init__(self):
        super().__init__()
        self.setObjectName("panel")
        v = QVBoxLayout(self); v.setContentsMargins(14, 12, 14, 12); v.setSpacing(6)
        head = QHBoxLayout()
        t = QLabel("Self-hosted services"); t.setObjectName("panelHead")
        self.count = QLabel(""); self.count.setObjectName("muted")
        self.showInt = QCheckBox("show internal"); self.showInt.setObjectName("muted")
        self.showInt.toggled.connect(self._rebuild)
        head.addWidget(t); head.addWidget(self.count); head.addStretch(); head.addWidget(self.showInt)
        v.addLayout(head)
        self.box = QWidget(); self.rows = QVBoxLayout(self.box); self.rows.setContentsMargins(0, 0, 0, 0); self.rows.setSpacing(2)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.box); scroll.setMaximumHeight(230)
        v.addWidget(scroll)
        self.empty = QLabel("discovering…"); self.empty.setObjectName("muted"); self.rows.addWidget(self.empty)
        self.sig = None; self.data = None

    def update_data(self, d):
        sig = json.dumps([d.get("tailscale_ip"),
                          [(s["label"], s["port"], s["kind"], s.get("status")) for s in d.get("services", [])]])
        self.data = d
        if sig != self.sig:
            self.sig = sig
            self._rebuild()

    def _rebuild(self):
        while self.rows.count():
            w = self.rows.takeAt(0).widget()
            if w:
                w.deleteLater()
        d = self.data or {}
        svcs = d.get("services", [])
        ts = d.get("tailscale_ip", "")
        shown = [s for s in svcs if self.showInt.isChecked() or s["kind"] in ("web", "api")]
        openable = 0
        for s in shown:
            u = discovery.url_for(s, "localhost", ts)
            row = QWidget(); h = QHBoxLayout(row); h.setContentsMargins(4, 3, 4, 3); h.setSpacing(8)
            name = QLabel(s["label"]); name.setMinimumWidth(150)
            port = QLabel(f":{s['port']}" if s["port"] else "—"); port.setObjectName("mono")
            src = QLabel({"docker": "docker", "systemd": "systemd", "manual": "pinned"}.get(s["source"], "proc"))
            src.setObjectName("muted")
            h.addWidget(name); h.addWidget(port); h.addWidget(src)
            if u:
                openable += 1
                b = QPushButton("Open"); b.setObjectName("open"); b.clicked.connect(lambda _, x=u: webbrowser.open(x))
                h.addStretch(); h.addWidget(b)
            else:
                h.addStretch()
                lbl = QLabel("local only"); lbl.setObjectName("muted"); h.addWidget(lbl)
            self.rows.addWidget(row)
        self.count.setText(f" {openable} openable · {len(svcs)} found")
        if not shown:
            self.rows.addWidget(QLabel("nothing found"))
            w = self.rows.itemAt(0).widget()
            if w:
                w.setObjectName("muted")


class Main(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LLM Launcher"); self.resize(860, 560)
        self.s = None; self.cards = {}; self.last_job_end = None; self.quitting = False
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        root = QWidget(); scroll.setWidget(root); self.setCentralWidget(scroll)
        v = QVBoxLayout(root); v.setContentsMargins(12, 18, 12, 18); v.setSpacing(12)
        head = QHBoxLayout()
        title = QLabel("LLM Launcher"); f = title.font(); f.setPointSize(f.pointSize() + 6); f.setBold(True); title.setFont(f)
        self.health = QLabel("checking…"); self.health.setObjectName("muted")
        web = QPushButton("Open web UI"); web.setObjectName("ghost"); web.clicked.connect(lambda: webbrowser.open(WEB))
        head.addWidget(title); head.addStretch(); head.addWidget(self.health); head.addSpacing(10); head.addWidget(web)
        v.addLayout(head)
        sub = QLabel("Port 8091 · model local-model · Hermes follows automatically"); sub.setObjectName("muted"); v.addWidget(sub)
        self.grid = QGridLayout(); self.grid.setSpacing(8); v.addLayout(self.grid)
        self.more = QGridLayout(); self.more.setSpacing(8)
        self.moreBtn = QPushButton("More models (including staged GLM and DeepSeek) ▸"); self.moreBtn.setObjectName("link"); self.moreBtn.setCheckable(True)
        self.moreBox = QWidget(); self.moreBox.setLayout(self.more); self.moreBox.hide()
        self.moreBtn.toggled.connect(lambda on: (self.moreBox.setVisible(on), self.moreBtn.setText("More models (including staged GLM and DeepSeek) " + ("▾" if on else "▸"))))
        self.job = QFrame(); self.job.setObjectName("panel"); jl = QVBoxLayout(self.job)
        self.jobTitle = QLabel(""); self.jobTitle.setStyleSheet("font-weight:600; font-size: 15px")
        self.timer = QLabel("0:00"); self.timer.setFont(QFont("monospace", 18, QFont.Weight.Bold))
        self.steps = QLabel(""); self.steps.setTextFormat(Qt.TextFormat.RichText)
        self.bar = QProgressBar(); self.bar.setTextVisible(False); self.bar.setMaximumHeight(8)
        self.jobMsg = QLabel(""); self.jobMsg.setWordWrap(True)
        self.force = QPushButton("Switch anyway"); self.force.setObjectName("danger"); self.force.hide()
        self.force.clicked.connect(lambda: self.go(self.s["job"]["target"], True, self.cards[self.s["job"]["target"]].effort(self.s)))
        self.log = QPlainTextEdit(); self.log.setReadOnly(True); self.log.setFont(QFont("monospace", 9)); self.log.setMinimumHeight(150)
        mh = QHBoxLayout(); mh.addWidget(self.jobMsg, 1); mh.addWidget(self.force)
        th = QHBoxLayout(); th.addWidget(self.jobTitle); th.addStretch(); th.addWidget(self.timer)
        jl.addLayout(th); jl.addWidget(self.bar); jl.addLayout(mh); jl.addWidget(self.steps); jl.addWidget(self.log)
        self.log.setMaximumHeight(140)
        self.clock = QTimer(self); self.clock.timeout.connect(self.tick); self.clock.start(1000)
        self.job.hide(); v.addWidget(self.job)
        self.sys = QLabel(""); self.sys.setObjectName("panelText"); self.sys.setWordWrap(True)
        self.herm = QLabel(""); self.herm.setObjectName("panelText"); self.herm.setWordWrap(True)
        self.svc = ServicePanel()
        v.addWidget(self.sys); v.addWidget(self.svc); v.addWidget(self.herm); v.addWidget(self.moreBtn, alignment=Qt.AlignmentFlag.AlignLeft)
        v.addWidget(self.moreBox); v.addStretch()

        self.tray = QSystemTrayIcon(dot_icon(COLORS["down"]), self)
        m = QMenu(self)  # parented: an unparented menu is freed by Qt the moment Python's
        self.trayMenu = m  # reference drops, and a later tray click then aborts in QObject::event
        self.trayItems = {}
        for tid, label in (("27b", "Switch to Qwen3.8 27B"), ("27b-orca", "Switch to Orca abliterated 27B (unverified)"), ("fn-hq", "Switch to Qwen3.8 Flash-Next")):
            a = QAction(label, self); a.triggered.connect(lambda _, x=tid: self.ask_id(x)); m.addAction(a); self.trayItems[tid] = a
        m.addSeparator()
        a = QAction("Show window", self); a.triggered.connect(self.showNormal); m.addAction(a)
        a = QAction("Open web UI", self); a.triggered.connect(lambda: webbrowser.open(WEB)); m.addAction(a)
        m.addSeparator()
        a = QAction("Quit launcher", self); a.triggered.connect(self.quit); m.addAction(a)
        self.tray.setContextMenu(m); self.tray.activated.connect(lambda r: self.showNormal() if r == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.show()

        self.poller = Poller(); self.poller.got.connect(self.on_status); self.poller.start()
        self.svc_poller = SvcPoller(); self.svc_poller.got.connect(self.svc.update_data); self.svc_poller.start()

    # ---- actions
    def ask_id(self, tid):
        if self.s and "targets" in self.s:
            self.ask(next(t for t in self.s["targets"] if t["id"] == tid))

    def ask(self, t):
        if not self.s or "error" in self.s:
            return QMessageBox.warning(self, "LLM Launcher", "The launcher service is not reachable.")
        j = self.s["job"]
        if j["running"]:
            if j["target"] == t["id"]:
                return self.tray.showMessage("LLM Launcher", f"{t['name']} is already loading.", self.tray.icon(), 3000)
            cur = next(x["name"] for x in self.s["targets"] if x["id"] == j["target"])
            eff = self.normalize_effort(self.cards[t["id"]].effort(self.s))
            if QMessageBox.question(self, f"Switch to {t['name']} instead?",
                                    f"The half-loaded {cur} is stopped right away (no waiting for it to finish), "
                                    f"then {t['name']} loads ({switch_time(t['id'])}).\n"
                                    f"{'This model has not passed a live boot and response test. ' if t['id'] in STAGED else ''}"
                                    f"Hermes thinking effort will be {dict(EFFORTS)[eff]}.") == QMessageBox.StandardButton.Yes:
                self.go(t["id"], False, eff, preempt=True)
            return
        if self.s["active"] == t["id"] and self.s["up"]:
            return self.tray.showMessage("LLM Launcher", f"{t['name']} is already serving.", dot_icon(COLORS[t['id']]), 4000)
        if t["id"] == "27b-orca" and not self.s.get("orca_trial_approved"):
            return QMessageBox.information(self, "Orca staged", "Live trial approval is required before switching to Orca.")
        busy = self.s.get("busy")
        eff = self.normalize_effort(self.cards[t["id"]].effort(self.s))
        msg = (f"The model on port 8091 goes offline while {t['name']} loads ({switch_time(t['id'])}).\n"
               "Hermes chats and crons that run during the switch will fail.\n"
               + ("This model has not passed a live boot and response test.\n" if t["id"] in STAGED else "")
               + f"Hermes thinking effort will be {dict(EFFORTS)[eff]}.")
        if busy is None:
            msg += "\n\nIn-flight state is unknown: the switch will refuse unless metrics recover."
        elif busy:
            msg += f"\n\n{busy} request(s) are in flight right now."
        if QMessageBox.question(self, f"Switch to {t['name']}?", msg) == QMessageBox.StandardButton.Yes:
            self.go(t["id"], bool(busy and busy > 0), eff)

    def go(self, tid, force=False, effort=None, preempt=False):
        code, out = post("/api/switch", {"target": tid, "force": force, "effort": effort, "preempt": preempt})
        if code >= 300:
            QMessageBox.warning(self, "LLM Launcher", out.get("error", "switch failed to start"))
        if tid in self.cards:
            self.cards[tid].picked = None

    def effort_now(self, eid):
        code, out = post("/api/effort", {"effort": eid})
        self.tray.showMessage("LLM Launcher", f"Hermes thinking effort set to {dict(EFFORTS)[eid]} (from Hermes' next turn)"
                              if code < 300 else out.get("error", "failed"), self.tray.icon(), 3500)

    def quit(self):
        self.quitting = True
        # Stop the poller threads BEFORE any Qt object goes away: a QThread emitting into
        # objects that are already tearing down is the known abort path (QObject::event fatal).
        self.stop_pollers()
        QApplication.quit()

    def closeEvent(self, e):
        if self.quitting or not QSystemTrayIcon.isSystemTrayAvailable():
            self.stop_pollers()
            return e.accept()
        e.ignore(); self.hide()
        self.tray.showMessage("LLM Launcher", "Still running in the tray.", self.tray.icon(), 2500)

    def stop_pollers(self):
        for p in (getattr(self, "poller", None), getattr(self, "svc_poller", None)):
            if p:
                p.requestInterruption()  # break the while-loop so wait() actually finishes
            if p and p.isRunning():
                p.wait(2000)
                if p.isRunning():
                    p.terminate()

    # ---- rendering
    def tick(self):
        j = (self.s or {}).get("job") if self.s and "error" not in self.s else None
        if j and j.get("started"):
            self.timer.setText(fmt((time.time() if j["running"] else (j["ended"] or time.time())) - j["started"]))

    def on_status(self, s):
        if "error" in s:
            self.s = s; self.health.setText("● launcher service unreachable (systemctl --user start llm-launcher)")
            self.health.setStyleSheet(f"color:{COLORS['down']}"); self.tray.setIcon(dot_icon(COLORS["down"])); return
        self.s = s
        if not self.cards:
            prim = [t for t in s["targets"] if t["primary"]]; more = [t for t in s["targets"] if not t["primary"]]
            for i, t in enumerate(prim):
                c = Card(t, self.ask); c.on_effort_now = self.effort_now; self.cards[t["id"]] = c; self.grid.addWidget(c, i // 2, i % 2)
            for i, t in enumerate(more):
                c = Card(t, self.ask); c.on_effort_now = self.effort_now; self.cards[t["id"]] = c; self.more.addWidget(c, i // 2, i % 2)
        for c in self.cards.values():
            c.update_state(s)
        act = next((t for t in s["targets"] if t["id"] == s["active"]), None)
        j = s["job"]
        if j["running"]:
            state, text = "switching", f"● switching to {next(t['name'] for t in s['targets'] if t['id'] == j['target'])}"
        elif act and s["up"]:
            state, text = act["id"], f"● {act['name']} serving" + (f" · {s['busy']} in flight" if s["busy"] else "")
        elif act:
            state, text = "switching", f"● {act['name']} starting"
        else:
            state, text = "down", "● no model serving"
        self.health.setText(text); self.health.setStyleSheet(f"color:{COLORS[state]}")
        self.tray.setIcon(dot_icon(COLORS[state])); self.tray.setToolTip("LLM Launcher — " + text[2:])
        for tid, a in self.trayItems.items():
            name = next(t["name"] for t in s["targets"] if t["id"] == tid)
            if j["running"]:
                a.setEnabled(j["target"] != tid); a.setText(f"Switch to {name} instead" if j["target"] != tid else f"Loading {name}…")
            else:
                a.setEnabled(not (s["active"] == tid and s["up"])); a.setText(f"Switch to {name}")
        g = "  |  ".join(f"GPU {x['index']}: {x['used']/1024:.1f}/{x['total']/1024:.0f} GB · {x['temp']}°C" for x in s["gpus"])
        cpu = f"CPU: {s['cpu']:.0f}°C  |  " if s.get("cpu") is not None else ""
        self.sys.setText(f"<b>System</b>&nbsp;&nbsp; {cpu}{g}  |  RAM: {s['ram']['used_gb']}/{s['ram']['total_gb']:.0f} GB")
        h = s["hermes"]
        r = h.get("reasoning"); r = "off" if r in ("none", False) else (r or "default")
        self.herm.setText(f"<b>Hermes</b>&nbsp;&nbsp; thinking {r} · parallel subagents {h.get('children')} · subagent timeout {h.get('child_timeout')}s · "
                          f"stale timeout {h.get('stale_timeout')}s · {h.get('base_url')} · model {h.get('model')}")
        # switch job panel
        if j["target"] and (j["running"] or (j["ended"] and time.time() - j["ended"] < 900)):
            self.job.show()
            name = next(t["name"] for t in s["targets"] if t["id"] == j["target"])
            el = (time.time() if j["running"] else j["ended"]) - j["started"]
            pr = j.get("progress") or {}
            ready = pr.get("ready")
            chg = next((t["name"] for t in s["targets"] if t["id"] == j.get("changed_from")), None)
            self.jobTitle.setText(f"Loading {name}" + (f" (changed from {chg})" if chg else "") if j["running"] else (f"✓ {name} is loaded and answering" if ready else f"Switch to {name} did not complete"))
            self.bar.setValue(100 if ready else int(pr.get("pct", 0)))
            self.bar.setStyleSheet("QProgressBar::chunk{background:%s;border-radius:4px}" % ("#1f8a4c" if ready else "#c23a2b" if (not j["running"] and j["exit"]) else "#2f6fde"))
            rows = []
            for i, stp in enumerate(pr.get("steps", [])):
                idx = pr.get("index", 0)
                if ready or i < idx:
                    rows.append(f"<span style='color:#1f8a4c'>✓</span>&nbsp; {stp}")
                elif i == idx:
                    det = f" <span style='color:gray'>— {pr['detail']}</span>" if pr.get("detail") else ""
                    mark = "!" if (not j["running"] and j["exit"]) else "▶"
                    rows.append(f"<b>{mark}&nbsp; {stp}</b>{det}")
                else:
                    rows.append(f"<span style='color:gray'>○&nbsp; {stp}</span>")
            self.steps.setText("<br>".join(rows))
            tail = "\n".join(j.get("tail") or [])
            self.force.setVisible(not j["running"] and j["exit"] == 4)
            if j["running"]:
                self.jobMsg.setText(f"Step {pr.get('index', 0) + 1} of {len(pr.get('steps', [])) or '?'} · usually ~{fmt(EXPECT[j['target']])} · Hermes is offline until this finishes")
            elif j["exit"] == 0:
                self.jobMsg.setText(f"Ready in {fmt(el)}: loaded, answered a test prompt, Hermes updated.")
            elif j["exit"] == 4:
                self.jobMsg.setText("The current server is busy with requests.")
            else:
                self.jobMsg.setText("Flash-Next failed to start, so the 27B was restored. See the log." if "rolling back" in tail
                                    else f"Switch failed (exit {j['exit']}). See the log.")
            if self.log.toPlainText() != tail:
                self.log.setPlainText(tail); self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())
            if not j["running"] and j["ended"] != self.last_job_end:
                if self.last_job_end is not None or time.time() - j["ended"] < 10:
                    ok = j["exit"] == 0
                    self.tray.showMessage("LLM Launcher", (f"{name} is serving." if ok else self.jobMsg.text()),
                                          dot_icon(COLORS[j['target'] if ok else 'down']), 6000)
                self.last_job_end = j["ended"]
        else:
            self.job.hide()


STYLE = """
QMainWindow { background: palette(window); }
#card { background: palette(base); border: 1px solid palette(mid); border-radius: 12px; }
#card[active="true"] { border: 2px solid #1f8a4c; }
#badge { color: #1f8a4c; font-weight: 600; }
#muted { color: palette(placeholder-text); }
#panel { background: palette(base); border: 1px solid palette(mid); border-radius: 12px; }
#panelText { background: palette(base); border: 1px solid palette(mid); border-radius: 12px; padding: 10px 14px; }
#panelHead { font-weight: 600; }
#mono { font-family: monospace; }
QPushButton#open { background: #2f6fde; color: white; font-weight: 600; padding: 4px 14px; border-radius: 7px; }
QPushButton { background: #2f6fde; color: white; border: 0; border-radius: 8px; padding: 8px 14px; font-weight: 600; }
QPushButton:disabled { background: palette(midlight); color: palette(placeholder-text); }
QPushButton#ghost, QPushButton#link { background: transparent; color: palette(text); border: 1px solid palette(mid); font-weight: 500; }
QPushButton#link { border: 0; padding: 4px 0; }
QPushButton#danger { background: #c23a2b; }
QPushButton#seg { background: palette(midlight); color: palette(text); font-weight: 500; padding: 6px 4px; border-radius: 7px; }
QPushButton#seg:checked { background: #2f6fde; color: white; font-weight: 700; }
QProgressBar { border: 0; background: palette(midlight); border-radius: 4px; }
QProgressBar::chunk { background: #2f6fde; border-radius: 4px; }
"""


def main():
    # The Nov 2 09:54 SIGABRT in QObject::event was vacuumed out of the journal with its
    # message; arm a witness file so any future Qt fatal leaves its text on disk.
    # The handle must stay open for the app's lifetime, hence the module-global reference.
    global _crash_log_handle
    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler
    _crash_log_handle = open(os.path.expanduser("~/.cache/llm-launcher-gui-crash.log"), "ab")
    faulthandler.enable(_crash_log_handle, all_threads=True)

    def qt_msg(msg_type, ctx, msg):  # tray mode hides stderr, so Qt messages must land in a file
        line = f"[{msg_type}] {ctx.function}:{ctx.line} {ctx.category}: {msg}\n"
        _crash_log_handle.write(line.encode()); _crash_log_handle.flush()

    qInstallMessageHandler(qt_msg)
    app = QApplication(sys.argv)
    app.setApplicationName("LLM Launcher"); app.setDesktopFileName("llm-launcher")
    app.setQuitOnLastWindowClosed(False); app.setStyleSheet(STYLE)
    app.setWindowIcon(dot_icon("#2f6fde"))
    w = Main()
    if "--tray" not in sys.argv:
        w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
