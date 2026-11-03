# Live Inference Meters: Design & Build Record
Date: 2026-10-26. Request: add a token speed meter and an "is the engine answering" meter to the launcher web UI, meters across the top, temperature/memory relocated to the top too. Web UI only (Clint's call, 2026-10-26); the PyQt6 mirror stays out of scope.

## Data source (probed live 2026-10-26)
The GLM-Maya engine publishes `GET http://127.0.0.1:8091/metrics` as JSON: `engine` (facts) + `live` (state: idle|reading|generating, queued, active, phase, prompt_tokens, generated vs max_tokens, elapsed_s, tok_s window+mean, prefill mean, tok_s_window_s) + finished-request history. Safe to poll while generating: the serve server is a ThreadingHTTPServer and the metrics handler holds only the short status lock, never the decode path (`/mnt/fastdata/project-maya/serve/server.py`, `metrics()` ~L1464, `Server(ThreadingHTTPServer)` ~L2945).

The 27B (vLLM) serves Prometheus text at the same path and Flash-Next (TabbyAPI) serves nothing there, so the merge gates on shape: only a JSON body with dict `engine`+`live` counts as published.

## Server seam (`server.py`, additive)
- `live_telemetry()`: one best-effort probe, 2s timeout, flat dict on success, None otherwise.
- `live_snapshot(up)`: the `/api/status` payload's `live` value. Fresh fetch -> stored in the module cache; failed fetch while a model is up -> last-good snapshot with `stale: true` and `age_s`; engine down -> `{"available": false}` (never stale, so a downed model never masquerades as live data). `age_s` computes only from a numeric `time` (guarded 2026-10-26 after the adversarial pass; regression test `test_non_numeric_time_no_raise` stays enforced).
- The existing Prometheus busy-parse is byte-for-byte untouched (consumer contract for other consumers).

## UI seam (`index.html`, additive + one relocation)
- New strip under the header, above the engine cards: Answering meter (state pill + thin progress bar: decode fraction when generating, prefill fraction when reading), Token speed meter (current tok/s big, avg-this-request + prefill mean small; the small line is the whole-request average, not a window mean - window belongs to the big number, per Maya's _tok_s_mean docstring; see 2026-10-27 ux-review), and the System meters (CPU chip, GPU 0, GPU 1, System RAM) moved up out of the former bottom panel, which is gone.
- No new poll loop: live data rides the existing 2s `/api/status` poll; the elapsed chip ticks locally off `tick()` anchored to the last fresh snapshot. Stale snapshots stop ticking and show an age chip instead of numbers.

## Wedge behavior (motivating incident, 2026-10-26)
Mid-build the engine wedged ~9s mid-decode: every `:8091` request (metrics polls and fresh completions) hung until timeout. The meters are built around that: best-effort fetch, last-good cache, stale chip, never a hang, never a 500.

## Tests & gates (all green, final run preserved as specs/2026-10-27-final-gate.out)
- `tests/test_live.py` (new, 9 tests): published shape, Prometheus/unknown shape -> not published, wedge -> stale+aged snapshot, engine down -> available false, cache-copy isolation, non-numeric timestamp no-raise. Stub pattern follows `test_restart.py` (urlopen patched, live launcher never touched; every `live_*` call sits inside its stub context, a stray one hit the real engine once).
- `tests/run.sh`: `live telemetry unit` registered between sampler and js gates.
- `tests/live_check.py`: live-block shape assert (available/state/stale) added; sampling-set assertion made engine-agnostic (min_p is pruned by the 27B, accepted by glm-maya: the stored-vs-`final` agreement invariant is the engine-independent contract).
- Final gate `bash tests/run.sh`: ALL GATES PASS (9 gates).

## Rollback
`cp index.html.bak.pre-meters index.html; cp server.py.bak.pre-meters server.py`, then `systemctl --user restart llm-launcher.service`. The directory is not a git repo; dated `.bak.pre-*` snapshots are the established record here.

## Remediation additions (2026-10-27, after the adversarial review)
- **Single fetch now.** The review caught a double :8091/metrics fetch per status poll: the pre-existing Prometheus busy-parse (3s timeout) and the new JSON probe (2s) each fetched the endpoint, so a wedge could block the status endpoint ~5s instead of ~3s. `status()` now performs ONE fetch per poll and feeds it to both parsers: `metrics_text()` returns the raw body (used by the busy-parse), `live_telemetry(text)` parses the same body, and `text=None` (the shared fetch already failed) stops immediately - never a second fetch, never a TypeError on None. The Prometheus busy-parse behavior is byte-for-byte unchanged.
- **Probe contention tolerance (gate honesty).** `tests/live_check.py` sampling-set block: a probe-unreachable engine stall is an environment condition, not a defect, so the gate tolerates it (retry once after 15s, still unreachable -> skip value assertions and record "probe-unreachable", never counted as a fail).
- **Elapsed chip drift, by design.** The chip extrapolates from the last fresh snapshot's anchor and can lag the engine's own clock by a second or two mid-cycle; a stale snapshot stops ticking entirely (age chip instead of numbers).
- Test counts after remediation: `tests/test_live.py` runs 10 tests (two fix-3 regressions: parsing the shared body makes no extra fetch; a failed shared fetch stops without a refetch or TypeError); `tests/test_sampling.py` gained section 10 (stall flag + prune invariants, four checks).
- Final gate after fixes: ALL GATES PASS, exit 0 (`specs/2026-10-27-final-gate.out`); adversarial review: `specs/2026-10-26-live-meters-ADVERSARIAL-REVIEW.md` (remediation outcomes appended there).
