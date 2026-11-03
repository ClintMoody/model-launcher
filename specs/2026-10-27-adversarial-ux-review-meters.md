# Adversarial UX Review: Live Inference Meters Strip

Date: 2026-10-27 · Engineer: agent · Playbook: `~/.hermes/skills/.archive/dogfood/adversarial-ux-test/SKILL.md` v1.0.0
Target: `http://127.0.0.1:8799/` (deployed, llm-launcher.service), meters strip shipped 2026-10-26
Scope discipline: browse-only session. The persona clicks read-only things only; every state-changing button (Apply, effort, ablate, reset, Switch confirm-Go) was mapped first and left untouched. Evidence: all button ids, their POST endpoints, and the confirm gate were enumerated before the first click (`grep '<button'` + `grep 'api('` on index.html).

## Persona

**"Earl"** - 58, runs a recording-studio front desk. Keeps a paper notebook, uses a phone, has a 10-second tolerance for anything that does not make sense. His ONE task: glance at the top of the dashboard mid-session and tell whether the model is healthy and how fast it is answering. He hates gauges that lie, jargon, and small buttons.

## Method (evidence-backed)

1. Desktop pass 1280x800: first impression, computed styles, layout order, contrast.
2. Phone pass 390x844 via CDP `Emulation.setDeviceMetricsOverride` (dSF 3, mobile): overflow, card widths, tap-target heights, contrast.
3. Failure-state matrix: synthetic `live` blocks injected into the deployed `renderLive()` (bare `S` binding; note: `window.S` does NOT exist - the page's `S` is a module-scoped variable, first injection attempt silently no-oped), one screenshot per state, real state restored after (the 2s poll re-writes `S` wholesale regardless).
4. Fresh reload + console error sweep: 0 JS errors.
5. Code truth checks AFTER the test (per playbook): Maya `serve/server.py` `_tok_s_mean` docstring; launcher `index.html` `renderLive()`; `RATE_WINDOW_S = 2.0` at serve/server.py:94 (checked before filing T1).
6. Known-issues check: `specs/2026-10-26-live-meters-*` already documents chip drift (by design) and the a11y audit; neither mislabel below is on the known list.

## Findings, unfiltered (the rant)

- The pill says "engine not answering" while the same snapshot still shows a 23.4% progress bar and a token counter. "Which is it?"
- "window mean 2.7" sits under "15.1 tok/s". A mean of the same thing should not be five times smaller. Reads as broken.
- The clock keeps ticking during "waiting for requests". Timing what, exactly?
- Buttons are small on a phone.
- "prefill mean" is developer-speak.

## Pragmatism filter (mandatory, Step 4)

| # | Complaint | Class | Criteria hit |
|---|---|---|---|
| F1 | "window mean" mislabels the whole-request average | **RED** | Any user hits it; code truth proves the misnomer: Maya's `_tok_s_mean()` is "the whole-request mean since the first token (the old formula)"; the BIG number is the one with a window (rate over `RATE_WINDOW_S`). The strip puts "window" on the small number and leaves the big one unlabeled - semantics inverted. |
| F2 | Stale pill says "engine not answering" | **RED** | Misinformation during the real, recurring wedge state (third stall logged 2026-10-26). Stale telemetry means the FETCH wedged, not that the engine stopped; Maya may still be decoding. A gauge that says "not working" while the bar moves breaks the strip's one job. |
| F3 | Clock ticks during "waiting for requests" | YELLOW | Real quirk: Maya's idle `elapsed_s` is null, the idle branch does not clear the chip, so the leftover anchor from the previous request ticks indefinitely. |
| F4 | 34px effort buttons < 44px guideline | YELLOW | Secondary control, audience is one expert user on a 390px phone. |
| F5 | "prefill mean" jargon | WHITE | Dashboard audience is the operator who knows the term; "mom test" noise for this product. |
| F6 | "Answering0:17" runs together | WHITE artifact | Extraction artifact of textContent; in the real DOM the label and clock are flex `space-between` with 146px of separation. |

## Tickets (Step 5, house convention: follow-ups filed in specs; tag ux-review)

- **T1 (RED)** Relabel the two rates on the Token speed card: big number is the windowed rate ("now", rate over RATE_WINDOW_S = 2.0s per serve/server.py:94), small number is "avg this request" (or "avg since first token"). Do not use "window mean" for the request average.
- **T2 (RED)** Change the stale pill from "engine not answering" to "telemetry stale" (or "telemetry wedged"), keep the age chip; optionally keep the last-known state word next to it, e.g. "telemetry stale - last seen generating".
- **T3 (GREEN)** The age chip ("4s old") replacing frozen numbers is the right behavior; keep it. Consider a tooltip on the two rates instead of a third line of text.

YELLOW items (F3, F4) are recorded here only, per the playbook (one catch-all note, no tickets).

## Verdict

Earl: "Big number's honest. The little words around it lie. Fix the words and I'd trust it."

Strip fundamentals passed the test: clean desktop and phone layout (no horizontal overflow at 390px), 5.3:1 contrast on muted labels, all four failure states render distinctly (stale / down / idle / reading), 0 console errors on a fresh reload, elapsed and bar behave per spec on each.

## Screenshots

- `/tmp/earl_state_stale_wedge.png` - the money shot: "engine not answering" + moving bar + 0.0 tok/s + "window mean 2.7"
- `/tmp/earl_state_engine_down.png`, `/tmp/earl_state_idle.png` (ticking clock), `/tmp/earl_state_reading.png`
- `/tmp/earl_deployed_now.png` - desktop strip, real generating state

## Remediated 2026-10-27 (same touch)
- T1 applied: the small line now reads 'avg this request X · prefill mean Y' (never 'window mean' - the window belongs to the BIG number, RATE_WINDOW_S = 2.0s, serve/server.py:94). The big rate carries a tooltip with the engine's own published window length (tok_s_window_s, passed through the launcher proxy verified live: 2.0) - dynamic, blank when absent, so a future engine cannot make it lie (T3's tooltip idea).
- T2 applied: stale pill now reads 'telemetry stale' with the meta line appending 'last seen {state}', so 'which is it?' answers itself; the age chip is unchanged.
- Scope decision: tooltip on the big rate only. The mean line stays plain text because a tooltip is unhoverable on a phone (Earl's device), and replacing the line would hide the prefill mean.
- Verified in the deployed page: the four-state matrix re-run (stale/down/idle/reading) renders truth in every branch, 0 console errors on fresh reload, and the full gate passes (bash tests/run.sh, ALL GATES PASS, 10 gates; screenshots /tmp/earl_fixed_*.png). No restart needed: the server reads index.html per request (server.py:674-675); refresh deploys.
- Rollback: cp index.html.bak.pre-uxreview over index.html; revert the two doc lines and this section.
