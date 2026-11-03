# Context Slider for LLM Launcher — Revised Design
Date: 2026-10-14. Supersedes the in-chat draft design; incorporates all 8 defects from the adversarial review (same date). Nothing here is speculative: every seam below was probed live against the box during the review and remediation.

## What was wrong in v1 (and is fixed here)

| # | Defect (severity) | Fix in this design | Verified by |
|---|---|---|---|
| 1 | Bucko seam targeted the baked image profile (CRITICAL) | Seam moved to repo `.env` | docker_serve.sh read in full |
| 2 | Hermes sync key wrong + unmechanizable (HIGH) | Targeted line-patch of `context_length:` | grep: exactly 1 occurrence |
| 3 | 27b seam described as Environment line (HIGH) | ExecStart regex on `-e MAX_LEN=` | unit file read |
| 4 | Restart+rollback existed only for Maya (HIGH) | Generalized `run_ctx_restart()` | ablate path traced |
| 5 | daemon-reload missing from write flow (MEDIUM) | Added for unit-file targets | systemd requirement |
| 6 | fn-vllm KV_BYTES interplay unverified (MEDIUM) | Resolved: ceiling, safe | arm-a-vllm.sh line 20 |
| 7 | ENGINE_STAGES labels drift at non-shipped contexts (LOW) | Accepted + documented | n/a, cosmetic |
| 8 | Open decisions | Restart-now: answered by Clint. Max = shipped value: recommendation below | chat 2026-10-14 |

## 1. Data model (server.py)

Each of the 7 targets gets a `ctx` block: `{value, max, reader, writer, restart_kind}`.

Presets: 8192 / 32768 / 65536 / 131072 / 204800 / 262144. Each model's `max` = its shipped value (262144 for six engines, 204800 for fn-exl3); preset stops above `max` render disabled in the UI. Reset button snaps to the shipped value.

### Per-target seams (all verified live 2026-10-14)

| Target | File | Write mechanism | Verified evidence |
|---|---|---|---|
| 27b | `~/.config/systemd/user/vllm-llm.service` | Regex on the ExecStart docker-run chain: `-e MAX_LEN=<N>` (FIX 3: it is inside ExecStart, NOT an `Environment=` line) | unit line 24 |
| fn-hq | `~/.config/systemd/user/flashnext-hq.service` | `Environment=CTX=<N>` | unit line 11 |
| fn-ablit | `~/.config/systemd/user/flashnext-ablit.service` | `Environment=CTX=<N>` | unit line 12 |
| fn-exl3 | `~/.config/systemd/user/flashnext-exl3.service` | `Environment=CTX=<N>`, max 204800 | unit line 10 |
| fn-vllm | `~/.config/systemd/user/flashnext-vllm.service` | `Environment=MAX_LEN=<N>`; `KV_BYTES` untouched (FIX 6: `KV_CACHE_MEMORY_BYTES` is vLLM's KV ceiling, so a lowered context simply leaves budget unused; the shipped value is the slider cap so it can never rise above what passed the A/B suite) | unit line 13; `~/PROJECTS/ml/vllm-bench/flashnext/arm-a-vllm.sh` lines 16, 20 |
| glm-bucko | `/mnt/fastdata/glm53-flash-2x3090/.env` (FIX 1: NOT `configs/2x3090-256k-agent.env`, which docker_serve.sh calls "the image's baked profile" behind image `glm53-flash-2x3090:locked`) | Uncomment + set `MAX_MODEL_LEN=<N>` in repo `.env`; docker_serve.sh forwards `MAX_MODEL_LEN` into the container when it is set in the invoking shell, and the unit's ExecStart sources `.env` (`set -a; . ./.env`) | docker_serve.sh lines 8-9, 15; repo `.env` line 9 (`# MAX_MODEL_LEN=131072` commented placeholder exists for exactly this) |
| glm-maya | `/mnt/fastdata/project-maya/maya-maya-s24.json` | Rewrite `args` element `--max-context <N>` (same JSON-rewrite pattern as the ablate toggle) | config read; args verified |

Unit-file writes are followed by `systemctl --user daemon-reload` (FIX 5) before any restart is issued.

### Implementation-time guard (carries FIX 1 into the build)

Before the Bucko writer ships, one probe on the live container: set `.env` `MAX_MODEL_LEN=131072`, start glm-bucko, confirm the engine logs (or `/v1/models` payload) show the lowered length, restore `.env`. If the container does NOT honor `.env` (image baked profile wins after all), fall back to editing the unit's ExecStart to pass `MAX_MODEL_LEN=<N>` explicitly as docker_serve.sh forwards it — that path is verified as the override mechanism regardless of `.env` source. Do not ship the slider for glm-bucko until one of these two is proven on the live container.

## 2. API

`POST /api/ctx` `{"target": "<id>", "value": N}` — requires the `X-Launcher: 1` header (house pattern, same as /api/switch and /api/ablate). Validation: target in UNITS, value is an int from the preset list, `8192 <= value <= max[target]`, else 400. `409` if a switch/restart is running. Returns `202` with `{ok, target, value, restarting}` or `200` with `{ok, target, value, note: "applies at next start"}` when the target is inactive.

Write-then-maybe-restart flow:
1. Back up target file to `.ctx.bak` alongside (plus the launcher's own `server.py.bak.pre-ctx` / `index.html.bak.pre-ctx` house pattern).
2. Rewrite the value per the seam table; `daemon-reload` for unit-file targets.
3. If the target is the ACTIVE engine: generalized restart (section 3). If inactive: done; value applies at next start.

## 3. Generalized restart + rollback (FIX 4)

New `run_ctx_restart(target)` in server.py, modeled on `run_ablate_restart` but parameterized:

1. `systemctl --user restart <target unit>` directly (NOT via llm-switch, which short-circuits "already serving").
2. `_wait_models_up()` + smoke test through 8091 (same contract lines: `UP after`, `smoke:`, `DONE:`/`FAILED:` so the existing progress parser works unchanged).
3. Rollback ladder on failure:
   - Step 1: restore the previous context value in the target file, restart once more. Up? Done (the new value was the failure).
   - Step 2: last resort, `subprocess.run([SWITCH, "27b"])` (reboot default; llm-switch's own log carries its progress).
4. Job bookkeeping mirrors `start_ablate_restart` so the UI progress machinery works.

Hermes sync (FIX 2): if the restarted target is the active profile, line-patch `context_length: <N>` under `custom_providers[0].models.local-model` in `~/.hermes/config.yaml`. Verified: exactly one `context_length:` line exists in the config today (grep -c = 1), and `hermes_cfg.py` cannot do this edit (its dotted-key lookup raises KeyError on the `custom_providers` list traversal and its block-mapping line finder expects a literal `models:` mapping line). So the fix is a dedicated, minimal regex editor keyed on `^ *context_length:` with a uniqueness assertion (refuse the edit if grep count != 1) and a YAML re-parse verification, same safety pattern as hermes_cfg.py.

## 4. Status + UI

`/api/status` gains per-target `ctx: {value, max, pending}`. Pending = file mtime newer than the unit's ActiveEnterTimestamp while the unit is active (same trick as ablate_status). Each engine card in index.html gets a slider row: snap stops (disabled above max), live "Context: 128K" label, Apply button, Reset. Mobile audit (tests/mobile_audit.js) must pass after any index.html change (house rule).

## 5. Accepted cosmetic drift (FIX 7)

ENGINE_STAGES' hardcoded labels ("Allocating GPU KV cache (394K tokens)") and VRAM/RAM sub-signal fractions were measured at shipped contexts. After a slider change, progress labels drift. Accepted: the stages still fire (regexes are text-based, not context-derived), only the parenthetical numbers and sub-signal targets mislead slightly. Documented here, not fixed.

## 6. Tests

New `tests/test_ctx.py`: mock unit files + Bucko .env + Maya JSON in tmpdir; assert each writer produces the exact on-disk shape its engine expects (table above is the assertion source), validation 400s, 409 while running, daemon-reload invoked for unit targets, Hermes line-patch writes `context_length: <N>` and refuses on multi-line ambiguity, rollback ladder order. Run under `tests/run.sh` gates; `bash gates.sh`-equivalent (compile, lint, tests, secrets-grep) before done claim.

## Open decision (the only one left)

Max = shipped value for all 7 (recommended; nothing on this box is benched above 262K, and Maya's 512K/1M is doc-claimed only). If Clint wants Maya stops up to 512K/1M, add them for glm-maya only, flagged "unbenched on this box".
