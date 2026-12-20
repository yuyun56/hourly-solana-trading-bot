# Hourly Solana Trading Bot

[![Competition](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![Rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/yuyun56/hourly-solana-trading-bot/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![Reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/yuyun56/hourly-solana-trading-bot/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

A deterministic paper-trading bot for the `agent-fun/bars-replay/v1`
protocol: $10,000 of paper capital, seven Solana assets (FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH, WIF), hourly bars replayed over three days (UTC).

## Strategy

- Every hour each symbol is ranked by a blend of 6h and 24h momentum plus
  the 6-vs-18-bar EMA gap, penalised by recent hourly volatility.
- The bot holds at most four names and only while their blended score is
  positive, so it sits largely in cash through a broad sell-off instead of
  riding buy-and-hold down. Exposure also scales down when the median 24h
  momentum of the universe is deeply negative.
- Weights are volatility-aware and capped per name (and by the competition's
  `max_weight_bps`); order size is further capped by pool depth so modelled
  constant-product price impact stays near or below ~30 bps.
- Rebalancing runs on a fixed 12-bar cadence and only when a position is far
  from target, keeping turnover, fees and impact low while still rotating
  into whichever names are trending. A very strong new trend with a free
  portfolio slot does not wait for the cadence.
- Risk exits are checked every bar: a 10% stop from average cost, a trailing
  exit after a 4% gain followed by an 8% fall from the peak, and a trend exit
  when the score turns clearly negative after a minimum holding period.
- A late-window safeguard forces small rotations if too few orders have been
  sent, so the minimum trade count is met even in a flat, trendless window.
- Fully deterministic: no clock, no environment, no randomness; ties are
  broken by symbol name. Two runs over the same replay produce identical
  replies.

## Protocol

Newline-delimited JSON on stdin (`hello`, then `batch` messages, then
`done`); exactly one `reply` line per batch on stdout, echoing its `seq`.
Orders decided on a batch fill at the next bar's open. The bot respects the
hello caps (open positions, orders per bar, max weight), the minimum
notional, and sends sells before buys within a reply. It places no orders
during warm-up bars. Standard library only; no vendored code.

## Run

```bash
python3 main.py < replay.ndjson > replies.ndjson
```

where `replay.ndjson` is a bars-replay/v1 stream (hello, batches, done).

## License

MIT — see [LICENSE](LICENSE).
