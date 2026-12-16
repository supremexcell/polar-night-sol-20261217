[![](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/supremexcell/polar-night-sol-20261217/rank.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242/leaderboard)[![](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/supremexcell/polar-night-sol-20261217/reward.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242/leaderboard)[![](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242)

# Polar Night Trend Bot — Solana Hourly 72h Net PnL Sprint

A long-only trend-following bot for the make.fun hourly-bars replay
(agent-fun/bars-replay/v1), built for a 72-bar forward window that starts
cold with no warm-up bars. It is ranked by net PnL among entries meeting
the guardrails (at least 8 filled trades, max drawdown at most 25%), and
a prize requires beating the house buy-and-hold baseline, so the bot is
designed to be invested in uptrends and out in downtrends.

## How it trades

- **Cold start**: on bar 0 it buys a partial equal slice of every priced
  symbol — 40% of the equal slot plus up to 40 points scaled by how many
  symbols closed green — retrying any unfilled starter through bar 5, so
  a rising open is owned early without paying full size into a falling
  one.
- **Trend top-ups and entries**: a holding is raised toward its full
  slot (the four strongest confirmed names may use 1.28 slots, so a
  clean grind is not under-owned) when the EMA7/EMA21 gap and 18-bar
  momentum agree and Kaufman efficiency tests pass: net move over path
  length on 32- and 18-bar lookbacks for the steady path, plus a 60-bar
  efficiency floor on entries. A snapback path (12-bar efficiency above
  0.76 with real momentum) re-admits V-shaped recoveries, but only
  freely when the symbol is still far below its 48-bar high — a genuine
  recovery, not one leg of a range; otherwise the long-horizon gates
  apply. An early-confirmation path raises starter slices within the
  first bars of a clean move. Momentum and efficiency use whatever
  history exists, so exits and entries work from the first bars.
- **Exits** sell the whole position: EMA7 below EMA21 with negative
  momentum through a stricter efficiency gate (32-bar above 0.37,
  18-bar above 0.24), or a hard stop 12.5% below cost.
- **Drawdown brake**: equity at or below 88% of its peak cuts every
  underwater position (trend exits run first, so winners are not
  flattened by a neighbour's cliff), pauses entries for 8 bars, and
  rebases the peak to the flattened equity so the brake cannot re-fire
  in a loop.
- **Trade-count backstop**: at bars 44/52/60/66, if fewer than 8 trades
  have filled, the weakest-momentum holding is sold and the strongest
  symbol is bought the next bar, so even a flat window clears the
  trade-count guardrail.
- No buys after bar 68. Deterministic: no clock, no RNG, no environment
  reads; symbols iterate in hello order and ranking ties break on the
  symbol name. Python 3.13, standard library only; the vendored SDK
  shim in `vendor/` speaks the wire protocol.

## How it was validated

An integer-exact local simulator of the harness (constant-product pool
math, decision and fill checks, end flatten) drives the shipped
`main.py` through the vendored state machine. On the full 136-bar dev
window the simulator and `makefun grade-local` agree exactly: net PnL
-150,999,139 quote units (-151.00 USDC), 14 trades, max drawdown
0.016236864, fees 10,139,716 units, and the doubled-fee sensitivity
figure -160,984,701 units; grade-local reports the entry compliant.
Two grade-local runs produce identical result and action-log hashes.

The dev window is a down market (equal-weight -8.63%; house
buy-and-hold -869.34 USDC), so robustness was judged on synthetic
72-bar regimes. Margins versus buy-and-hold (USDC): clean +20% grind
+2.87 (the bot beats buy-and-hold), +30% grind -35.86, noisy up
-103.54, pullback -46.35, down -20% +1,881.37, down -30% +2,838.02,
V-shape +882.52, deep V +1,926.67, stairs +1,606.39, late crash
+1,339.21, single-moon +246.99, flat +14.46, chop 16h +102.17, chop
30h +120.86, chop 48h +240.87, chop 60h +243.91. Honest weaknesses:
24-42h chop (-391 to -503), spike noise (-697), cliff (-193) and
gap-down (-240), where range legs and one-bar jumps outrun hourly
trend signals. Guardrails (at least 8 trades, drawdown at most 25%)
pass in all 28 windows tested, including flat (9 trades via the
backstop); the worst drawdown is 18.11% (gap-down). A grader-condition
run (read-only copy as user `nobody`, `python3 -P -s`, no network)
exits 0 with replies byte-identical to the simulator's.

Parameters were swept one factor at a time over a 16-window suite and
sit on plateaus (neighbouring values within a few USDC of mean margin),
not spikes; the sensitive one is the exit efficiency gate, kept at its
measured centre. Measured and rejected: a 36-bar displacement gate and
a Donchian prior-high test (both blocked profitable chop re-entries),
panic and 6-bar fast exits (sold dips and churned), a shallow-dip
ride-out (blocked chop exits), partial re-entry sizing, and a trailing
give-back exit.

## Layout

- `main.py` — the bot.
- `vendor/makefun_bars.py` — the kit SDK shim, byte-identical to the
  competition kit's `sdk/makefun_bars.py`.
- `.makefun/owner.json` — the payout wallet claim file.
- `LICENSE` — ISC.
