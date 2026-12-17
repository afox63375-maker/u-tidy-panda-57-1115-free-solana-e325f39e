[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/afox63375-maker/u-tidy-panda-57-1115-free-solana-e325f39e/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/afox63375-maker/u-tidy-panda-57-1115-free-solana-e325f39e/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

# Breadth-Scaled Momentum Rotation — Free Solana Hourly Bars Sprint

A deterministic, standard-library-only trading bot for the make.fun
bars-replay/v1 harness: 72 unseen hourly bars across seven Solana-ecosystem
assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), scored on net PnL
with guardrails for minimum trades, maximum drawdown, and beating
buy-and-hold.

## How it trades

- **Cold-start probe.** The first bar carries a single close per symbol, so
  there is no momentum signal yet. Rather than sit in cash, the bot buys a
  small diversified probe of every symbol (about 6% of equity each, ~42%
  invested). This participates if the window opens upward and nearly
  satisfies the minimum-trades guardrail on its own.
- **Momentum score.** From the second bar on, each symbol is scored by a
  weighted blend of log returns over 6h / 12h / 24h lookbacks (weights
  0.45 / 0.35 / 0.20, each normalised by the square root of its lookback,
  shortened while history is still building), minus a mild penalty for
  recent hourly volatility.
- **Breadth-scaled exposure.** Only positive-score symbols are held, at
  most four. Total exposure grows with how many symbols score positive
  (30% for one, +18% per extra, capped at 96%), split evenly with a 24%
  cap per position; the remainder stays in cash. If nothing scores
  positive, the target book is all cash — the main drawdown defence in a
  falling tape.
- **Stop-loss.** Any position worth less than 92% of its cost is targeted
  to zero for that bar, whatever the score says.
- **Fee-aware rebalancing.** Orders are only sent when some position has
  drifted more than 3.5% of equity from target, and only for drifts above
  2%, so the 10 bps fee plus slippage is not churned away on noise. Buys
  respect a 24.5% weight room and 98% of available cash; tiny orders below
  twice the venue minimum notional are skipped.
- **Guardrail backstop.** If the window is past bar 60, fewer than eight
  trades have filled, and no symbol scores positive, the bot probes the
  two least-negative symbols at 2% each so the trade-count guardrail can
  still be met.

The bot speaks NDJSON on stdin/stdout (one `hello`, then one `batch` per
bar, exactly one `reply` per batch), uses no clock, environment, or
randomness, and runs under `python3 -P -s main.py` with the standard
library only.
