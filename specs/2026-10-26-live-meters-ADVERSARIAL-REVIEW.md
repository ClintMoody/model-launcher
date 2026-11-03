# ADVERSARIAL REVIEW: Live Inference Meters Strip (llm-launcher web UI)
Date: 2026-10-26
Reviewer: agent (self-audit, hostile-reviewer mindset)
Scope: waves already built 2026-10-26 (server live-telemetry merge, top-of-page meters strip, tests). Review only; no fixes in this pass.

## 1. REQUIREMENT EXTRACTION

From the original request plus the approved design:

1. F1: A token speed meter in the launcher web UI.
2. F2: A meter/indicator showing whether the inference engine is actively answering a question (active vs idle, with phase detail).
3. F3: All meters live at the top of the page.
4. F4: The existing temperature/memory (System) readouts are relocated to the top as well.
5. N1: Live data must reflect active inference, not just the launcher's unit state (the point of the request).
6. N2: No new hang paths: status polling must stay best-effort even when the engine wedges (motivating incident, same night).
7. N3: Cross-device: web UI reachable from desktop and phone over Tailscale.
8. N4: Established repo conventions: bak snapshots before edits, tests in the gate suite, spec doc recorded, skill updated with pitfalls.
9. C1: Web UI only; the PyQt6 desktop app mirror is out of scope (Clint's explicit call).
10. C2: Stdlib-only server; existing poll loops and consumer contracts untouched (the Prometheus busy-parse is a consumer contract).

## 2. IMPLEMENTATION INVENTORY

- `server.py`: `live_telemetry()` probe (2s timeout, shape-gated on dict engine+live), `live_snapshot(up)` cache/stale logic, `live` key added additively to the status payload. Verified in place this pass: lock duplication is gone (grep count 1), cache stores the complete snapshot (age included), `age_s` guarded on numeric `time`.
- `index.html`: strip under the header (Answering meter with state pill + progress bar, Token speed meter, System meters grid), old bottom System panel removed, `renderLive()`/`tickLive()` wired into `render()` and `tick()`, 7 live ids each present exactly once.
- `tests/test_live.py`: 9 tests (8 core + 1 guard regression), stubbed urlopen, live launcher never touched.
- `tests/run.sh`: "live telemetry unit" registered between the sampler and js gates.
- `tests/live_check.py`: live-block shape assert added; sampling-set assertion made engine-agnostic (stored values must agree with the editor's reported final).
- `README.md`: test_live.py registered in the Files section.
- `specs/2026-10-26-live-meters-design.md`: build record.
- Skill `local-llm-launcher-build`: "Adding live inference meters (proven 2026-10-26)" section.

## 3. TRACEABILITY MATRIX

| Req | Evidence | Verdict |
|---|---|---|
| F1 token speed | `liveTok` shows current tok/s, `liveMean` window+prefill means; live check showed 38.9 | MET |
| F2 active indicator | `liveState` pill with idle/reading/generating, phase via esc(), progress bar; ticker 1:53 → 1:57 across polls | MET |
| F3 meters at top | strip sits between header and engine cards; verified in DOM order and both viewports | MET |
| F4 System relocated | CPU/GPU0/GPU1/RAM render inside the strip, old panel gone; 4 meters counted this pass | MET |
| N1 active inference | live block from the engine's own metrics, not unit state; shows "generating" for this session's own decode | MET |
| N2 no new hang | 2s probe timeout, last-good cache with stale chip, engine down → available:false; 10 concurrent status GETs all 200 | MET |
| N3 cross-device | desktop 1280 and phone 360/390 headless checks, zero overflow, bar/state in viewport | MET |
| N4 conventions | baks exist, 9-gate suite ALL PASS (/tmp/gate3.out), spec recorded, skill patched | MET |
| C1 web UI only | no gui.py changes were made | MET |
| C2 contracts untouched | Prometheus parse byte-for-byte unchanged; poll loops untouched | MET |

## 4. ADVERSARIAL PROBES

- **Edge cases:** state idle with null elapsed → chip empty, ticker early-returns; reading with null prompt_total → meta blank, bar 0; g/m guarded on m > 0; max_tokens 0 cannot reach the multiply. None fails the UI.
- **Error paths:** probe failure while up → stale chip (tested); engine down → available:false (tested); malformed JSON / non-dict / unknown shape → not published (tested); non-numeric timestamp → no raise (tested + regression test). UI console clean this pass, no pageerror across 4+ polls.
- **State and lifecycle:** two concurrent status GETs → two probes, last-writer-wins under lock, harmless; cache is one fixed-size snapshot. Probe rate: web UI 2s + GUI 10s share one cache-less probe per status call each (see gap 3).
- **Security:** the strip interpolates engine telemetry into innerHTML; the only string-typed field (phase) goes through esc(), numerics are numbers; meta lines use textContent. Services-panel titles, the real untrusted case, stay behind esc() as before. No new secret, no argv/unit exposure, endpoint is read-only.
- **Accessibility/UX:** state pill carries meaning as text ("generating", "engine not answering"), not color alone; lbl/meta/sub are plain text; stale age replaces numbers instead of freezing them; no tap targets added, so the ≥40px rule is unaffected (audit still passes). (2026-10-27 ux-review follow-up: the stale pill read 'engine not answering' - misinformation, the fetch wedged, not the engine - relabeled to 'telemetry stale' with the last-known state appended; see specs/2026-10-27-adversarial-ux-review-meters.md)
- **Cross-environment:** dark/light both via existing vars; 360px verified (overflow 0, bar 17px visible, state right edge 325 < 360); coarse-pointer emulated.
- **Integration seams:** GUI (gui.py) reads payload keys it knows and ignores the new live key; discovery unaffected; no schema mismatch. The engine's verbatim field names are consumed verbatim, so a Maya rename would degrade to placeholders, not errors.
- **Hidden assumptions:** "temperature, memory, etc" was mapped to the existing System meters block (CPU temp, GPU VRAM, System RAM) , the only such readouts in the UI; flagged as the reasonable reading of an otherwise AMBIGUOUS phrase.

## 5. GAP REPORT

1. **MEDIUM , double /metrics fetch per status poll.** Location: `server.py` `status()`. The pre-existing Prometheus busy-parse fetches :8091/metrics (3s timeout) and the new JSON probe fetches it again (2s). Worst case on a wedge the status endpoint now blocks ~5s instead of ~3s, and every poll doubles probe traffic. Why it matters: N2 says best-effort; this adds avoidable latency. Fix: refactor to one shared fetch feeding both parsers (parse text for vllm counters, then try JSON). Deferred as a contract-code change.
2. **LOW , gate can fail on probe contention, not a defect.** Location: `tests/live_check.py` sampling-set block. The probe fires a 1-token completion at the live engine; with Maya mid-decode it can time out (observed tonight) and the temperature-keeps-0.7 assertion would fail on an environment stall. Fix: tolerate probe-unreachable once with a retry, or skip the value assertions when the probe reports unreachable. Not run-fixed in this pass per the review-only rule.
3. **LOW , spec doc is already stale.** Location: `specs/2026-10-26-live-meters-design.md`. Says 8 tests; the suite is 9 after the guard regression test; the double-fetch gap (gap 1) is not recorded. Fix: update the doc after the fix pass.
4. **LOW , em dashes in generated artifacts.** Location: `specs/2026-10-26-live-meters-design.md` (title separator, two body instances). The no-em-dash law includes generated artifacts. Fix: replace with ":" / "," / "," variants on the next touch of the doc.
5. **LOW , elapsed chip drift by design.** Location: `index.html` `tickLive()`. The chip extrapolates from the last fresh snapshot's anchor; if a poll cycle stalls it can show a second or two less than the engine's own elapsed. Acceptable (a stale snapshot stops ticking entirely), but worth one line in the spec.

## 6. PRIORITIZED FIX ORDER

1. Strip em dashes from the spec doc and correct the test count (artifact hygiene, zero risk).
2. Add the probe-contention tolerance to live_check.py's sampling block (gate honesty under stalls).
3. Refactor status() to a single shared /metrics fetch feeding both parsers (removes the MEDIUM latency/traffic gap; last, because it touches consumer contract code and wants a fresh adversarial pass of its own).
4. After the fix pass, update the spec doc with the gaps and the chip-drift note, and rerun the full gate.

## 7. HONEST VERDICT

The implementation, as it stands, satisfies the original request: token speed meter, active-answering indicator, and the relocated System meters all live across the top of the web UI, verified against the running unit, with the wedge behavior handled and the full gate suite green. The gaps above are real but none violates a stated acceptance criterion; the MEDIUM double-fetch is the only one worth a code change, and it is an efficiency gap, not a correctness one.

## Remediation outcomes (2026-10-27, remediation-execution)
| Gap | Outcome | Evidence |
|---|---|---|
| 1. MEDIUM double /metrics fetch | FIXED | one fetch per poll: `metrics_text()` + `live_telemetry(text)`; `text=None` (shared fetch failed) stops with no refetch and no TypeError; live telemetry unit 10/10 incl. two regressions; ALL GATES PASS, exit 0 |
| 2. LOW probe contention | FIXED | `set_values` flags probe-unreachable stalls (`unreachable: True` with ok: True, on both ok-return shapes); the gate retries once after 15s, then skips the value assertions; regression section 10 in `tests/test_sampling.py`; live run PASS with `unreachable=False` at the idle boundary |
| 3. LOW stale spec | FIXED | test count corrected (9, now 10 after the fix-3 regressions); gaps and the chip-drift note recorded in the design doc's Remediation additions |
| 4. LOW em dashes | FIXED | 0 instances in both docs (grep -c verified) |
| 5. LOW chip drift | DOCUMENTED (by design) | design doc's Remediation additions |

Verdict after remediation: the implementation satisfies the original request and the review's fix order is closed; the MEDIUM gap is resolved at the seam the review deferred it to (the shared fetch), with the Prometheus consumer contract preserved byte-for-byte.

## Follow-ups (out of scope, noticed during remediation, filed 2026-10-27)
- The inline reachability-matrix snippet inside `tests/live_check.py` (heredoc written to /tmp/matrix.js) does `d.services.filter(...)`, but `d` at that point in the file is the last sampling response, not the services payload: since the sampling build, that inline node run TypeErrors (non-fatal; the gate still passes). Fix when next touched: re-load the services payload into a separate variable for the matrix step.
- Mid-decode VRAM-slot wedges recur (third stall on 2026-10-26); Maya's log shows `glm multi: request N waits: no free VRAM for ... state` laddering during the window. Root cause not pinned; a separate investigation, not part of the meters build.
