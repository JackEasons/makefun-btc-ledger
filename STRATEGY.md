# Strategy

The score is the final BTC times one minus the worst drawdown of the equity curve, so this
bot is built around one idea: capture confirmed uptrends in ETH, SOL and RAY (quoted in BTC)
while keeping the equity drawdown shallow. It trades rarely — a handful of filled trades in
288 steps — because every trade costs 0.3% and short-horizon moves are mostly noise.

## Ledger replication

The bot replicates the harness ledger exactly in integer pBTC: it tracks the BTC balance,
each position's quantity, pending orders and their fills at the next candle's open (including
rejections when an asset has no candle at the next step). All sizing, stops and the drawdown
breaker therefore run on true balances, and the equity curve it tracks matches the grader's
step by step.

## Entries (dual-speed breakout, pullback-timed)

- Trend gate: an asset is eligible only while its close is above its 96-step EMA.
- A 48-step Donchian breakout (close at or above the highest close of the previous 48 steps)
  arms the asset for 12 steps; the bot then enters on a pullback to the 16-step EMA, or
  immediately on a 96-step breakout. Buying the pullback instead of the breakout close avoids
  paying up at range highs, where breakouts most often fail.
- First tranche is 40% of the target weight. The rest is added on slow confirmation — a
  96-step breakout, or trend strength (close / EMA96 − 1) above 1.2% — or on a pullback to
  the 16-step EMA while the trend is intact, adding into weakness rather than chasing.
- After a position is closed, the asset can only be re-entered above the closed position's
  peak close: the bot never buys back into the same range that just stopped it out.
- Target weight per asset is 0.60 scaled by volatility (reference 0.30% per step, clamped
  0.45–1.4×) and by trend strength (0.4–1.3×), with total alt exposure capped at 100% of
  holdings. Orders are whole percents of total holdings, at least 20%, and buys never exceed
  the BTC actually available after pending buys.

## Exits

- Trailing stop: close 2.5% below the position's peak close.
- Hard stop: close 6% below the average entry price.
- Fade exit (after a 10-step minimum hold, confirmed on 2 consecutive steps): close at or
  below the lowest close of the previous 20 steps, or 0.2% below the 96-step EMA, or the
  16-step EMA below the 96-step EMA with the close under the fast EMA.
- After any exit the asset cools down for 20 steps before it can be re-entered.

## Drawdown budget breaker

The bot tracks its equity peak. If the current drawdown exceeds the budget (1.5% initially),
it liquidates everything and stays in BTC for 40 steps. The budget then grows to the worst
drawdown seen plus 0.8% — drawdown already incurred is a sunk cost in the score, so the
breaker only fires again if the drawdown deepens materially beyond it. A new equity peak
resets the budget to 1.5%.

## Endgame and the trade bar

No new buys in the last 4 steps (a late buy pays the fee with almost no time to work);
positions left at the end are sold by the harness at the latest close. If no trade has filled
by step 140, the bot buys 20% ETH so the entry always clears the at-least-one-trade bar; the
normal exit rules then manage that position.

## Determinism

Ledger math is integer-only. Signal floats (EMA ratios, volatility) are rounded to a 1e-9
grid before any comparison, so repeated runs on the same candles produce identical decisions.
