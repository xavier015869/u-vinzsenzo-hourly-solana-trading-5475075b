# Hourly Solana Trading Bot Sprint

![competition](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)
![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/xavier015869/u-vinzsenzo-hourly-solana-trading-5475075b/rank.svg)
![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/xavier015869/u-vinzsenzo-hourly-solana-trading-5475075b/reward.svg)

Entry for the make.fun bounty [u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b):
an automated hourly trading bot that trades $10,000 of paper money across
seven Solana assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on a
forward 72-bar hourly replay. Highest net PnL wins, and a prize requires
beating the buy-and-hold baseline.

Join make.fun with my referral link: https://make.fun/r/9d3wsaqp

## Strategy

`main.py` is a self-contained Python 3.13 (stdlib only) implementation of
the `agent-fun/bars-replay/v1` stdin/stdout line protocol — no vendored SDK.

- **Slow cross-sectional momentum.** First entry after 12 bars of history,
  then rebalances every 24 bars. Symbols are ranked by a weighted blend of
  6/12/24/48-bar log returns with a mild volatility penalty. Testing showed
  fast (6-bar) rebalancing churned away far more in fees, slippage and pool
  impact than it earned; slow rotation is the edge.
- **Regime-scaled exposure.** Gross exposure follows the broad market trend
  (median 24-bar return across the universe plus breadth): up to 100%,
  concentrated in the top 4 names at the 25% position cap, in an uptrend —
  that concentration is how it can outrun equal-weight buy-and-hold — and
  down to 15–35% in a downtrend, sidestepping the drawdown buy-and-hold
  eats. If every score is negative it holds only a small defensive sleeve
  in the two least-bad names.
- **Hysteresis and weight bands.** A held name gets a score bonus and
  weight gaps under 5% of equity are ignored, so rotations only happen
  when a challenger wins clearly.
- **Stops.** Hourly hard stop at −10% versus cost and trailing stop at
  −10% versus the best close since entry cut positions that roll over
  between rebalances.
- **Settlement-aware orders.** When a rebalance sells, the buys are sent
  on the next batch once proceeds are cash; caps, minimum notional and
  warm-up length are read from the `hello` message, never hardcoded.
- **Guardrail safeguard.** If a quiet window leaves the trade count short
  of the 8-trade minimum late in the run, one weakest-held →
  strongest-unheld rotation is forced.
- **Deterministic.** No clock, no randomness, no network; explicit
  tie-breaks everywhere, so the two grading executions produce
  byte-identical action logs.

## Dev-window results (grade-local, process driver)

| Bot | Net PnL (USDC) | Trades | Max drawdown |
| --- | ---: | ---: | ---: |
| This entry | −231.41 | 16 | 2.93% |
| Momentum baseline | −268.23 | 19 | 5.66% |
| Buy-and-hold baseline | −869.34 | 7 | 10.92% |

The dev window is a broad downtrend, so the regime filter's low exposure
is what beats buy-and-hold there; in an uptrend the same filter raises
exposure to 90–100% concentrated in the strongest names. Guardrails met
(≥8 trades, drawdown ≤25%), 0 rejected orders, and the local regrade
reproduced the action log byte for byte.

## License

MIT — see [LICENSE](LICENSE).
