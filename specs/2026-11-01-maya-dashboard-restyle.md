# The launcher wears Project Maya's dashboard

Built 2026-11-01. The launcher's page is a copy of Maya's **Monitor** dashboard down to the
token values, so a future Maya restyle can be diffed against it line by line.

## Why Maya, and which Maya

Maya's Monitor page is the only surface on this box that already visualises the serving
engine's own telemetry well: meters with sparklines, the expert tier bar, and a hero with
two speeds. The launcher had a live strip and system meters of its own, but nothing that
read the engine's `tiers` block or its 60-point history.

**Reference tree: `/mnt/fastdata/project-maya-upstream-v1.1.33/serve/web/`.** That is what
actually serves :8091 (service `deepseek-v41-maya.service`), not `/mnt/fastdata/project-maya`
whose `tokens.css` is the older v2 set. Sources read: `tokens.css`, `components.css`,
`app.css`, `monitor.css`, `monitor.js`, and the live DOM.

## What is copied, not reinterpreted

| Thing | Source | Where it landed |
|---|---|---|
| Design tokens | `tokens.css` `:root` (dark) | `index.html` `<style>` `:root`, same `--st-*` names and values |
| Card/pill/badge | `components.css` | `.card`, `.pill`, `.status__dot`, `.btn` |
| Hero + sparkline | `monitor.css` `.hero*`, `.spark` | `.speeds`, `.speed__big`, `.spark`, `.spark-wrap` |
| Hardware cards | `monitor.css` `.hw__card`, `.st-metric` | `.hw`, `.hw__card`, `.stat__label/__value` |
| Tier bar | `monitor.css` `.tierbar`, `.tierlegend` | `.tierbar`, `.tierbar__*`, `.legend`, `.sw--*` |
| Sparkline math | `monitor.js` `sparkPath()` | `sparkPath()` + `sparkPaint()`, same 100x32 viewBox, 30 -> 26 span |
| Font | `serve/web/fonts/outfit-*-wght.woff2` | `fonts/`, served from a whitelist route (OFL 1.1) |

Dark is the default (`--st-bg:#19191d`), light via `<html data-theme="light">`, exactly as
Maya does it. The page follows the OS preference until the toggle is used, then remembers.

## The data path (one fetch, no new endpoint)

`metrics_text()` already fetched `/metrics` once per status poll. `metrics_block(mt)` is a
**pure parse of that same body**; the launcher never makes a second request (the 2026-10-27
adversarial review's fix 3: two fetches can block ~5s on a wedged engine).

`metrics_block()` is whitelist-only: `HW_KEYS`, `HW_HISTORY`, `TIER_KEYS`. Three rules:

- non-numeric samples become `None`, never `0`, so a gap draws a gap;
- booleans are not numbers (`True` is not `1` for a gauge);
- series are capped at `SPARK_POINTS = 60`.

Added keys beyond the original block: `totals.requests` (the "Requests served" stat),
`hardware_static.cores/threads` (the CPU card's sub-line), `tiers.now.drafts` (DSpark's
kept ratio) and `last_request` (from `requests[0]`: prefill, reuse, decode for the idle case).

## The cards

**Hero:** Decode (48px) and Prefill beside it. Labels are honest: `Decode · writing now`
only while the feed is fresh *and* generating, otherwise `Decode · last request`. Prefill
comes from the request table: this request while reading, else the newest answer.

**Four stats, in Maya's order:** Time per token, VRAM hit, Requests served, Speculation ·
DSpark `% kept`.

**Eight hardware cards,** 4-across desktop / 2-across phone: GPU active, VRAM, Power, GPU
temp, PCIe, CPU, System RAM, Disk read. Units are suffixes (`W`, `%`, `/48 GB`), qualifiers
live in the muted sub-line. Each gets its own real sparkline from the 60-point history.

**Where the experts live:** Maya's ds4 math. The routed-expert universe is
`vram_used + cpu_n`; `ram_used` is how many CPU experts are pinned; SSD-only is the
remainder. Getting this wrong double-counts (an early version summed all three and reported
a 15.4k universe as 28.6k).

## Four states, all truthful

| state | pill | hero label | bar |
|---|---|---|---|
| idle | `Idle` muted | `last request` | 0% |
| generating (fresh) | `Writing` accent, pulsing dot | `writing now` | token progress |
| stale (>30s) | `telemetry stale` warn | `last request` | frozen |
| no telemetry | `no telemetry` muted | `last request` | 0% |

Engines that serve Prometheus text (27B vLLM, Flash-Next TabbyAPI) land in the last row and
the hardware cards fall back to the launcher's own nvidia-smi/proc probes, units included.
The tier card hides itself when the engine publishes no tiers.

## Bugs this build caught (all fixed)

1. A bracket typo in the CPU entry killed the whole script: `S` was undefined and nothing
   rendered. Caught by `node --check` on the extracted inline script.
2. The idle timer printed `29891955:09`: `tickLive()` added `(now - null)` when no anchor
   was armed. `liveT0`/`liveBase` are now guarded at the arithmetic.
3. Tier total double-counted (see above).
4. Units were jammed into the number (`62W`, `0.0MB/s`) before the shape was corrected.
5. Hero labels said "writing now" during a stale feed; now gated on `fresh`.
6. The fallback path lost units (`197`, `68`); restored.
7. `auto-fit` grids gave 3 columns at 886px, so 8 cards broke 3+3+2; now fixed 4/2.

## Gates

`bash tests/run.sh` runs 13 gates. This build adds `tests/test_metrics_block.py` (9 tests
locking the payload contract: Prometheus -> unavailable, None-is-not-zero, bool-not-number,
series cap, `last_request`, malformed-body degradation).

12 of 13 pass. **`maya choices unit` fails, pre-existing and unrelated:** verified by
swapping in `server.py.bak.pre-maya-look-20261101-004959` and re-running, which fails the
same three tests. It asserts `glm-maya-upstream.primary == False` and a specific
`STRATA_GLM_ABLATE` env shape that `server.py` no longer produces.

## Rollback

```
cd ~/PROJECTS/ml/llm-launcher
cp index.html.bak.pre-maya-look-20261101-004959 index.html
cp server.py.bak.pre-maya-look-20261101-004959 server.py
rm -rf fonts/
systemctl --user restart llm-launcher.service
```

The `metrics` key in `/api/status` is additive; no consumer was changed.
