# model-launcher

A generalized version of our LLM Launcher. Drop it on a Linux GPU box, register your inference
engines and models in one file (`engines.json`), and switch between them over Tailscale with a
measured progress bar. Your AI agent drives the whole thing through a JSON API, and if you run
Hermes, the launcher keeps your Hermes config in step with whichever model is serving (no gateway
restart). One release, stdlib-only, no bundled weights.

## What it is
- One stdlib Python process (`server.py`) serving a **web UI**, a **CLI** (`launcher`), and a
  **JSON API** over one port (default `8799`), bound to `127.0.0.1` + your Tailscale IP only.
- A **registry** (`engines.json`): each entry is an engine (its unit/container, port, model name,
  health endpoint, boot budget, the Hermes profile to apply when it is active, plus optional UI
  card, refusal-projection, and integrity-gate data).
- A **switch engine** (`bin/llm-switch`): the same proven lifecycle we run in production (lock,
  busy guard, stop-all, wait-for-GPU, start, health poll, smoke completion with one retry,
  rollback ladder, `--preempt`, `--force`), reading the registry instead of hardcoded maps.
- **Hermes plug-and-play:** after every switch, `hermes-sync` writes the active engine's Hermes
  profile into `~/.hermes/config.yaml` via `hermes_cfg.py`.

## v0.2.0 (the feature graft of the production launcher)
Everything below ships in the same stdlib server and is exercised by the 86-test suite:
- **Live inference meters:** tokens/s, context use, and request queues, read from the serving
  engine's own `/metrics` (one fetch per status poll, shared with the busy-count parse).
- **Hardware meters:** CPU package temperature + load, NVMe temperatures, GPU/RAM state. No
  sensor means `null` (never fabricated).
- **Measured switch progress:** per-engine start stages with RAM/VRAM sub-signals, keyed on the
  registry's `display.stages` data instead of hardcoded maps.
- **Restart as itself:** restart the active engine without a model change; one retry, then the
  default engine as last resort.
- **Refusal-projection toggles** (ablate): engines with a `display.ablate` block expose an
  on/off toggle backed by per-engine config files; the active engine restarts to apply.
- **Sampling-parameter editor:** `GET/POST /api/sampling` edits `providers.custom.extra_body`
  in `~/.hermes/config.yaml`, probing each accepted key against the live engine first.
- **Self-hosted service discovery:** `GET /api/services` lists ports/containers/unit sockets on
  the box and who can reach what from where (web/api/internal classification).
- **GPU power cap panel** when a `LAUNCHER_GPU_POWER` helper is configured.
- **Supervised switches** (default): every switch runs in a systemd transient unit
  (`switch_worker.py`) so it survives a launcher restart; `LAUNCHER_SUPERVISED=0` opts out.
- **Integrity gates + served names:** a registry entry can declare `verify_script` (run before
  switching, e.g. the Orca build's pinned SHA256 check) and `served_name` (the model id the
  engine actually advertises, so the smoke test asserts the right name).
- **Desktop app** (`gui.py`, PyQt6) and the production web UI (`index.html` + `fonts/`).

## Install
```
git clone https://github.com/ClintMoody/model-launcher.git
cd model-launcher
bash install.sh            # dry run: shows detected hardware + what it will do
bash install.sh --apply    # writes the systemd unit (or Docker compose), seeds engines.json
```
Open the web UI at `http://<your-tailscale-ip>:8799`.

## Onboarding for an agent
Paste the prompt in `docs/onboarding-agent-checklist.md` to your agent; it reads `AGENTS.md` and
registers, validates, and switches your engines for you.

## Environment variables
| Var | Default | Meaning |
|---|---|---|
| `LAUNCHER_PORT` | `8799` | the server port |
| `LAUNCHER_BIND` | `127.0.0.1,<tailscale-ip>` | comma-separated bind addresses (Tailscale IP auto-detected at install) |
| `LAUNCHER_REGISTRY` | `~/.config/model-launcher/engines.json` | the registry path |
| `LAUNCHER_TOKEN` | (set via the config endpoint) | the bearer token for mutating API calls |
| `LAUNCHER_SERVE_PORT` | `8091` | the port the serving engine exposes (health/smoke probes) |
| `LAUNCHER_SMOKE_MODEL` | `local-model` | the model name the server's smoke test asks for |
| `LAUNCHER_SUPERVISED` | `1` | run switches as systemd transient units (`0` = in-process) |
| `LAUNCHER_STAGED_APPROVED` | unset | `1` unlocks staged engines (alias: `ORCA_LIVE_TRIAL=1`) |
| `LAUNCHER_TS_IP` | first non-loopback bind | the Tailscale IP advertised in service links |
| `LAUNCHER_GPU_POWER` | empty | path to the root-owned power-cap helper; the panel is off until set |
| `MAYA_CFG` / `MAYA_VEC` | empty | refusal-projection config/vector paths for the env-kind ablate profile |
| `DS4_CFG` / `DS4_VEC` | empty | config/vector paths for the args-kind ablate profile |
| `DS4_ABLATE_LAYER` / `DS4_ABLATE_SCALE` | `17` / `1.2245` | ablation layer + strength if the config omits them |

## Layout
- `server.py` - stdlib HTTP server: UI + CLI + JSON API, registry writer, auth, meters.
- `registry.py` - `engines.json` load/save, bash-array generation, Hermes-profile extraction.
- `bin/llm-switch` - the registry-driven switch engine (bash).
- `hermes_cfg.py` - the only reader/writer of `~/.hermes/config.yaml`.
- `discovery.py` - self-hosted service discovery (fixture-tested, no live probes at test time).
- `sampling_cfg.py` - sampling-parameter editor with per-key live probing.
- `switch_worker.py` - the supervised switch runner (systemd transient units).
- `verify_orca.py` - the pinned-SHA256 integrity gate the Orca engine's registry entry declares.
- `gui.py` - the PyQt6 desktop app (optional).
- `install.sh` - dry-run-first installer (probes, writes the unit, seeds the registry).
- `check-secrets.sh` - secrets gate run before every push (wired into `gates.sh`).
- `AGENTS.md` - the contract an AI agent reads to drive the launcher.
- `docs/onboarding-agent-checklist.md` - the prompt to hand your agent.
- `tests/` - 86 pytest tests + the fixture registry the suites run against
  (`tests/fixtures/engines.json` carries the full production roster).

## Gates
`bash gates.sh` runs compile, ruff, pytest, and the secrets grep. CI (if any) runs the same file.
`bash tests/run.sh` adds the JS gates (syntax, reachability matrix, JS/Python URL parity), the
mobile audit (needs playwright), and the live end-to-end check.
