# Strategy (v3)

The score is final BTC times one minus the worst equity drawdown, so v3
captures confirmed uptrends in ETH and SOL (BTC-quoted; RAY is tracked in
the ledger but not traded) while keeping the equity drawdown shallow. It
trades rarely — every round trip costs 0.6% in fees and most short-horizon
moves are noise — so entries require agreement across several time scales
plus an efficiency check that the move is directional rather than churn.

## Ledger replication and determinism

The bot replicates the harness ledger exactly in integer pBTC: BTC balance,
per-asset quantities, pending orders and fills at the next candle's open
(rejected unless exactly one step after the decision), the 0.3% fee as
`x * 9970 // 10000`, average entry price, position peaks, and equity-peak /
drawdown state. Sizing, stops and the breaker therefore run on true
balances. Orders are whole percents (20–100) of total equity; buys are
capped by BTC available after pending buys. Signal floats (volatility,
momenta, efficiency ratios, drawdown) are rounded to a 1e-9 grid before
any comparison, so repeated grader runs give identical decisions.

## Signals: multi-scale momentum with efficiency gating

- Volatility is the standard deviation of the last 48 log returns. Momentum
  at horizon h ∈ {6, 12, 24, 48, 96} is `log(close / close[-h]) / (vol *
  sqrt(h))` — a t-statistic-style, volatility-normalized trend strength.
  Composite `M` is the weighted average over available horizons (weights
  ≈ 0.65 / 0.53 / 0.25 / 0.50 / 0.0, renormalized), so short and medium
  trends must broadly agree.
- The Kaufman efficiency ratio over 24 steps, `|net move| / sum |step
  moves|`, measures how directional the path is. An asset is "trending"
  only if `M > 1.30`, efficiency `> 0.24`, 24-step momentum `> 0.10`,
  96-step momentum `> 0.65` (when available), and the close is over 0.5%
  above its 96-step EMA. At least 48 closes are required for any signal.
- Cross-sectionally, trending assets are ranked by `M`; at most the top 2
  (of ETH/SOL) get target weight. A held asset that stops trending is
  rotated out when the best other trending asset beats its `M` by > 1.82.

## Entries and sizing

Entry requires the trending gate plus a trigger: a dip, strong momentum
(`M > 1.26`), or a sustained trend (efficiency `> 0.15` with the gate
holding 2 consecutive steps). A dip is a pullback inside an intact short
trend: 12-step momentum `> 0.42`, efficiency `> 0.086`, and the close
≥0.48% below its 12-step high or 8-step EMA, or down 1% over 3 steps —
buying weakness only while the justifying trend is intact. While 96-step
momentum is unavailable (the early window), target weight is cut to 40%.

Size is volatility-targeted and state-scaled: base 0.75 × strength scale
(0.72–1.48 by `M / 1.12`) × efficiency scale (0.73–1.0 by `ER / 0.46`) ×
volatility scale (`(0.00372 / vol)^0.5`, 0.65–1.79), capped at 0.74 per
asset and 0.97 total. Adds need the target to exceed current weight by
≥30 points, ≥3 steps since the last add, and a dip or strong momentum.

## Drawdown-state sizing and the breaker

Below a 1.74% drawdown, size is boosted up to +19.5% in proportion to how
far current drawdown sits inside the worst drawdown already incurred —
drawdown already paid for in the score is a free zone for re-risking.
Between 1.74% and 4.67% the scale grades linearly to zero; at or beyond
4.67% no new weight is targeted and weak positions are sold outright.

A budget breaker protects the equity peak: if drawdown exceeds the budget
(1.8% initially) while holding, everything is liquidated and the bot stays
flat 10 steps. The budget then resets to worst drawdown + 2.0% (only a
materially deeper drawdown re-trips it), re-entry size is scaled 0.85
while tripped, and a new equity peak restores the 1.8% budget. In the
last 24 steps the breaker no longer liquidates — that drawdown is already
sunk into the score, so selling would only pay fees.

## Exits

- Adaptive trailing stop, armed once the peak is 1.13% above entry:
  distance `4.82 × vol × sqrt(4)` clamped to 2.48–7.54%, scaled by
  efficiency (×0.6 when choppy, widening to ×1.0 as efficiency approaches
  0.46) and widened further while momentum is strong — clean-trend
  winners get room, noisy positions are cut tighter.
- Hard stop 9% below average entry.
- Trend-death exit, confirmed on 3 consecutive steps: `M < -0.48`, or a
  fast collapse (`M` weak with 6-step momentum `< -0.66` or close below
  the 16-step EMA).
- The drawdown-emergency and rotation exits above.

## Endgame and the mandatory trade

Target weight tapers linearly over the last 24 steps to a 0.33 floor, no
new buys are placed in the last 24 steps, and trend-death sells are
suppressed in the last 20 steps; positions left at the end are closed by
the harness. If no trade has filled by step 240, the bot buys 20% of the
stronger-momentum asset (ETH or SOL) so the entry always clears the
at-least-one-trade bar, then adds toward a 40% target while that asset's
momentum stays positive, with normal exits managing it thereafter.
